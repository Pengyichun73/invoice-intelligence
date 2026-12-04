"""在限制已读回且连接器就绪后，仅发布发票两个主机名的路由。"""

import json

from managed import PRIVATE, call, cloudflare, load, save, vercel


def main():
    config = load(PRIVATE / "cloud-config.json")
    account, zone = config["account"], config["zone"]
    if not load(PRIVATE / "worker-deployment.json") or not load(PRIVATE / "frontend-deployment.json"):
        raise RuntimeError("VerifiedDeploymentBindingsRequired")
    base = f"/accounts/{account}"
    for app_key, expected_decision in (("public_app", "allow"), ("origin_app", "non_identity")):
        rows = cloudflare(account, "GET", base + f"/access/apps/{config[app_key]}/policies")["result"]
        if len(rows) != 1 or rows[0]["decision"] != expected_decision or rows[0].get("exclude") or rows[0].get("require"):
            raise RuntimeError("AccessPolicyNotExclusive")
        expected = [{"email": {"email": config["owner_email"]}}] if app_key == "public_app" else [{"service_token": {"token_id": load(PRIVATE / "service-token.json")["id"]}}]
        if rows[0]["include"] != expected:
            raise RuntimeError("AccessPolicyScopeMismatch")
    tunnel = cloudflare(account, "GET", base + f"/cfd_tunnel/{config['tunnel_id']}")["result"]
    if tunnel["status"] != "healthy":
        raise RuntimeError("TunnelMustBeHealthyBeforeRoute")
    remote = cloudflare(account, "GET", base + f"/cfd_tunnel/{config['tunnel_id']}/configurations")["result"]
    ingress = remote["config"]["ingress"][0]
    if ingress["hostname"] != config["origin"] or ingress["originRequest"]["access"] != {
        "required": True, "teamName": config["access_issuer"].split("//")[1].split(".")[0], "audTag": [config["origin_aud"]]
    }:
        raise RuntimeError("ConnectorAccessValidationNotBound")
    dns = cloudflare(account, "GET", f"/zones/{zone}/dns_records", query={"per_page": 100})["result"]
    origins = [row for row in dns if row["name"] == config["origin"]]
    pages = [row for row in dns if row["name"] == config["public"]]
    if len(origins) != 1 or len(pages) != 1:
        raise RuntimeError("ExistingInvoiceDnsOwnershipAmbiguous")
    source = origins[0]
    target = config["tunnel_id"] + ".cfargotunnel.com"
    if source["content"] != target or not source["proxied"]:
        cloudflare(account, "PUT", f"/zones/{zone}/dns_records/{source['id']}", {
            "type": "CNAME", "name": source["name"], "content": target, "proxied": True, "ttl": 1,
            "comment": "Invoice Access protected Named Tunnel",
        })
    page = pages[0]
    if not page["proxied"]:
        cloudflare(account, "PATCH", f"/zones/{zone}/dns_records/{page['id']}", {"proxied": True, "ttl": 1})
    routes = cloudflare(account, "GET", f"/zones/{zone}/workers/routes")["result"]
    pattern = config["public"] + "/*"
    matching = [row for row in routes if row["pattern"] == pattern]
    if matching and any(row.get("script") != config["worker"] for row in matching):
        raise RuntimeError("ExistingRouteOwnedByAnotherWorker")
    if not matching:
        cloudflare(account, "POST", f"/zones/{zone}/workers/routes", {"pattern": pattern, "script": config["worker"]})
    config["routesActivated"] = True
    config["ready"] = False
    save(PRIVATE / "cloud-config.json", config)
    save(PRIVATE / "routing-readback.json", {
        "dns": cloudflare(account, "GET", f"/zones/{zone}/dns_records", query={"per_page": 100})["result"],
        "worker_routes": cloudflare(account, "GET", f"/zones/{zone}/workers/routes")["result"],
    })
    print({"routes_activated": True, "domain": config["public"], "acceptance_complete": False})


if __name__ == "__main__":
    main()
