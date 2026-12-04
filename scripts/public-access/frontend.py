"""保护既有Vercel项目并核对当前前端构建；不重建历史Git版本冒充本地源码。"""

import hashlib
import json
import os
import subprocess
import time
import winreg
from pathlib import Path

import httpx

from managed import PRIVATE, ROOT, load, save, vercel


def network_client(**kwargs):
    proxy = None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
            value = winreg.QueryValueEx(key, "ProxyServer")[0]
        if enabled and value:
            pairs = dict(part.split("=", 1) for part in value.split(";")) if "=" in value else {"https": value}
            address = pairs.get("https", pairs.get("http"))
            if address:
                proxy = address if "://" in address else "http://" + address
    except (OSError, ValueError):
        pass
    return httpx.Client(proxy=proxy, timeout=60, follow_redirects=False, trust_env=False, **kwargs)


def build():
    environment = dict(os.environ, VITE_OIDC_AUTHORITY="https://invoice.takagihub.online/realms/invoice-acceptance",
                       VITE_OIDC_CLIENT_ID="invoice-intelligence-console")
    with (PRIVATE / "frontend-build.log").open("w", encoding="utf-8") as output:
        completed = subprocess.run(["npm.cmd", "run", "build"], cwd=ROOT / "frontend", env=environment,
                                   stdout=output, stderr=subprocess.STDOUT, timeout=180)
    if completed.returncode:
        raise RuntimeError("FrontendBuildFailed")
    files = {str(path.relative_to(ROOT / "frontend/dist")).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in (ROOT / "frontend/dist").rglob("*") if path.is_file()}
    save(PRIVATE / "frontend-build-files.json", files)
    return files


def main():
    config = load(PRIVATE / "cloud-config.json")
    scope = {"projectId": config["vercel_project"], "teamId": config["vercel_team"]}
    key = (PRIVATE / "frontend-key.txt").read_text(encoding="utf-8").strip()
    before = vercel("get_firewall_config", {**scope, "configVersion": "active"})
    if not (PRIVATE / "recovery/vercel-firewall-before.json").exists():
        save(PRIVATE / "recovery/vercel-firewall-before.json", before)
    rules = [{"id": "invoice-worker-only", "name": "Invoice Worker origin key required", "active": True,
              "conditionGroup": [{"conditions": [{"type": "header", "key": "x-invoice-frontend-key", "op": "nex"}]},
                                 {"conditions": [{"type": "header", "key": "x-invoice-frontend-key", "op": "neq", "value": key}]}],
              "action": {"mitigate": {"action": "deny"}}}]
    active = before.get("active", before) or {}
    if active.get("rules") and any(row.get("name") != "Invoice Worker origin key required" for row in active["rules"]):
        raise RuntimeError("UnrecognizedExistingProjectFirewallRules")
    result = before if active.get("rules") else vercel("put_firewall_config", {**scope, "requestBody": {"firewallEnabled": True, "rules": rules}})
    save(PRIVATE / "vercel-firewall-result.json", result)
    aliases = vercel("list_project_domains", {"idOrName": config["vercel_project"], "teamId": config["vercel_team"], "limit": 100})
    save(PRIVATE / "recovery/vercel-domains.json", aliases)
    deployments = vercel("list_deployments", {**scope, "target": "production", "limit": 1})
    rows = deployments.get("deployments", {})
    if isinstance(rows, dict):
        rows = rows["deployments"]
    deployment = rows[0]
    inspected = vercel("get_deployment", {"idOrUrl": deployment["id"], "teamId": config["vercel_team"], "withGitRepoInfo": "true"})
    save(PRIVATE / "recovery/vercel-deployment-before.json", inspected)
    hosts = {"invoice-intelligence-psi.vercel.app", deployment["url"]}
    hosts.update(inspected.get("deployment", {}).get("alias", []))
    statuses = {}
    with network_client() as client:
        for host in sorted(hosts):
            if host.endswith(".vercel.app"):
                response = client.get("https://" + host + "/")
                statuses[host] = response.status_code
                protected_sso = response.status_code in (302, 307) and response.headers.get("location", "").startswith("https://vercel.com/sso-api?")
                if response.status_code != 403 and not protected_sso:
                    raise RuntimeError("VercelBypassNotBlocked:" + host)
        trusted = client.get(config["frontend_origin"] + "/", headers={"x-invoice-frontend-key": key})
        if trusted.status_code != 200:
            raise RuntimeError("TrustedVercelReadUnavailable")
    files = build()
    matches = []
    with network_client(headers={"x-invoice-frontend-key": key}) as client:
        for path, checksum in files.items():
            response = client.get(config["frontend_origin"] + "/" + path)
            same = response.status_code == 200 and hashlib.sha256(response.content).hexdigest() == checksum
            matches.append({"file": path, "matches": same})
    save(PRIVATE / "frontend-content-check.json", {"checks": matches, "direct_statuses": statuses})
    if not all(row["matches"] for row in matches):
        raise RuntimeError("CurrentFrontendDiffersDeploymentNeedsCurrentSourcePublication")
    source_files = [*list((ROOT / "frontend/src").rglob("*")), *list((ROOT / "frontend/public").rglob("*")),
                    ROOT / "frontend/package.json", ROOT / "frontend/package-lock.json", ROOT / "frontend/vite.config.js", ROOT / "frontend/index.html"]
    source = {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files if path.is_file()}
    fingerprint = hashlib.sha256(json.dumps({"source": source, "files": files, "authority": "https://invoice.takagihub.online/realms/invoice-acceptance"}, sort_keys=True).encode()).hexdigest()
    record = {"state": "READY", "deploymentId": deployment["id"], "url": deployment["url"], "fingerprint": fingerprint,
              "source": "reuse-current-production-after-complete-build-hash-match", "source_files": source,
              "build_files": files, "checked_at": time.time(), "git": deployment.get("meta", {}).get("githubCommitSha")}
    save(PRIVATE / "frontend-deployment.json", record)
    print({"vercel_direct_domains_blocked": len(statuses), "trusted_read": 200, "build_files_matched": len(files),
           "deployment": deployment["id"], "reused_current_content": True})


if __name__ == "__main__":
    main()
