"""验证新界面真实构建，全部API请求拦截；不启动服务或使用真实数据。"""

import json
import os
import struct
import zlib
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DIST = Path(os.environ["FRONTEND_TEST_DIST"])
OUTPUT = Path(os.environ["FRONTEND_TEST_OUTPUT"])


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    errors, writes, checks = [], [], []
    state = {"failure": False, "read_revision": 2, "review_failure": False,
             "review_commit": False, "run_status": "pending_review", "review_facts": 0,
             "submit_conflict": False}
    rows = [
        dict(
            admission_id=f"candidate-{i}",
            example_id=f"example-{i}",
            document_id="doc-fixture",
            run_id="run-fixture",
            document_type="InvoiceExtraction",
            field_path="invoice_number" if i < 3 else "po_number",
            schema_version="5.0.0",
            catalog_version="catalog-fixture",
            label_type="confirmed_correct",
            reviewed_value="synthetic",
            model_value="synthetic",
            status="pending",
            revision=2,
            created_at="2026-12-08T00:00:00Z",
            updated_at="2026-12-08T00:00:00Z",
        )
        for i in range(1, 4)
    ]
    overview = {
        "operational": {
            "nonempty_retrieval_count": 7,
            "frozen_gold_case_count": 3,
            "frozen_template_group_count": 3,
        },
        "stages": [],
        "since": "2026-12-01T00:00:00Z",
        "until": "2026-12-08T00:00:00Z",
        "latest_benefit_run_id": "benefit-fixture",
        "benefit_status": "insufficient_evidence",
    }
    metrics = {
        "diagnostic_only": True,
        "coverage_sufficient": False,
        "flow_acceptance_passed": False,
        "correct_field_delta": 2,
        "review_reduction_vs_ocr": 0.2,
        "wrong_auto_passes": 1,
        "new_wrong_auto_passes": 1,
        "indexed_source_overlap_case_count": 1,
        "single_annotation_case_count": 1,
        "p95_extra_ms": 100,
    }
    fields = [
        "invoice_unique_code",
        "company_name",
        "invoice_collection_type_desc",
        "invoice_number",
        "po_number",
        "bookkeeping_datetime",
        "buyer_name",
        "attribute_1",
        "seller_name",
        "invoice_total_amount",
        "invoice_total_tax_amount",
        "invoice_total_tax_price",
        "invoice_date",
        "currency",
        "is_seal",
        "invoice_remark",
        "batch_code",
        "voucher_number",
    ]
    review = {
        "review_id": "review-fixture",
        "run_id": "run-fixture",
        "status": "pending_review",
        "revision": 1,
        "current_invoice": dict.fromkeys(fields),
        "can_resume": False,
        "request": {
            "fields": [
                {
                    "field_path": "po_number",
                    "current_value": None,
                    "triggered_rules": ["field_presence"],
                    "reasons": [],
                }
            ],
            "field_bindings": [],
            "evidence_sources": [],
        },
    }
    review["current_invoice"]["invoice_number"] = "INV-000001"
    review["request"]["fields"].append(
        {
            "field_path": "invoice_number",
            "current_value": "INV-000001",
            "triggered_rules": ["ocr_vision_consistency"],
            "reasons": [],
        }
    )
    review["request"]["evidence_sources"] = [
        {
            "field_path": "invoice_number",
            "source_type": "ocr",
            "source_id": "fixture-ocr",
            "candidate_values": ["INV-000002"],
            "bounding_box": [0, 0, 1, 1],
            "page_number": 1,
            "comparison_outcome": "conflicting",
        }
    ]

    review["page_quality"] = [{"page_number": 1, "width": 1, "height": 1}]

    def check_field_draft(row, *, crop=False):
        before = len(writes)
        candidate = row.get_by_role("combobox", name="invoice_number 候选修正值")
        candidate.focus()
        if crop:
            expect(row.get_by_role("img", name="当前字段在原件中的位置")).to_be_visible()
        candidate.select_option(index=1)
        editor = row.get_by_role("textbox", name="修正值", exact=True)
        expect(editor).to_have_value("INV-000002")
        editor.fill("0012345678901234567890123456789012345678901234567890")
        expect(row.get_by_role("button", name="撤回填入")).to_have_count(0)
        candidate.select_option(index=1)
        undo = row.get_by_role("button", name="撤回填入")
        undo.focus()
        undo.press("Enter")
        expect(editor).to_have_value("0012345678901234567890123456789012345678901234567890")
        assert len(writes) == before

    def route(request_route):
        request = request_route.request
        parsed = urlparse(request.url)
        path = parsed.path
        if parsed.hostname != "optimization.test":
            return request_route.abort()
        if path.startswith("/api/"):
            if path == "/api/v1/runs/run-fixture/progress":
                assert request.method == "GET"
                return request_route.fulfill(json={
                    "run_id": "run-fixture", "status": "pending_review", "queue_status": "done",
                    "checkpoint": {"last_finished_node": "validate_extraction",
                                   "next_nodes": ["request_human_review"],
                                   "refinement_route_reason": "controlled_review",
                                   "text_review_observation": "summary_response_received"},
                })
            if path == "/api/v1/model-effectiveness/events":
                assert request.method == "GET"
                if state.get("deny_model_events"):
                    return request_route.fulfill(status=403, json={"message": "forbidden"})
                return request_route.fulfill(json={"events": [], "has_more": False})
            if request.method not in {"GET", "HEAD"}:
                body = request.post_data_json
                writes.append({"path": path, "body": body})
                if path == "/api/v1/memory/admissions/batch/approve":
                    if state["failure"]:
                        return request_route.fulfill(
                            status=503, json={"message": "synthetic unavailable"}
                        )
                    rows[0].update(status="approved", revision=3)
                    return request_route.fulfill(
                        json={
                            "succeeded_count": 1,
                            "failed_count": 1,
                            "items": [
                                {"admission_id": "candidate-1", "succeeded": True, "result": {
                                    "admission": {"admission_id": "candidate-1", "revision": 3},
                                    "decision": {"decision_id": "decision-fixture", "revision": 3},
                                }},
                                {
                                    "admission_id": "candidate-2",
                                    "succeeded": False,
                                    "error_type": "ResourceConflictError",
                                    "error_message": "Memory admission revision is stale",
                                },
                            ],
                        }
                    )
                if path.endswith("/claim"):
                    review.update(
                        status="claimed", revision=review["revision"] + 1,
                        lease_expires_at="2099-01-01T00:00:00Z"
                    )
                    return request_route.fulfill(
                        json={"task": review, "lease_token": "a" * 64}
                    )
                if path == "/api/v1/reviews/review-fixture/submit" and state["review_failure"]:
                    if state["submit_conflict"]:
                        state["submit_conflict"] = False
                        review.update(status="pending_review", revision=review["revision"] + 1)
                        return request_route.fulfill(status=409, json={"message": "changed"})
                    if state["review_commit"]:
                        review.update(status="submitted", revision=review["revision"] + 1)
                        state.update(run_status="completed", review_facts=state["review_facts"] + 1)
                    return request_route.abort("connectionfailed")
                return request_route.fulfill(
                    status=409, json={"message": "unexpected synthetic write"}
                )
            if path.endswith("/effectiveness/overview"):
                return request_route.fulfill(json=overview)
            if path.endswith("/effectiveness/stages"):
                return request_route.fulfill(json={"stages": []})
            if path.endswith("/effectiveness/scenarios"):
                return request_route.fulfill(
                    json={
                        "run_id": "benefit-fixture",
                        "scenarios": [],
                        "benefit_status": "insufficient_evidence",
                        "blocker_codes": ["indexed_source_overlap"],
                    }
                )
            if path.endswith("/effectiveness/runs/benefit-fixture"):
                return request_route.fulfill(
                    json={
                        "run_id": "benefit-fixture",
                        "status": "completed",
                        "case_count": 3,
                        "template_group_count": 3,
                        "index_version": "index-fixture",
                        "model_version": "model-fixture",
                        "prompt_version": "prompt-fixture",
                        "metrics": metrics,
                        "scenarios": [],
                    }
                )
            if path == "/api/v1/memory/admissions":
                return request_route.fulfill(json={"items": rows, "next_cursor": None})
            if path.startswith("/api/v1/memory/admissions/candidate-"):
                item = dict(next(item for item in rows if path.endswith(item["admission_id"])))
                item["revision"] = state["read_revision"]
                return request_route.fulfill(json=item)
            if path.endswith("/catalog-publications/pub-fixture"):
                return request_route.fulfill(
                    json={
                        "publication_id": "pub-fixture",
                        "validation_mode": "governance",
                        "release_scope": "field_only",
                        "status": "snapshot",
                        "snapshot": {
                            "preview": {
                                "digest": "fixture",
                                "added": [],
                                "retained": [],
                                "removed": [],
                                "conflicts": [],
                                "previous": {"active_catalog_version": "old-fixture"},
                            }
                        },
                        "stages": {},
                        "overview": {"active_catalog_version": "active-fixture"},
                        **state.get("publication_override", {}),
                    }
                )
            if path == "/api/v1/runs/run-fixture":
                return request_route.fulfill(
                    json={
                        "run_id": "run-fixture",
                        "document_id": "doc-fixture",
                        "status": state["run_status"],
                    }
                )
            if path == "/api/v1/runs/run-completed":
                return request_route.fulfill(
                    json={
                        "run_id": "run-completed",
                        "document_id": "doc-fixture",
                        "status": "completed",
                    }
                )
            if path in {"/api/v1/runs/run-completed/result", "/api/v1/runs/run-fixture/result"}:
                return request_route.fulfill(
                    json={
                        "run_id": path.split("/")[4],
                        "result": {
                            "invoice": {**dict.fromkeys(fields), "invoice_number": "INV-000001"},
                            "field_evidence": [],
                            "anomalies": [],
                            "ocr_comparisons": [
                                {
                                    "canonical_field_path": "invoice_number",
                                    "vision_candidates": ["INV-000001"],
                                    "ocr_candidates": ["INV-000002"],
                                    "outcome": "conflicting",
                                    "review_required": True,
                                }
                            ],
                            "ocr_observations": [
                                {
                                    "field_path": "invoice_number",
                                    "candidate_values": ["INV-000002"],
                                    "page_number": 1,
                                    "provider_name": "fixture-ocr",
                                    "binding_status": "accepted",
                                }
                            ],
                        },
                    }
                )
            if path == "/api/v1/reviews/run-fixture":
                return request_route.fulfill(json=review)
            if path == "/api/v1/invoice-batches/batch-fixture":
                return request_route.fulfill(json={
                    "batch_id": "batch-fixture", "status": "pending_review", "revision": 1,
                    "files": [], "items": [{"item_id": "item-fixture", "ordinal": 1,
                        "run_id": "run-fixture", "document_id": "doc-fixture",
                        "regions": [{"page_number": 1, "left": 0, "top": 0, "right": 1, "bottom": 1}],
                        "derived_pages": [{"width": 1, "height": 1}]}],
                })
            if path in {"/api/v1/documents/doc-fixture/preview", "/api/v1/invoice-batches/batch-fixture/items/item-fixture/pages/1"}:
                def chunk(name, data):
                    return struct.pack("!I", len(data)) + name + data + struct.pack(
                        "!I", zlib.crc32(name + data)
                    )
                image = b"\x89PNG\r\n\x1a\n" + chunk(
                    b"IHDR", struct.pack("!2I5B", 1, 1, 8, 2, 0, 0, 0)
                ) + chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff")) + chunk(b"IEND", b"")
                return request_route.fulfill(body=image, content_type="image/png")
            if path in {"/api/v1/runs", "/api/v1/invoice-batches", "/api/v1/evaluations/jobs"}:
                return request_route.fulfill(json=[])
            if path.endswith("/indexes"):
                return request_route.fulfill(json={"versions": []})
            return request_route.fulfill(status=503, json={"message": "isolated unavailable"})
        file = DIST / path.lstrip("/") if path.startswith("/assets/") else DIST / "index.html"
        if not file.is_file() or not file.resolve().is_relative_to(DIST.resolve()):
            return request_route.fulfill(status=404)
        kind = {".js": "text/javascript", ".css": "text/css"}.get(file.suffix, "text/html")
        return request_route.fulfill(body=file.read_bytes(), content_type=kind)

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        )
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", route)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            for theme in ("light", "dark"):
                page.goto("https://optimization.test/#effectiveness", wait_until="networkidle")
                page.evaluate(
                    "value => localStorage.setItem('invoice-console-theme', value)", theme
                )
                page.reload(wait_until="networkidle")
                expect(page.locator(".evidence-layers article")).to_have_count(6)
                expect(
                    page.get_by_role("heading", name="Verified Helpful · 独立正确改善")
                ).to_be_visible()
                expect(page.locator(".evidence-layers")).to_contain_text("未单独证实")
                expect(page.locator(".evidence-layers")).to_contain_text("同图知识重叠")
                for width in (390, 1440):
                    page.set_viewport_size({"width": width, "height": 1000})
                    assert not page.evaluate(
                        "document.documentElement.scrollWidth > innerWidth + 1"
                    )
                page.screenshot(path=str(OUTPUT / f"evidence-{theme}.png"), full_page=True)
            assert not writes
            checks.append("six evidence levels, overlap remains diagnostic, both themes and widths")

            panel = page.get_by_role("region", name="离线知识对照")
            field_picker = panel.get_by_role("combobox")
            zero = dict(scored_fields=0, helpful_fields=0, harmful_fields=0, new_wrong_auto_fields=0)
            helped = dict(zero, scored_fields=1, helpful_fields=1)
            legacy = dict(contract_version="knowledge-abc-v1", evidence_class="local_export_diagnostic",
                          reference_authority_verified=False, business_acceptance_passed=False,
                          cases=[dict(source_inventory=[], comparison_blockers=[], field_reasons={},
                                      independence="unseen_template_declared", supplier_overlap_declared=False)],
                          diagnostic_pairs=dict(A_to_B=helped, B_to_C=zero))
            def select_report(data):
                panel.locator("input[type=file]").set_input_files(dict(name="summary.json", mimeType="application/json", buffer=json.dumps(data).encode()))
            select_report(legacy)
            expect(panel.get_by_role("table")).to_contain_text("未报告")
            paths = field_picker.locator("option").evaluate_all("nodes => nodes.map(n => n.value).filter(Boolean)")
            isolated = {pair: {p: zero for p in paths} for pair in ("A_to_B", "B_to_C")}
            isolated["A_to_B"]["batch_code"] = helped
            select_report(dict(legacy, declared_isolated_fields=isolated))
            field_picker.select_option("batch_code")
            expect(panel.get_by_role("row").nth(1).locator("td")).to_have_text(["1", "1", "0", "0", "0"])
            expect(panel.get_by_role("row").nth(2).locator("td")).to_have_text(["0", "—", "—", "—", "1"])
            select_report({})
            expect(panel.get_by_role("alert")).to_be_visible()
            expect(panel.get_by_role("table")).to_have_count(0)
            assert not writes
            checks.append("offline ABC file: legacy, field-specific coverage, unscored pair and invalid replacement")

            page.goto(
                "https://optimization.test/#semantics?mode=expert&publicationId=pub-fixture",
                wait_until="networkidle",
            )
            expect(page.get_by_role("heading", name="本次发布摘要")).to_be_visible()
            expect(page.locator(".publication-summary")).to_contain_text("field_only")
            expect(page.locator(".publication-summary")).to_contain_text("不代表已经发布")
            comparison = page.get_by_role("table", name="当前与目标版本对照")
            expect(comparison).to_contain_text("本次不启用")
            expect(comparison).not_to_contain_text("old-fixture")
            state["publication_override"] = {
                "status": "rolled_back", "release_scope": "paired",
                "stages": {"case_prepare": {"index_version": "candidate-cases"}},
                "overview": {"runtime_available": True, "released_binding": {"index_version": "previous-cases"}},
            }
            page.reload(wait_until="networkidle")
            case_row = comparison.get_by_role("row", name="案例索引 previous-cases candidate-cases")
            expect(case_row).to_be_visible()
            retry_switch = page.get_by_role("button", name="重新执行受控切换")
            retry_switch.click()
            page.get_by_role("dialog").get_by_role("button", name="取消").click()
            state["publication_override"]["overview"]["runtime_available"] = False
            page.reload(wait_until="networkidle")
            expect(retry_switch).to_be_disabled()
            del state["publication_override"]
            assert not writes
            checks.append(
                "publication summary is read-only and does not claim accuracy or activation"
            )

            page.goto("https://optimization.test/#admissions?mode=expert", wait_until="networkidle")
            expect(page.locator(".admission-group")).to_have_count(2)
            assert page.locator(".record-selector input:checked").count() == 0
            page.get_by_role("button", name="选择本组", exact=True).first.click()
            expect(page.get_by_role("button", name="批量批准", exact=True)).to_be_enabled()
            page.get_by_role("button", name="批量批准", exact=True).click()
            dialog = page.get_by_role("dialog")
            expect(dialog).to_contain_text("同一原因将应用到 2 条记录")
            dialog.get_by_role("button", name="取消", exact=True).click()
            assert not writes
            page.get_by_role("button", name="批量批准", exact=True).click()
            page.get_by_role("dialog").get_by_role("textbox").fill("synthetic reviewed reason")
            page.get_by_role("button", name="提交治理决定", exact=True).click()
            expect(page.get_by_text("已保存 1 条治理决定；失败 1 条", exact=False)).to_be_visible()
            assert len(writes) == 1
            assert [item["expected_revision"] for item in writes[0]["body"]["items"]] == [2, 2]
            expect(page.locator(".record-selector input:checked")).to_have_count(1)
            checks.append(
                "explicit group selection, cancel has zero writes, revision pinned partial batch"
            )

            state["failure"] = True
            page.get_by_role("button", name="批量批准", exact=True).click()
            page.get_by_role("dialog").get_by_role("textbox").fill("synthetic reviewed retry")
            page.get_by_role("button", name="提交治理决定", exact=True).click()
            expect(
                page.get_by_role("button", name="读取待确认记录状态", exact=True)
            ).to_be_visible()
            assert len(writes) == 2
            page.get_by_role("button", name="读取待确认记录状态", exact=True).click()
            expect(page.get_by_text("未变化项仍禁止重发", exact=False)).to_be_visible()
            assert len(writes) == 2
            page.reload(wait_until="networkidle")
            expect(
                page.get_by_role("button", name="读取待确认记录状态", exact=True)
            ).to_be_visible()
            assert len(writes) == 2
            state["read_revision"] = 3
            page.get_by_role("button", name="读取待确认记录状态", exact=True).click()
            expect(
                page.get_by_role("button", name="读取待确认记录状态", exact=True)
            ).to_be_visible()
            page.get_by_role("button", name="已核对当前状态，解除该项保护", exact=True).click()
            expect(page.get_by_role("button", name="读取待确认记录状态", exact=True)).to_have_count(
                0
            )
            assert len(writes) == 2
            checks.append(
                "503 outcome unknown blocks duplicate; unchanged read stays unknown; "
                "refresh retains pending; changed read needs explicit acknowledgement; no write"
            )

            page.goto(
                "https://optimization.test/#extraction?mode=expert&runId=run-fixture",
                wait_until="networkidle",
            )
            page.get_by_role("button", name="领取审核任务", exact=True).click()
            record = page.locator(".run-record")
            before = len(writes)
            record.locator("summary").click()
            expect(record).to_contain_text("最近完成节点：校验字段")
            expect(record).to_contain_text("已收到字段汇总复核接口响应")
            expect(record).to_contain_text("未读到已保存的模型事件")
            state["deny_model_events"] = True
            record.get_by_role("button", name="刷新记录").click()
            expect(record).to_contain_text("当前账号无权读取")
            expect(record).to_contain_text("校验字段")
            record.locator("summary").click()
            state["deny_model_events"] = False
            assert len(writes) == before
            checks.append("run progress uses GET only; missing events and denied reads remain distinct")
            expect(page.get_by_role("button", name="提交审核", exact=True)).to_be_enabled()
            current_row = page.locator(".review-item").filter(
                has=page.locator('[aria-label="invoice_number辅助识取差异"]'),
            )
            expect(current_row.locator(".full-value")).to_have_text("INV-000001")
            expect(current_row.get_by_role("note")).to_contain_text("INV-000002")
            count_before = len(writes)
            page.locator(".review-empty-group summary").click()
            checkbox = page.locator(".review-empty-group input[type=checkbox]")
            expect(checkbox).not_to_be_checked()
            checkbox.check()
            page.get_by_role("button", name="将选中项填入空值确认草稿", exact=True).click()
            assert len(writes) == count_before
            page.set_viewport_size({"width": 390, "height": 1000})
            switch = page.get_by_role("group", name="工作台阅读视图")
            switch.get_by_role("button", name="原件", exact=True).click()
            expect(page.locator("#invoice-original")).to_be_visible()
            switch.get_by_role("button", name="待审字段", exact=True).click()
            expect(page.locator(".review-zone")).to_be_visible()
            check_field_draft(current_row, crop=True)
            unboxed = page.locator('article.review-item:has(#review-field-po_number-action)')
            unboxed.focus()
            expect(unboxed.get_by_text('未记录该字段的候选值', exact=False)).to_be_visible()
            expect(unboxed.locator('.field-crop')).to_have_count(0)
            expect(unboxed.get_by_text('暂无可核对的原件局部', exact=False)).to_be_visible()
            checks.append('single review: narrow field crop, candidate draft, long identifier, keyboard undo and missing box; no write')
            assert len(writes) == count_before
            checks.append(
                "empty values explicitly selected into drafts only; "
                "narrow panel switch retains review"
            )
            current_row.locator("select").first.select_option("confirm_correct")
            state["review_failure"] = True
            page.get_by_role("button", name="提交审核", exact=True).click()
            confirm = page.get_by_role("dialog", name="确认提交审核")
            expect(confirm.get_by_role("button", name="确认提交", exact=True)).to_be_enabled()
            assert len(writes) == count_before
            confirm.get_by_role("button", name="确认提交", exact=True).click()
            try:
                expect(confirm).not_to_be_visible()
            except AssertionError:
                (OUTPUT / "review-failure.json").write_text(json.dumps({
                    "write_paths": [item["path"] for item in writes], "errors": errors,
                    "feedback": page.locator(".review-submit-feedback").all_text_contents(),
                    "alerts": page.get_by_role("alert").all_text_contents(),
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                raise
            expect(
                page.get_by_role("button", name="查询原任务审核结果", exact=True)
            ).to_be_visible()
            assert len(writes) == count_before + 1
            page.reload(wait_until="networkidle")
            expect(
                page.get_by_role("button", name="查询原任务审核结果", exact=True)
            ).to_be_visible()
            expect(page.get_by_role("button", name="提交审核", exact=True)).to_be_disabled()
            page.get_by_role("button", name="查询原任务审核结果", exact=True).click()
            expect(
                page.get_by_role("button", name="已核对当前审核状态，解除保护", exact=True)
            ).to_have_count(0)
            assert len(writes) == count_before + 1
            review.update(revision=4, status="pending_review", can_resume=False)
            page.get_by_role("button", name="查询原任务审核结果", exact=True).click()
            page.get_by_role("button", name="已核对当前审核状态，解除保护", exact=True).click()
            expect(page.get_by_role("button", name="领取审核任务", exact=True)).to_be_enabled()
            assert len(writes) == count_before + 1
            checks.append(
                "review disconnect and refresh retain protection; unchanged cannot retry; "
                "later snapshot needs acknowledgement"
            )
            state["review_commit"] = True
            page.get_by_role("button", name="领取审核任务", exact=True).click()
            for select in page.locator(".review-item select[data-review-control]").all():
                select.select_option("confirm_correct")
            page.get_by_role("button", name="提交审核", exact=True).click()
            confirm = page.get_by_role("dialog", name="确认提交审核")
            confirm.get_by_role("button", name="确认提交", exact=True).click()
            expect(confirm).not_to_be_visible()
            page.reload(wait_until="networkidle")
            page.get_by_role("button", name="查询原任务审核结果", exact=True).click()
            page.get_by_role("button", name="已核对当前审核状态，解除保护", exact=True).click()
            assert state["review_facts"] == 1
            assert len(writes) == count_before + 3
            checks.append(
                "committed response lost: refresh only reads; "
                "current completion not claimed as own receipt; one fact"
            )
            before = len(writes)
            # 已完成结果使用独立页签，不让上一任务的未提交草稿触发离开保护。
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_viewport_size({"width": 390, "height": 1000})
            page.goto(
                "https://optimization.test/#extraction?mode=expert&runId=run-completed",
                wait_until="networkidle",
            )
            page.locator(".all-fields-overview summary").click()
            row = page.locator(".invoice-field").filter(
                has=page.locator('[aria-label="invoice_number辅助识取差异"]'),
            )
            expect(row.locator(".invoice-value")).to_have_text("INV-000001")
            expect(row.get_by_role("note")).to_contain_text("INV-000002")
            page.get_by_role("button", name="查看全部字段", exact=True).click()
            dialog = page.get_by_role("dialog", name="当前运行字段总览")
            dialog_row = dialog.locator(".run-fields-row").filter(
                has=page.locator('[aria-label="invoice_number辅助识取差异"]'),
            )
            expect(dialog_row.locator(":scope > strong")).to_have_text("INV-000001")
            expect(dialog_row.get_by_role("note")).to_contain_text("INV-000002")
            assert len(writes) == before
            for width in (390, 1440):
                page.set_viewport_size({"width": width, "height": 1000})
                assert not page.evaluate("document.documentElement.scrollWidth > innerWidth + 1")
            page.screenshot(path=str(OUTPUT / "ocr-visual-priority.png"), full_page=True)
            checks.append(
                "visual primary retained; OCR mismatch next to review, result and overview fields; "
                "no write"
            )
            state.update(run_status="pending_review", review_commit=False, submit_conflict=True)
            review.update(status="pending_review", revision=7)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(
                "https://optimization.test/#extraction?mode=expert&batchId=batch-fixture",
                wait_until="networkidle",
            )
            batch = page.get_by_role("region", name="发票人工审核", exact=True)
            batch.get_by_role("button", name="领取审核", exact=True).click()
            check_field_draft(batch.get_by_role("row").filter(has=page.locator('[aria-label="invoice_number辅助识取差异"]')), crop=True)
            checks.append('batch review: child page crop, candidate draft and keyboard undo; no write')
            for select in batch.locator('select[aria-label$="审核决定"]').all():
                select.select_option("confirm_correct")
            page.get_by_role("button", name="提交该票审核", exact=True).click()
            confirm = page.get_by_role("dialog", name="确认提交审核")
            confirm.get_by_role("button", name="确认提交", exact=True).click()
            expect(confirm).not_to_be_visible()
            expect(batch.get_by_role("button", name="领取审核", exact=True)).to_be_enabled()
            expect(batch.get_by_role("button", name="提交该票审核", exact=True)).to_be_disabled()
            batch.get_by_role("button", name="清除过期草稿", exact=True).click()
            batch.get_by_role("button", name="领取审核", exact=True).click()
            for select in batch.locator('select[aria-label$="审核决定"]').all():
                select.select_option("confirm_correct")
            batch.get_by_role("button", name="提交该票审核", exact=True).click()
            confirm.get_by_role("button", name="确认提交", exact=True).click()
            expect(confirm).not_to_be_visible()
            before = len(writes)
            page.reload(wait_until="networkidle")
            batch = page.get_by_role("region", name="发票人工审核", exact=True)
            expect(batch.get_by_role("button", name="提交该票审核", exact=True)).to_be_disabled()
            batch.get_by_role("button", name="读取待确认审核状态", exact=True).click()
            expect(batch.get_by_role("button", name="提交该票审核", exact=True)).to_be_disabled()
            assert len(writes) == before
            checks.append(
                "batch review 409 invalidates lease and draft; "
                "disconnect survives refresh; no repeat write"
            )
            assert not errors, errors
        finally:
            browser.close()
    report = {
        "checks": checks,
        "page_errors": errors,
        "isolated_write_count": len(writes),
        "real_business_writes": 0,
        "external_provider_calls": 0,
    }
    (OUTPUT / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
