"""真实OIDC和真实隔离API页面链路；不伪造任何业务响应。"""

import argparse
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

PAGES = [
    "dashboard",
    "extraction",
    "admissions",
    "examples",
    "semantics",
    "alias-annotations",
    "alias-list",
    "conflicts",
    "indexes",
    "evaluations",
    "effectiveness",
    "model-effectiveness",
    "gold",
    "frozen-gold",
    "operations",
    "audits",
]
TITLES = dict(
    zip(
        PAGES,
        [
            "发票处理与治理总览",
            "发票提取，逐项核对。",
            "记忆准入队列",
            "案例库",
            "字段目录",
            "原件字段标注",
            "同义字段列表",
            "字段映射冲突",
            "索引治理",
            "评估结果",
            "记忆效果",
            "模型效果",
            "Gold 裁决",
            "冻结数据",
            "后台治理操作",
            "审计记录",
        ],
    )
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    folder = args.folder.resolve()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["project"].startswith("branch-acceptance-")
    accounts = json.loads((folder / "accounts.json").read_text(encoding="utf-8"))
    refs = json.loads((folder / "evidence/references.json").read_text(encoding="utf-8"))
    output = folder / "browser"
    output.mkdir(exist_ok=True)
    writes, errors, matrix, failures, requests = [], [], [], [], []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def proxy(self):
            length = int(self.headers.get("content-length", 0))
            connection = http.client.HTTPConnection(
                "127.0.0.1", manifest["ports"]["api"], timeout=120
            )
            connection.request(
                self.command,
                self.path,
                body=self.rfile.read(length) if length else None,
                headers={k: v for k, v in self.headers.items() if k.lower() != "host"},
            )
            response = connection.getresponse()
            body = response.read()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length"}:
                    self.send_header(key, value)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            connection.close()

        def do_POST(self):
            if self.path.startswith("/api/v1/"):
                self.proxy()
            else:
                self.send_error(404)

        def do_GET(self):
            if self.path.startswith("/api/v1/"):
                return self.proxy()
            path = urlparse(self.path).path
            target = (
                (folder / "frontend" / path.lstrip("/")).resolve()
                if path.startswith("/assets/")
                else folder / "frontend/index.html"
            )
            if not target.is_relative_to((folder / "frontend").resolve()) or not target.is_file():
                return self.send_error(404)
            content = target.read_bytes()
            self.send_response(200)
            self.send_header(
                "content-type",
                "text/javascript"
                if target.suffix == ".js"
                else "text/css"
                if target.suffix == ".css"
                else "text/html",
            )
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", manifest["ports"]["frontend"]), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(
                headless=True,
                executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            context = browser.new_context(
                viewport={"width": 1440, "height": 1000}, reduced_motion="reduce"
            )

            def restrict(route):
                url = urlparse(route.request.url)
                if url.hostname != "127.0.0.1" or url.port not in set(manifest["ports"].values()):
                    return route.abort()
                return route.continue_()

            context.route("**/*", restrict)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(error.name))

            def response_event(response):
                path = urlparse(response.url).path
                if path.startswith("/api/v1/"):
                    requests.append(
                        {
                            "method": response.request.method,
                            "path": path,
                            "status": response.status,
                            "actor": "a-admin",
                        }
                    )

            page.on("response", response_event)
            page.on(
                "request",
                lambda request: (
                    writes.append(urlparse(request.url).path)
                    if request.method != "GET" and urlparse(request.url).path.startswith("/api/v1/")
                    else None
                ),
            )
            page.goto(
                f"http://127.0.0.1:{manifest['ports']['frontend']}/", wait_until="networkidle"
            )
            page.get_by_role("button", name="使用项目账号登录", exact=True).click()
            page.wait_for_url("**/realms/**")
            page.locator("#username").fill("a-admin")
            page.locator("#password").fill(accounts["a-admin"]["password"])
            page.locator("#kc-login").click()
            page.wait_for_url(
                f"http://127.0.0.1:{manifest['ports']['frontend']}/**", wait_until="networkidle"
            )
            page.locator(".workspace-sidebar").wait_for()
            sizes = (
                ((320, 844, 100), (1440, 1000, 100))
                if args.quick
                else (
                    (1440, 1000, 100),
                    (1024, 900, 100),
                    (768, 1024, 100),
                    (390, 844, 100),
                    (320, 844, 100),
                    (812, 375, 100),
                    (390, 844, 200),
                )
            )
            for width, height, scale in sizes:
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate(
                    "scale => document.documentElement.style.fontSize = `${scale}%`", scale
                )
                for theme in ("light", "dark"):
                    page.evaluate(
                        "theme => { document.documentElement.dataset.theme = theme }", theme
                    )
                    for key in ["extraction"] if args.quick else PAGES:
                        page.evaluate("key => location.hash = key", key)
                        page.get_by_role("heading", name=TITLES[key], exact=True).wait_for()
                        page.wait_for_load_state("networkidle")
                        overflow = page.evaluate(
                            "document.documentElement.scrollWidth > innerWidth + 1"
                        )
                        if overflow:
                            page.screenshot(
                                path=str(output / f"failure-{key}-{width}-{theme}.png"),
                                full_page=True,
                            )
                            boxes = page.evaluate(
                                """() => [...document.querySelectorAll('body *')]
                                .filter(e => e.getBoundingClientRect().right>innerWidth+1)
                                .map(e => { const r=e.getBoundingClientRect(),s=getComputedStyle(e);
                                return {tag:e.tagName,cls:e.className,width:r.width,right:r.right,
                                minWidth:s.minWidth,display:s.display,overflowX:s.overflowX}
                                }).slice(0,30)"""
                            )
                            (output / "overflow.json").write_text(
                                json.dumps(boxes, ensure_ascii=False, indent=2), encoding="utf-8"
                            )
                        matrix.append(
                            {
                                "page": key,
                                "width": width,
                                "theme": theme,
                                "scale": scale,
                                "overflow": overflow,
                            }
                        )
                        assert not overflow, (key, width, theme)
                        if width in {320, 390, 1440} and scale == 100:
                            page.screenshot(
                                path=str(output / f"{key}-{width}-{theme}.png"), full_page=True
                            )
            page.set_viewport_size({"width": 1440, "height": 1000})
            page.evaluate("document.documentElement.style.fontSize='100%'")
            assert not writes, writes
            if refs.get("browser_training_job") and not args.quick:
                page.goto(
                    f"http://127.0.0.1:{manifest['ports']['frontend']}/#operations?jobType=training&jobId={refs['browser_training_job']}",
                    wait_until="networkidle",
                )
                page.get_by_label("取消原因", exact=True).fill("synthetic explicit UI cancellation")
                before = len(writes)
                page.get_by_role("button", name="取消任务", exact=True).click()
                confirmation = page.get_by_role("dialog", name="确认治理操作")
                confirmation.wait_for()
                assert len(writes) == before
                confirmation.get_by_text(
                    "synthetic explicit UI cancellation", exact=True
                ).wait_for()
                assert confirmation.get_by_role("textbox").count() == 0
                confirmation.get_by_role("button", name="登记取消训练", exact=True).click()
                page.wait_for_load_state("networkidle")
                assert len(writes) == before + 1
                page.reload(wait_until="networkidle")
                assert len(writes) == before + 1
                token = page.evaluate(
                    """() => { for (const key of Object.keys(sessionStorage)) {
                    if (key.startsWith('oidc.user:')) {
                    return JSON.parse(sessionStorage.getItem(key)).access_token
                    } } }"""
                )
                saved = context.request.get(
                    f"http://127.0.0.1:{manifest['ports']['api']}/api/v1/training/jobs/{refs['browser_training_job']}",
                    headers={"Authorization": f"Bearer {token}"},
                ).json()
                assert saved["cancel_requested_at"] is not None
            assert not [request for request in requests if request["status"] >= 500]
            context.close()
            browser.close()
    except Exception as error:
        failures.append({"type": type(error).__name__, "message": str(error)[:300]})
    finally:
        server.shutdown()
        server.server_close()
    report = {
        "passed": not failures and not errors and len(matrix) == (4 if args.quick else 224),
        "quick": args.quick,
        "matrix": matrix,
        "writes": writes,
        "requests": requests,
        "page_errors": errors,
        "failures": failures,
        "real_backend": True,
    }
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "passed": report["passed"],
                "scenarios": len(matrix),
                "writes": len(writes),
                "failures": failures,
            },
            ensure_ascii=True,
        )
    )
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
