"""固定项目Worker部署与读回；不开放DNS、无默认或预览地址。"""

import hashlib
import json

from managed import PRIVATE, call, cloudflare, load, save
from deployment_sources import worker_sources


def main():
    config = load(PRIVATE / "cloud-config.json")
    frontend = load(PRIVATE / "frontend-deployment.json")
    if frontend.get("state") != "READY":
        raise RuntimeError("FrontendBindingNotVerified")
    challenge = load(PRIVATE / "turnstile-widget.json")
    if not challenge or challenge.get("domains") != [config["public"]] or challenge.get("mode") != "managed" or not challenge.get("secret"):
        raise RuntimeError("InvoiceTurnstileConfigurationRequired")
    files = worker_sources()
    fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    secrets = load(PRIVATE / "service-token.json")
    bindings = [{"name": name, "type": "plain_text", "text": value} for name, value in {
        "PUBLIC_ORIGIN": config["publicOrigin"], "ORIGIN_ORIGIN": "https://" + config["origin"],
        "FRONTEND_ORIGIN": config["frontend_origin"], "ACCESS_ISSUER": config["access_issuer"],
        "ACCESS_AUDIENCE": config["public_aud"],
        "TURNSTILE_SITE_KEY": challenge["sitekey"], "TURNSTILE_HOSTNAME": config["public"],
    }.items()]
    bindings.extend({"name": name, "type": "secret_text", "text": value} for name, value in {
        "ORIGIN_KEY": (PRIVATE / "origin-key.txt").read_text(encoding="utf-8").strip(),
        "FRONTEND_KEY": (PRIVATE / "frontend-key.txt").read_text(encoding="utf-8").strip(),
        "SERVICE_CLIENT_ID": secrets["client_id"], "SERVICE_CLIENT_SECRET": secrets["client_secret"],
        "TURNSTILE_SECRET": challenge["secret"],
    }.items())
    namespace = str(int(hashlib.sha256((config["account"] + ":invoice-auth-rate").encode()).hexdigest()[:12], 16))
    bindings.append({"name": "AUTH_RATE_LIMIT", "type": "ratelimit", "namespace_id": namespace,
                     "simple": {"limit": 20, "period": 60}})
    metadata = {"main_module": "worker.mjs", "compatibility_date": "2026-12-04", "bindings": bindings}
    path = f"/accounts/{config['account']}/workers/scripts/{config['worker']}"
    code = "async()=>{const files=" + json.dumps(files) + ";const form=new FormData();form.append('metadata',new Blob([JSON.stringify(" + json.dumps(metadata) + ")],{type:'application/json'}));for(const [name,text]of Object.entries(files))form.append(name,new Blob([text],{type:name==='turnstile-client.js'?'text/plain':'application/javascript+module'}),name);return await cloudflare.request({method:'PUT',path:" + json.dumps(path) + ",body:form});}"
    result = call("cloudflare-api__execute", {"account_id": config["account"], "code": code, "truncate": False})
    if not result.get("success"):
        raise RuntimeError("WorkerDeploymentNotConfirmed")
    cloudflare(config["account"], "POST", path + "/subdomain", {"enabled": False, "previews_enabled": False})
    visibility = cloudflare(config["account"], "GET", path + "/subdomain")["result"]
    if visibility.get("enabled") or visibility.get("previews_enabled"):
        raise RuntimeError("WorkerPublicDefaultUrlStillEnabled")
    save(PRIVATE / "worker-deployment.json", {"fingerprint": fingerprint, "result": result["result"],
                                             "visibility": visibility, "frontend_fingerprint": frontend["fingerprint"]})
    config["infrastructureConfigured"] = True
    config["ready"] = False
    config["turnstile_required"] = True
    save(PRIVATE / "cloud-config.json", config)
    print({"worker_published": True, "workers_dev": False, "preview_urls": False, "source_fingerprint": fingerprint})


if __name__ == "__main__":
    main()
