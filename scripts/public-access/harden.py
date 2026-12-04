"""只向已存在共享规则集追加发票主机规则，不覆盖其他项目或域名级设置。"""

from managed import PRIVATE, cloudflare, load, save


def main():
    config = load(PRIVATE / "cloud-config.json")
    account, zone = config["account"], config["zone"]
    hosts = f'http.host in {{"{config["public"]}" "{config["origin"]}"}}'
    definitions = {
        "http_request_cache_settings": {"ref": "invoice_private_cache_bypass", "description": "Invoice protected responses do not share cache",
            "expression": "(" + hosts + ")", "action": "set_cache_settings", "action_parameters": {"cache": False}, "enabled": True},
        "http_request_dynamic_redirect": {"ref": "invoice_https_redirect", "description": "Invoice HTTPS preserving method and query",
            "expression": '(' + hosts + ' and not ssl and not starts_with(http.request.uri.path, "/.well-known/acme-challenge/"))',
            "action": "redirect", "action_parameters": {"from_value": {"preserve_query_string": True, "status_code": 308,
            "target_url": {"expression": 'concat("https://", http.host, http.request.uri.path)'}}}, "enabled": True},
    }
    results = {}
    for phase, rule in definitions.items():
        current = cloudflare(account, "GET", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint")["result"]
        snapshot = PRIVATE / f"recovery/{phase}-before.json"
        if not snapshot.exists():
            save(snapshot, current)
        owned = [row for row in current["rules"] if row.get("ref") == rule["ref"]]
        if len(owned) > 1:
            raise RuntimeError("DuplicateProjectRule")
        if owned:
            if any(owned[0].get(key) != value for key, value in rule.items()):
                raise RuntimeError("ProjectRuleDriftRequiresInspection")
        else:
            cloudflare(account, "POST", f"/zones/{zone}/rulesets/{current['id']}/rules", rule)
        after = cloudflare(account, "GET", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint")["result"]
        for previous in current["rules"]:
            if not any(row == previous for row in after["rules"]):
                raise RuntimeError("UnrelatedSecurityRuleChanged")
        results[phase] = after
    results["ssl"] = cloudflare(account, "GET", f"/zones/{zone}/settings/ssl")["result"]["value"]
    results["minimum_tls"] = cloudflare(account, "GET", f"/zones/{zone}/settings/min_tls_version")["result"]["value"]
    if results["ssl"] != "strict" or results["minimum_tls"] not in ("1.2", "1.3"):
        raise RuntimeError("SharedTlsRequiresSeparateCompatibilityDecision")
    save(PRIVATE / "security-readback.json", results)
    print({"project_https_redirect": True, "project_cache_bypass": True, "shared_tls_unchanged": True})


if __name__ == "__main__":
    main()
