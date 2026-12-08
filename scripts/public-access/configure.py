"""有限配置发票专用资源；先创建限制与恢复信息，不开放公开路由。"""

import hashlib
import secrets
import sys
from pathlib import Path

from managed import PRIVATE, ROOT, call, cloudflare, load, save, vercel

ACCOUNT = "a6cfbaa517357b1dd1c750d5c0cfc876"
ZONE = "7d7841ed8c1342a5e58910017a67ff44"
TEAM = "team_PBtBzaDl8GJ8IZcgHn1WjXIp"
PROJECT = "prj_BfDCHWXlEIYpnD5QicmUPtCpYk94"
PUBLIC = "invoice.takagihub.online"
ORIGIN = "origin-invoice.takagihub.online"
FRONTEND = "invoice-intelligence-psi.vercel.app"
NAME = "invoice-local-invited-backend"
WORKER = "invoice-access-gateway"


def main():
    zone = cloudflare(ACCOUNT, "GET", f"/zones/{ZONE}")["result"]
    if zone["status"] != "active" or zone["account"]["id"] != ACCOUNT:
        raise RuntimeError("ProjectZoneNotActive")
    owner = call("cloudflare-api__whoami", {})["email"]
    configuration = load(PRIVATE / "cloud-config.json", {})
    if configuration.get("public") not in (None, PUBLIC) or configuration.get("origin") not in (None, ORIGIN):
        raise RuntimeError("PrivateBindingBelongsToAnotherProject")
    existing = cloudflare(ACCOUNT, "GET", f"/zones/{ZONE}/dns_records", query={"per_page": 100})["result"]
    if not (PRIVATE / "recovery/dns-before.json").exists():
        save(PRIVATE / "recovery/dns-before.json", existing)
    directory = cloudflare(ACCOUNT, "GET", f"/accounts/{ACCOUNT}/access/identity_providers")["result"]
    identity = next(row for row in directory if row["type"] == "onetimepin")
    apps = cloudflare(ACCOUNT, "GET", f"/accounts/{ACCOUNT}/access/apps")["result"]
    matches = [row for row in apps if row.get("domain") == PUBLIC]
    if len(matches) > 1 or (matches and matches[0]["name"] != "Invoice invited website"):
        raise RuntimeError("ExistingPublicApplicationOwnershipUnclear")
    application = matches[0] if matches else cloudflare(ACCOUNT, "POST", f"/accounts/{ACCOUNT}/access/apps", {
        "name": "Invoice invited website", "domain": PUBLIC, "type": "self_hosted",
        "session_duration": "24h", "allowed_idps": [identity["id"]],
        "auto_redirect_to_identity": True, "app_launcher_visible": False,
        "service_auth_401_redirect": False, "skip_interstitial": True,
        "custom_non_identity_deny_url": "",
        "same_site_cookie_attribute": "lax", "http_only_cookie_attribute": True,
    })["result"]
    save(PRIVATE / "recovery/public-app-initial.json", application)
    policies = cloudflare(ACCOUNT, "GET", f"/accounts/{ACCOUNT}/access/apps/{application['id']}/policies")["result"]
    if any(row["name"] != "Invoice owner email only" for row in policies):
        raise RuntimeError("UnexpectedPublicPoliciesRequireInspection")
    policy = policies[0] if policies else cloudflare(ACCOUNT, "POST", f"/accounts/{ACCOUNT}/access/apps/{application['id']}/policies", {
        "name": "Invoice owner email only", "decision": "allow", "precedence": 1,
        "session_duration": "24h", "include": [{"email": {"email": owner}}],
    })["result"]
    configuration["public"] = PUBLIC
    configuration["origin"] = ORIGIN
    configuration["account"] = ACCOUNT
    configuration["zone"] = ZONE
    configuration["owner_email"] = owner
    configuration["public_app"] = application["id"]
    configuration["public_aud"] = application["aud"]
    save(PRIVATE / "cloud-config.json", configuration)
    # 新应用缺省须保持拒绝，显式只配置已确认账户本人的一条Allow。
    save(PRIVATE / "recovery/public-app-owner-policy.json", policy)
    base = f"/accounts/{ACCOUNT}"
    token_path = PRIVATE / "service-token.json"
    tokens = cloudflare(ACCOUNT, "GET", base + "/access/service_tokens")["result"]
    matching_tokens = [row for row in tokens if row["name"] == "Invoice Worker origin only"]
    if len(matching_tokens) > 1:
        raise RuntimeError("DuplicateInvoiceServiceTokens")
    token = load(token_path)
    if matching_tokens:
        if not token or token["id"] != matching_tokens[0]["id"]:
            raise RuntimeError("ExistingServiceTokenSecretMissingDoNotRecreate")
    else:
        token = cloudflare(ACCOUNT, "POST", base + "/access/service_tokens", {
            "name": "Invoice Worker origin only", "duration": "8760h",
        })["result"]
        save(token_path, token)
    origin_apps = [row for row in apps if row.get("domain") == ORIGIN]
    if len(origin_apps) > 1 or (origin_apps and origin_apps[0]["name"] != "Invoice private origin"):
        raise RuntimeError("OriginApplicationOwnershipUnclear")
    source = origin_apps[0] if origin_apps else cloudflare(ACCOUNT, "POST", base + "/access/apps", {
        "name": "Invoice private origin", "domain": ORIGIN, "type": "self_hosted",
        "session_duration": "8h", "app_launcher_visible": False, "service_auth_401_redirect": False,
    })["result"]
    source_policies = cloudflare(ACCOUNT, "GET", base + f"/access/apps/{source['id']}/policies")["result"]
    if any(row["name"] != "Invoice Worker service token only" for row in source_policies):
        raise RuntimeError("UnexpectedOriginPolicies")
    if not source_policies:
        cloudflare(ACCOUNT, "POST", base + f"/access/apps/{source['id']}/policies", {
            "name": "Invoice Worker service token only", "decision": "non_identity", "precedence": 1,
            "include": [{"service_token": {"token_id": token["id"]}}],
        })
    organization = cloudflare(ACCOUNT, "GET", base + "/access/organizations")["result"]
    team_domain = organization["auth_domain"]
    tunnels = cloudflare(ACCOUNT, "GET", base + "/cfd_tunnel")["result"]
    matches = [row for row in tunnels if row["name"] == NAME and not row.get("deleted_at")]
    if len(matches) > 1:
        raise RuntimeError("DuplicateInvoiceTunnels")
    tunnel = matches[0] if matches else cloudflare(ACCOUNT, "POST", base + "/cfd_tunnel", {
        "name": NAME, "config_src": "cloudflare",
    })["result"]
    configuration.update(origin_app=source["id"], origin_aud=source["aud"], access_issuer="https://" + team_domain,
                         tunnel_id=tunnel["id"], worker=WORKER, vercel_project=PROJECT, vercel_team=TEAM,
                         frontend_origin="https://" + FRONTEND, publicOrigin="https://" + PUBLIC,
                         originPort=18860, metricsPort=18861)
    save(PRIVATE / "cloud-config.json", configuration)
    ingress = {"config": {"ingress": [{"hostname": ORIGIN, "service": "http://127.0.0.1:18860",
        "originRequest": {"access": {"required": True, "teamName": team_domain.split(".")[0], "audTag": [source["aud"]]}}},
        {"service": "http_status:404"}]}}
    cloudflare(ACCOUNT, "PUT", base + f"/cfd_tunnel/{tunnel['id']}/configurations", ingress)
    saved_ingress = cloudflare(ACCOUNT, "GET", base + f"/cfd_tunnel/{tunnel['id']}/configurations")["result"]
    save(PRIVATE / "recovery/tunnel-protected-configuration.json", saved_ingress)
    token_value = cloudflare(ACCOUNT, "GET", base + f"/cfd_tunnel/{tunnel['id']}/token")["result"]
    if not isinstance(token_value, str) or not token_value:
        raise RuntimeError("TunnelTokenUnavailable")
    # 令牌只写受限本机文件，绝不打印、放入argv或前端。
    (PRIVATE / "tunnel-token.txt").write_text(token_value, encoding="utf-8")
    for name in ("origin-key.txt", "frontend-key.txt"):
        path = PRIVATE / name
        if not path.exists():
            path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
    configuration["originKeyFile"] = str(PRIVATE / "origin-key.txt")
    configuration["infrastructureConfigured"] = False
    configuration["ready"] = False
    save(PRIVATE / "cloud-config.json", configuration)
    print({"stage": "access-and-protected-tunnel-configured", "public_app": application["id"], "origin_app": source["id"], "tunnel": tunnel["id"]})


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
