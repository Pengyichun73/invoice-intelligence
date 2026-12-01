"""真实开发环境的独立会话验收；只允许业务 GET，不保存业务正文或认证信息。"""

import argparse
import importlib.util
import json
import re
from pathlib import Path
from urllib.parse import urlparse

from branch_acceptance.live_policy import request_failure_kind, response_kind
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--matrix", action="store_true", help="增加管理员16页双主题7尺寸矩阵")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    credentials = ROOT / "secrets/acceptance-users.txt"
    report = {
        "kind": "live-development-readonly",
        "roles": [],
        "matrix": [],
        "blocked_writes": [],
        "page_errors": [],
        "server_errors": [],
        "http_errors": [],
        "network_errors": [],
        "expected_access_denials": [],
        "cancelled_reads": 0,
        "human_required": [],
        "passed": False,
    }
    if not credentials.is_file():
        report["human_required"].append("缺少独立测试账号配置；请配置 acceptance-users.txt")
        (args.output / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return 2
    accounts = json.loads(credentials.read_text(encoding="utf-8"))
    roles = [
        ("reviewer", "/api/v1/reviews", "/api/v1/memory/admissions?limit=1"),
        ("governor", "/api/v1/memory/admissions?limit=1", "/api/v1/reviews"),
    ]
    if args.matrix:
        accounts["admin"] = {
            "username": "admin",
            "password": (ROOT / "secrets/acceptance_admin_password.txt")
            .read_text(encoding="utf-8")
            .strip(),
        }
        roles.append(("admin", "/api/v1/reviews", None))
    spec = importlib.util.spec_from_file_location(
        "branch_browser_catalog", ROOT / "frontend/tests/branch.browser.py"
    )
    catalog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(catalog)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=CHROME)
        try:
            for role, allowed, denied in roles:
                if role not in accounts:
                    report["human_required"].append(f"缺少 {role} 独立测试账号")
                    continue
                context = browser.new_context(
                    viewport={"width": 1440, "height": 1000}, reduced_motion="reduce"
                )

                def restrict(route):
                    request = route.request
                    url = urlparse(request.url)
                    if url.hostname != "127.0.0.1" or url.port not in {15173, 18080, 8200}:
                        return route.abort()
                    if url.path.startswith("/api/") and request.method not in {
                        "GET",
                        "HEAD",
                        "OPTIONS",
                    }:
                        report["blocked_writes"].append(
                            {"method": request.method, "path": url.path}
                        )
                        return route.abort()
                    return route.continue_()

                context.route("**/*", restrict)
                page = context.new_page()
                page.on("pageerror", lambda error: report["page_errors"].append(error.name))

                def record_response(response):
                    path = urlparse(response.url).path
                    if not path.startswith("/api/v1/"):
                        return
                    kind = response_kind(role, response.status)
                    item = {"path": path, "status": response.status, "role": role}
                    if kind == "http_error":
                        report["http_errors"].append(item)
                    elif kind == "expected_access_denial":
                        report["expected_access_denials"].append(item)
                    if response.status >= 500:
                        report["server_errors"].append(item)

                def record_failed_request(request):
                    path = urlparse(request.url).path
                    if not path.startswith("/api/v1/"):
                        return
                    kind = request_failure_kind(request.method, request.failure)
                    if kind == "cancelled_read":
                        report["cancelled_reads"] += 1
                    else:
                        report["network_errors"].append({"path": path, "role": role})

                page.on("response", record_response)
                page.on("requestfailed", record_failed_request)
                page.goto("http://127.0.0.1:15173/", wait_until="networkidle")
                page.get_by_role("button", name="使用项目账号登录", exact=True).wait_for()
                if role == "reviewer":
                    for width in (1440, 390):
                        page.set_viewport_size({"width": width, "height": 1000})
                        for theme in ("light", "dark"):
                            if page.locator("html").get_attribute("data-theme") != theme:
                                page.get_by_role(
                                    "button",
                                    name=("切换深色主题" if theme == "dark" else "切换浅色主题"),
                                    exact=True,
                                ).click()
                            assert not page.evaluate(
                                "document.documentElement.scrollWidth > innerWidth + 1"
                            )
                            page.screenshot(
                                path=str(args.output / f"login-{theme}-{width}.png"), full_page=True
                            )
                    page.set_viewport_size({"width": 1440, "height": 1000})
                page.get_by_role("button", name="使用项目账号登录", exact=True).click()
                page.wait_for_url("**/realms/**", wait_until="networkidle")
                assert urlparse(page.url).port == 18080
                page.locator("#username").fill(accounts[role]["username"])
                page.locator("#password").fill(accounts[role]["password"])
                page.locator("#kc-login").click()
                page.wait_for_url(re.compile(r"http://127\.0\.0\.1:15173/.*"))
                page.locator(".workspace-sidebar").wait_for(timeout=30000)
                page.wait_for_load_state("networkidle")
                token = page.evaluate("""() => {
                    for (const key of Object.keys(sessionStorage)) {
                        if (key.startsWith('oidc.user:')) {
                            const user = JSON.parse(sessionStorage.getItem(key));
                            if (user.access_token) return user.access_token;
                        }
                    }
                    return null;
                }""")
                assert token
                headers = {"Authorization": f"Bearer {token}"}
                statuses = {
                    "allowed": context.request.get(
                        "http://127.0.0.1:8200" + allowed, headers=headers
                    ).status,
                    "denied": context.request.get(
                        "http://127.0.0.1:8200" + denied, headers=headers
                    ).status
                    if denied
                    else None,
                    "ready": context.request.get(
                        "http://127.0.0.1:8200/api/v1/ready", headers=headers
                    ).status,
                }
                assert statuses == {
                    "allowed": 200,
                    "denied": 403 if denied else None,
                    "ready": 200,
                }, statuses
                if role == "admin":
                    for width, height, scale in (
                        (1440, 1000, 100),
                        (1024, 900, 100),
                        (768, 1024, 100),
                        (390, 844, 100),
                        (320, 844, 100),
                        (812, 375, 100),
                        (390, 844, 200),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        page.evaluate(
                            "scale => document.documentElement.style.fontSize = `${scale}%`",
                            scale,
                        )
                        for theme in ("light", "dark"):
                            page.evaluate(
                                "theme => { document.documentElement.dataset.theme = theme }",
                                theme,
                            )
                            for key in catalog.PAGES:
                                page.evaluate("key => location.hash = key", key)
                                page.get_by_role(
                                    "heading", name=catalog.TITLES[key], exact=True
                                ).wait_for()
                                page.wait_for_load_state("networkidle")
                                overflow = page.evaluate(
                                    "document.documentElement.scrollWidth > innerWidth + 1"
                                )
                                report["matrix"].append(
                                    {
                                        "page": key,
                                        "width": width,
                                        "height": height,
                                        "scale": scale,
                                        "theme": theme,
                                        "overflow": overflow,
                                    }
                                )
                                if key in {"dashboard", "extraction"} and scale == 100:
                                    page.screenshot(
                                        path=str(args.output / f"{key}-{width}-{theme}.png"),
                                        full_page=True,
                                    )
                                assert not overflow, (key, width, theme, scale)
                    page.set_viewport_size({"width": 1440, "height": 1000})
                    page.evaluate("document.documentElement.style.fontSize = '100%'")
                destinations = page.locator(".workspace-sidebar a[href]").evaluate_all(
                    "items => items.map(item => item.getAttribute('href'))"
                )
                visited = []
                for destination in dict.fromkeys(destinations):
                    if not re.fullmatch(r"#[a-z-]+", destination):
                        continue
                    page.evaluate("hash => location.hash = hash", destination)
                    page.wait_for_load_state("networkidle")
                    page.locator("main h1").wait_for()
                    assert not page.evaluate(
                        "document.documentElement.scrollWidth > innerWidth + 1"
                    )
                    visited.append(destination)
                report["roles"].append(
                    {"role": role, "pkce_login": True, "statuses": statuses, "visited": visited}
                )
                context.close()
            report["passed"] = (
                len(report["roles"]) == len(roles)
                and (not args.matrix or len(report["matrix"]) == 224)
                and not report["blocked_writes"]
                and not report["page_errors"]
                and not report["server_errors"]
                and not report["http_errors"]
                and not report["network_errors"]
                and not report["human_required"]
            )
        except Exception as error:
            # 不保存登录表单、页面正文、Cookie、token 或请求体。
            report["failure_type"] = type(error).__name__
        finally:
            browser.close()
            (args.output / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    print(
        json.dumps(
            {
                "passed": report["passed"],
                "roles": len(report["roles"]),
                "matrix": len(report["matrix"]),
                "blocked_writes": len(report["blocked_writes"]),
                "server_errors": len(report["server_errors"]),
                "http_errors": len(report["http_errors"]),
                "network_errors": len(report["network_errors"]),
                "failure_type": report.get("failure_type"),
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
