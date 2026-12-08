"""真实构建、全拦截治理发布链路；不连接业务后端。"""

import json
import os
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DIST = Path(os.environ.get("FRONTEND_TEST_DIST", ROOT / ".taste-skill/preview"))
OUTPUT = Path(os.environ.get("FRONTEND_TEST_OUTPUT", ROOT / "artifacts/governance-browser"))
BASE = "/api/v1/field-semantics/catalog-publications"


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    writes, errors, scenarios = [], [], []
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe", headless=True,
        )
        for scope in ("field_only", "paired"):
            state = {"status": "index_ready" if scope == "field_only" else "case_index_ready",
                     "fail": True, "reads": 0}

            def record():
                return {"publication_id": "governance-fixture", "validation_mode": "governance",
                        "release_scope": scope, "status": state["status"], "accuracy_status": "not_run",
                        "stages": {}, "reason_code": "synthetic", "new_request_required": False,
                        "snapshot": {"preview": {"digest": "d" * 64}}}

            def intercept(route):
                request = route.request
                url = urlparse(request.url)
                if url.hostname != "governance.test":
                    return route.abort()
                path = url.path
                if path.startswith("/api/"):
                    if request.method != "GET":
                        writes.append({"path": path, "scope": scope})
                        assert request.headers.get("idempotency-key")
                        if path == BASE + "/governance-fixture/governance-check":
                            assert request.post_data_json == {"expected_digest": "d" * 64}
                            if state["fail"]:
                                state["fail"] = False
                                return route.fulfill(status=409, json={
                                    "code": "conflict", "message": "来源已变化，请读取保存状态",
                                })
                            state["status"] = "waiting_switch"
                        elif path == BASE + "/governance-fixture/activate":
                            state["status"] = "completed"
                        else:
                            raise AssertionError("Unexpected write: " + path)
                        return route.fulfill(json=record())
                    if path == BASE + "/governance-fixture":
                        state["reads"] += 1
                        return route.fulfill(json=record())
                    if path == BASE:
                        return route.fulfill(json=[record()])
                    if path == BASE + "/overview":
                        return route.fulfill(json={"release_status": "not_published"})
                    if path == "/api/v1/field-semantics":
                        return route.fulfill(json={"definitions": [], "alias_candidates": []})
                    if path == "/api/v1/field-semantics/catalogs":
                        return route.fulfill(json=[])
                    if path == "/api/v1/health":
                        return route.fulfill(json={"status": "ok"})
                    return route.fulfill(status=503, json={"message": "Isolated dependency"})
                file = DIST / path.lstrip("/") if path.startswith("/assets/") else DIST / "index.html"
                assert file.resolve().is_relative_to(DIST.resolve())
                kind = "text/javascript" if file.suffix == ".js" else "text/css" if file.suffix == ".css" else "text/html"
                return route.fulfill(body=file.read_bytes(), content_type=kind)

            context = browser.new_context(viewport={"width": 1440, "height": 1000}, reduced_motion="reduce")
            context.add_init_script("sessionStorage.setItem('catalog-publication-selected', 'governance-fixture')")
            context.route("**/*", intercept)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("https://governance.test/#semantics", wait_until="networkidle")
            panel = page.get_by_role("region", name="日常治理发布")
            panel.wait_for()
            assert panel.get_by_role("textbox").count() == 0
            assert panel.get_by_role("button", name="准备案例索引").count() == 0
            for width, height in ((1440, 1000), (390, 844), (320, 844), (812, 375)):
                page.set_viewport_size({"width": width, "height": height})
                for theme in ("light", "dark"):
                    page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    page.screenshot(path=str(OUTPUT / f"{scope}-{width}-{theme}.png"), full_page=True)
                    scenarios.append({"scope": scope, "width": width, "theme": theme})
            page.set_viewport_size({"width": 1440, "height": 1000})
            before = len(writes)
            page.reload(wait_until="networkidle")
            assert len(writes) == before
            panel.get_by_role("button", name="检查来源与索引").click()
            page.get_by_role("alert").filter(has_text="数据已发生变化").wait_for()
            reads = state["reads"]
            page.get_by_role("button", name="读取保存状态", exact=True).click()
            page.wait_for_function("() => !document.querySelector('.publication-progress [aria-busy=true]')")
            panel.get_by_role("button", name="检查来源与索引").click()
            panel.get_by_role("button", name="确认发布与切换").wait_for()
            assert state["reads"] > reads
            before = len(writes)
            panel.get_by_role("button", name="确认发布与切换").click()
            dialog = page.get_by_role("dialog", name="确认切换当前发布")
            dialog.wait_for()
            assert len(writes) == before
            assert dialog.get_by_role("button", name="确认发布", exact=True).is_disabled()
            dialog.get_by_role("button", name="取消", exact=True).click()
            assert len(writes) == before
            panel.get_by_role("button", name="确认发布与切换").click()
            dialog.get_by_role("textbox").fill("隔离环境合成确认")
            dialog.get_by_role("button", name="确认发布", exact=True).click()
            panel.get_by_text("尚未进行 Gold 准确性评估。", exact=False).wait_for()
            assert len(writes) == before + 1
            before = len(writes)
            page.reload(wait_until="networkidle")
            panel.wait_for()
            assert len(writes) == before
            context.close()
        browser.close()
    assert not errors, errors
    assert len(writes) == 6
    (OUTPUT / "report.json").write_text(json.dumps({
        "passed": True, "scenarios": scenarios, "mock_writes": writes, "page_errors": errors,
        "real_backend_requests": 0,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"passed": True, "scenarios": len(scenarios), "mock_writes": len(writes)}))


if __name__ == "__main__":
    main()
