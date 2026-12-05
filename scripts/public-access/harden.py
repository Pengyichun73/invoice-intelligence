"""只纳入发票主机；免费托管WAF保留原条件并合并范围，不改变其他项目行为。"""

from managed import PRIVATE, cloudflare, load, save


def configure_free_waf(config):
    account, zone = config["account"], config["zone"]
    base = f"/zones/{zone}/rulesets"
    sets = cloudflare(account, "GET", base)["result"]
    matches = [row for row in sets if row.get("name") == "Cloudflare Managed Free Ruleset" and row.get("kind") == "managed" and row.get("phase") == "http_request_firewall_managed"]
    if len(matches) != 1:
        raise RuntimeError("FreeManagedRulesetNotUniquelyAvailableDoNotUpgrade")
    path = base + "/phases/http_request_firewall_managed/entrypoint"
    current = cloudflare(account, "GET", path)["result"]
    snapshot = PRIVATE / "recovery/invoice-managed-waf-before.json"
    if not snapshot.exists():
        save(snapshot, current)
    expression = f'http.host in {{"{config["public"]}" "{config["origin"]}"}}'
    executions = [row for row in current["rules"] if row.get("action") == "execute" and row.get("action_parameters", {}).get("id") == matches[0]["id"]]
    changed_id = None
    if executions:
        # Cloudflare同一Zone只允许一条规则调用同一managed ruleset。
        # 不覆盖其他项目原表达式、ref、动作或override；仅合并发票主机。
        if len(executions) != 1:
            raise RuntimeError("ManagedRulesetExecutionAmbiguous")
        shared = executions[0]
        if shared.get("ref") == "invoice_free_managed" and shared.get("expression") == expression:
            if shared.get("enabled") is not True or shared.get("action_parameters") != {"id": matches[0]["id"], "version": "latest"}:
                raise RuntimeError("InvoiceWafSettingsChangedRequiresInspection")
            return current
        original = load(snapshot)
        originals = [row for row in original["rules"] if row.get("id") == shared["id"]]
        if len(originals) != 1 or not originals[0].get("expression") or originals[0].get("enabled") is not True:
            raise RuntimeError("SharedWafBaselineNotExplicitlyEnabled")
        source = originals[0]
        combined = f'({source["expression"]}) or ({expression})'
        if shared.get("expression") not in (source["expression"], combined):
            raise RuntimeError("SharedWafExpressionChangedRequiresInspection")
        for key in ("ref", "enabled", "action", "action_parameters", "description"):
            if shared.get(key) != source.get(key):
                raise RuntimeError("SharedWafSettingsChangedRequiresInspection")
        if shared.get("expression") != combined:
            payload = {key: shared[key] for key in ("ref", "enabled", "action", "action_parameters", "description") if key in shared}
            payload["expression"] = combined
            cloudflare(account, "PATCH", base + f"/{current['id']}/rules/{shared['id']}", payload)
        changed_id = shared["id"]
    else:
        cloudflare(account, "POST", base + f"/{current['id']}/rules", {
            "ref": "invoice_free_managed", "description": "Invoice free managed WAF", "expression": expression,
            "action": "execute", "action_parameters": {"id": matches[0]["id"], "version": "latest"}, "enabled": True,
        })
    after = cloudflare(account, "GET", path)["result"]
    for previous in current["rules"]:
        if previous.get("id") == changed_id:
            updated = next(row for row in after["rules"] if row.get("id") == changed_id)
            if updated["expression"] != combined or any(updated.get(key) != previous.get(key) for key in ("ref", "enabled", "action", "action_parameters", "description")):
                raise RuntimeError("SharedWafUpdateNotConfirmed")
            continue
        if not any(row == previous for row in after["rules"]):
            raise RuntimeError("UnrelatedWafRuleChanged")
    return after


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
    results["free_managed_waf"] = configure_free_waf(config)
    # 只读取域名共享状态，不修改Zone安全级别或开启Under Attack。
    results["security_level"] = cloudflare(account, "GET", f"/zones/{zone}/settings/security_level")["result"]["value"]
    save(PRIVATE / "security-readback.json", results)
    print({"project_https_redirect": True, "project_cache_bypass": True, "project_free_waf": True, "shared_tls_unchanged": True,
           "under_attack": results["security_level"] == "under_attack"})


if __name__ == "__main__":
    main()
