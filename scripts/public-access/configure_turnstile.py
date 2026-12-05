"""只配置发票专属Turnstile；不更新听书、Access邀请或Zone五秒盾。"""

from managed import PRIVATE, cloudflare, load, save


def main():
    config = load(PRIVATE / "cloud-config.json")
    account, domain = config["account"], config["public"]
    if domain != "invoice.takagihub.online":
        raise RuntimeError("UnexpectedInvoiceDomain")
    base = f"/accounts/{account}/challenges/widgets"
    rows = []
    page = 1
    while page <= 20:
        response = cloudflare(account, "GET", base, query={"per_page": 100, "page": page})
        rows.extend(response["result"])
        if page >= response.get("result_info", {}).get("total_pages", 1):
            break
        page += 1
    else:
        raise RuntimeError("WidgetListingIncomplete")
    name = "Invoice Keycloak login"
    owned = [row for row in rows if row.get("name") == name or domain in row.get("domains", [])]
    if len(owned) > 1:
        raise RuntimeError("MultipleInvoiceWidgetsRequireInspection")
    if not (PRIVATE / "recovery/turnstile-before.json").exists():
        save(PRIVATE / "recovery/turnstile-before.json", owned)
    if owned:
        row = owned[0]
        if row.get("name") != name or row.get("domains") != [domain] or row.get("mode") != "managed" or row.get("clearance_level", "no_clearance") != "no_clearance":
            raise RuntimeError("ExistingWidgetScopeDriftRequiresInspection")
        widget = cloudflare(account, "GET", base + "/" + row["sitekey"])["result"]
    else:
        widget = cloudflare(account, "POST", base, {
            "name": name, "domains": [domain], "mode": "managed", "clearance_level": "no_clearance",
        })["result"]
    previous = load(PRIVATE / "turnstile-widget.json", {})
    if not widget.get("secret") and previous.get("sitekey") == widget.get("sitekey"):
        widget["secret"] = previous.get("secret")
    # 先保存服务端返回，避免中断恢复时丢失新创建的Secret；不自动轮换密钥。
    save(PRIVATE / "turnstile-widget.json", widget)
    if not widget.get("secret"):
        raise RuntimeError("ExistingWidgetSecretUnavailableDoNotRotateAutomatically")
    readback = cloudflare(account, "GET", base + "/" + widget["sitekey"])["result"]
    if readback.get("domains") != [domain] or readback.get("mode") != "managed" or readback.get("clearance_level", "no_clearance") != "no_clearance":
        raise RuntimeError("WidgetConfigurationNotConfirmed")
    save(PRIVATE / "turnstile-readback.json", {key: readback.get(key) for key in ("sitekey", "name", "domains", "mode", "clearance_level")})
    print({"invoice_widget_configured": True, "hostname": domain, "mode": "managed", "pre_clearance": False, "access_policy_unchanged": True})


if __name__ == "__main__":
    main()
