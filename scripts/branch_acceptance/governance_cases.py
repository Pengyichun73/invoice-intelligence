"""治理检查和真实索引组合；仅调用独立环境既有接口。"""

import json
import time

from .controller import compose

BASE = "/api/v1/field-semantics/catalog-publications"


def publication(s, sources, scope, *, activate=True):
    body = {"source_versions": sources, "validation_mode": "governance", "release_scope": scope}
    preview = s.call("POST", BASE + "/preview", actor="a-governor", json=body)
    assert not preview["conflicts"], preview["conflicts"]
    created = s.call(
        "POST",
        BASE,
        actor="a-governor",
        json={
            **body,
            "expected_digest": preview["digest"],
            "reason": "isolated synthetic branch acceptance",
        },
    )
    identity = created["publication_id"]
    s.refs["publication-" + scope] = identity
    path = BASE + "/" + identity
    s.call("POST", path + "/prepare", actor="a-governor")
    for _ in range(16):
        status = s.call("POST", path + "/project", actor="a-governor")
        if status["status"] != "index_pending":
            break
    if scope == "paired":
        s.call("POST", path + "/prepare-cases", actor="a-governor")
        for _ in range(16):
            status = s.call("POST", path + "/project-cases", actor="a-governor")
            if status["status"] == "case_index_ready":
                break
    before = s.http.get(s.stub + "/__stats").json()["counts"]
    s.call(
        "POST",
        path + "/governance-check",
        actor="a-governor",
        expected=(409,),
        json={"expected_digest": "0" * 64},
    )
    checked = s.call(
        "POST",
        path + "/governance-check",
        actor="a-governor",
        json={"expected_digest": preview["digest"]},
        key="governance-check-" + identity,
        timeout=600,
    )
    replay = s.call(
        "POST",
        path + "/governance-check",
        actor="a-governor",
        json={"expected_digest": preview["digest"]},
        key="governance-check-" + identity,
        timeout=600,
    )
    assert replay["release_reference"] == checked["release_reference"]
    assert checked["accuracy_status"] == "not_run"
    assert s.http.get(s.stub + "/__stats").json()["counts"] == before
    assert checked["status"] == "waiting_switch"
    if not activate:
        return checked
    completed = s.call("POST", path + "/activate", actor="a-governor", timeout=600)
    for _ in range(30):
        if completed["status"] != "waiting_drain":
            break
        time.sleep(1)
        completed = s.call("POST", path + "/activate", actor="a-governor", timeout=600)
    assert completed["status"] == "completed", completed["status"]
    assert s.call("POST", path + "/activate", actor="a-governor", timeout=600)["status"] == "completed"
    assert s.call("GET", path, actor="b-admin", expected=(404,))
    return completed


def aliases_and_fields(s):
    candidate = None
    for name, actor in (("alias1", "a-reviewer"), ("alias2", "a-reviewer2")):
        created = s.call(
            "POST",
            "/api/v1/field-semantics/annotations/sources/" + s.refs[name]["run_id"] + "/labels",
            actor=actor,
            expected=(201,),
            json={
                "page_number": 1,
                "box": [50 / 1024, 400 / 1200, 230 / 1024, 428 / 1200],
                "observed_label": "供应商代号",
                "canonical_field_path": "attribute_1",
                "reason": "synthetic visible label mapping",
            },
        )
        candidate = created["candidate_id"]
    listing = s.call("GET", "/api/v1/field-semantics?alias_status=pending&limit=100")
    item = next(x for x in listing["alias_candidates"] if x["alias_id"] == candidate)
    s.call(
        "POST",
        "/api/v1/field-semantics/aliases/" + candidate + "/approve",
        actor="a-governor",
        json={
            "reason": "two independent synthetic reviewers",
            "expected_revision": item["revision"],
        },
    )
    catalogs = s.call("GET", "/api/v1/field-semantics/catalogs")
    sources = [
        c["catalog_version"] for c in catalogs if c["is_valid"] and c["approved_alias_count"] > 0
    ]
    assert sources
    completed = publication(s, sources, "field_only")
    s.refs["field_release"] = completed["release_reference"]
    s.refs["catalog_sources"] = sources
    raw = compose(s.folder, "exec", "-T", "api", "python", "/acceptance/probe.py", "binding")
    snapshot = json.loads(
        next(line for line in raw.splitlines() if line.startswith('{"memory_enabled"'))
    )
    assert snapshot == {"memory_enabled": False, "index_version": None}


def admissions_and_pair(s):
    # 错误视觉候选的人工更正不自动成为可用记忆；另对原本一致的字段执行独立确认。
    revision_path = "/api/v1/memory/review-revisions/" + s.refs["reviewed"]["run_id"]
    state = s.call("GET", revision_path)
    deadline = time.monotonic() + 30
    while not state["can_reopen"] and time.monotonic() < deadline:
        time.sleep(0.5)
        state = s.call("GET", revision_path)
    assert state["can_reopen"]
    preview = s.call("POST", revision_path + "/preview", json={"fields": ["voucher_number"]})
    task = s.call(
        "POST",
        revision_path,
        json={
            "fields": ["voucher_number"],
            "snapshot": preview["snapshot"],
            "reason": "independent confirmation of fixed synthetic voucher reference",
        },
    )
    options = []
    for link in state["baseline"].get("field_binding_evidence", []):
        if (link.get("binding_decision") or {}).get(
            "selected_canonical_field_path"
        ) != "voucher_number":
            continue
        boxes = [
            box
            for box in link.get("review_ocr_boxes", [])
            if box["text"] == "SYNTHETIC-VOUCHER_NUMBER"
        ]
        if len(boxes) == 1:
            options.append((link, boxes[0]))
    field = {"field_path": "voucher_number", "value": "SYNTHETIC-VOUCHER_NUMBER"}
    if options:
        field.update(
            evidence_id=options[0][0]["evidence_id"], ocr_reference=options[0][1]["reference_id"]
        )
    confirmed = s.call(
        "POST",
        revision_path + "/" + task["task_id"] + "/submit",
        json={"revision": task["revision"], "fields": [field]},
    )
    assert confirmed["status"] == "completed", confirmed["status"]
    compose(s.folder, "up", "-d", "--no-deps", "memory-admission")
    deadline = time.monotonic() + 60
    items = []
    while time.monotonic() < deadline:
        items = s.call("GET", "/api/v1/memory/admissions?limit=100")["items"]
        targets = [
            x
            for x in items
            if x.get("run_id") == s.refs["reviewed"]["run_id"]
            and x["field_path"] == "voucher_number"
        ]
        if targets and any(
            s.call("GET", "/api/v1/memory/admissions/" + x["admission_id"])["assessments"]
            for x in targets
        ):
            break
        time.sleep(1)
    approved = []
    for item in items:
        detail = s.call("GET", "/api/v1/memory/admissions/" + item["admission_id"])
        # 硬失败必须保留；只对当前测试产生且允许批准的对象执行真实测试决定。
        if detail.get("run_id") != s.refs["reviewed"]["run_id"]:
            continue
        if detail["field_path"] != "voucher_number":
            continue
        result = s.call(
            "POST",
            "/api/v1/memory/admissions/" + item["admission_id"] + "/approve",
            json={"reason": "synthetic fixed reference", "expected_revision": detail["revision"]},
            expected=(200, 409),
        )
        if (
            result.get("admission", {}).get("status") == "approved"
            or result.get("status") == "approved"
        ):
            approved.append(item["admission_id"])
            s.refs["approved_admission_id"] = item["admission_id"]
            s.refs["approved_example_id"] = item["example_id"]
            summary = s.call(
                "GET", "/api/v1/memory/examples/" + item["example_id"] + "/source-evidence"
            )
            if summary["status"] != "eligible":
                options = []
                for observation in summary["observations"]:
                    references = observation.get("revision_value_references", [])
                    values = [
                        box
                        for box in observation.get("review_ocr_boxes", [])
                        if box["reference_id"] in references
                        and box["text"] == "SYNTHETIC-VOUCHER_NUMBER"
                    ]
                    labels = [
                        box
                        for box in observation.get("review_ocr_boxes", [])
                        if box.get("bounding_box") == observation.get("bounding_box")
                    ]
                    if observation.get("revision_eligible") and len(values) == len(labels) == 1:
                        options.append((observation, values[0], labels[0]))
                assert options, "NoVerifiedSourceRevisionOption"
                observation, value, label = options[0]
                summary = s.call(
                    "POST",
                    "/api/v1/memory/examples/" + item["example_id"] + "/source-evidence-revisions",
                    json={
                        "expected_revision": result["admission"]["revision"],
                        "document_checksum": summary["document_checksum"],
                        "source_snapshot_checksum": summary["source_snapshot_checksum"],
                        "evidence_id": observation["evidence_id"],
                        "target_field_path": "voucher_number",
                        "ocr_reference": value["reference_id"],
                        "label_ocr_reference": label["reference_id"],
                        "reason": "synthetic fixed reference and saved current OCR box",
                    },
                )
                assert summary["status"] == "eligible", summary["reason_codes"]
    compose(s.folder, "stop", "memory-admission")
    assert approved, "NoEligibleSyntheticAdmission"
    completed = publication(s, s.refs["catalog_sources"], "paired")
    verify_paired_memory(s, completed)


def verify_paired_memory(s, completed):
    preview = s.call(
        "POST",
        BASE + "/preview",
        json={
            "source_versions": s.refs["catalog_sources"],
            "validation_mode": "governance",
            "release_scope": "field_only",
        },
    )
    assert "field_only_cannot_disable_active_case_memory" in preview["conflicts"]
    s.extract(s.upload(7), "memory-missing")
    tasks = s.call("GET", "/api/v1/reviews")["items"]
    task = next(item for item in tasks if item["run_id"] == s.refs["memory-missing"]["run_id"])
    detail = s.call("GET", "/api/v1/reviews/" + task["review_id"])
    assert detail["current_invoice"]["invoice_number"] is None
    raw = compose(s.folder, "exec", "-T", "api", "python", "/acceptance/probe.py", "binding")
    snapshot = json.loads(
        next(line for line in raw.splitlines() if line.startswith('{"memory_enabled"'))
    )
    assert snapshot["memory_enabled"] is True and snapshot["index_version"]
    s.refs["paired_release"] = completed["release_reference"]
