"""扩展控制面使用真实隔离API；缺少前置事实时验证拒绝，不能伪造成功。"""

import time


def harness(s):
    names = (
        "repository_version",
        "snapshot_version",
        "schema_version",
        "parser_version",
        "grammar_version",
        "redaction_version",
        "index_version",
        "model_version",
        "prompt_version",
        "patch_policy_version",
        "sandbox_policy_version",
        "watchdog_version",
    )
    body = {
        "repository_id": "synthetic_value",
        "request_fingerprint": "synthetic-fixed-task",
        "versions": {name: "synthetic-v1" for name in names},
        "budget": {"max_attempts": 3, "max_wall_time_seconds": 30},
    }
    created = s.call("POST", "/api/v1/code-harness/tasks", json=body, key="harness-register")
    replay = s.call("POST", "/api/v1/code-harness/tasks", json=body, key="harness-register")
    assert created["task_id"] == replay["task_id"]
    path = "/api/v1/code-harness/tasks/" + created["task_id"]
    s.call("GET", path, actor="b-admin", expected=(404,))
    s.call("GET", path, actor="a-reader", expected=(403,))
    s.call(
        "POST",
        path + "/resume",
        json={"expected_revision": created["revision"] + 10},
        expected=(409,),
    )
    s.refs["harness"] = created["task_id"]


def training_missing_export(s):
    body = {
        "dataset_export_id": "synthetic-unexported",
        "tenant_scope": "synthetic-a",
        "dataset_id": "synthetic",
        "dataset_version": "synthetic-v1",
        "schema_version": "5.0.0",
        "index_version": "synthetic-index",
        "model_version": "synthetic-candidate",
        "prompt_version": "synthetic-prompt",
        "target_type": "reranker",
        "base_model": "synthetic-base",
        "base_model_version": "synthetic-v1",
        "code_version": "synthetic",
        "manifest_uri": "s3://branch-gold/synthetic-training",
        "manifest_checksum_sha256": "a" * 64,
        "record_count": 1,
        "positive_count": 1,
        "hard_negative_count": 0,
    }
    s.call("POST", "/api/v1/training/jobs", json=body, expected=(409,))
    s.call("POST", "/api/v1/training/jobs", json=body, actor="a-reader", expected=(403,))
    s.refs["training_guard"] = True


def promotion_untrusted(s):
    body = {
        "candidate_id": "synthetic-promotion",
        "evaluation_run_id": "synthetic-missing",
        "artifact_id": "synthetic-missing-artifact",
    }
    s.call("POST", "/api/v1/model-promotion", json=body, expected=(404, 409))
    s.call("POST", "/api/v1/model-promotion", json=body, actor="a-reader", expected=(403,))
    s.call("GET", "/api/v1/model-promotion/synthetic-missing", expected=(404,))
    s.refs["promotion_guard"] = True


def batch(s):
    batch = s.call("POST", "/api/v1/invoice-batches", expected=(201,), key="synthetic-batch")
    path = "/api/v1/invoice-batches/" + batch["batch_id"]
    s.call("GET", path, actor="b-admin", expected=(404,))
    # 上传同一合成原件，批量端到端使用真实对象存储和队列。
    image = s.call("GET", "/api/v1/documents/" + s.refs["baseline"]["document_id"] + "/preview")
    uploaded = s.call(
        "POST",
        path + "/files",
        expected=(201,),
        files={"file": ("SYNTHETIC-batch.png", image, "image/png")},
        key="batch-file",
    )
    other = s.upload(14)
    image = s.call("GET", "/api/v1/documents/" + other["document_id"] + "/preview")
    uploaded = s.call(
        "POST",
        path + "/files",
        expected=(201,),
        files={"file": ("SYNTHETIC-batch-2.png", image, "image/png")},
        key="batch-file-2",
    )
    s.call(
        "POST", path + "/submit", json={"expected_revision": uploaded["revision"]}, expected=(202,)
    )
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        saved = s.call("GET", path)
        if all(item["status"] not in {"queued", "processing"} for item in saved["files"]):
            break
        time.sleep(0.5)
    s.refs["batch"] = batch["batch_id"]
    for item in saved["files"]:
        assert item["status"] in {"needs_review", "proposed"}, item["status"]
        if item["status"] != "needs_review":
            continue
        saved = s.call(
            "POST",
            path + "/files/" + item["file_id"] + "/confirm",
            json={
                "expected_revision": item["revision"],
                "groups": [
                    {"regions": [{"page_number": 1, "left": 0, "top": 0, "right": 1, "bottom": 1}]}
                ],
            },
        )
    assert saved["status"] == "awaiting_submission", saved["status"]
    s.call(
        "POST",
        path + "/start-extraction",
        expected=(202,),
        json={"expected_revision": saved["revision"]},
    )
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        final = s.call("GET", path)
        if final["status"] in {"completed", "pending_review", "failed"}:
            break
        time.sleep(0.5)
    assert final["status"] in {"completed", "pending_review"}
    assert len(final["items"]) == 2 and len({item["run_id"] for item in final["items"]}) == 2


def run_extended(s):
    s.case("BAT-01", "batch", lambda: batch(s), ("baseline",))
    s.case("HAR-01", "harness-control", lambda: harness(s), ("auth",))
    from .harness_cases import harness_execution

    s.case("HAR-02", "harness-execution", lambda: harness_execution(s), ("harness",))
    s.case("TRN-01", "training-missing-export", lambda: training_missing_export(s), ("auth",))
    s.case("PRO-01", "promotion-untrusted-evidence", lambda: promotion_untrusted(s), ("auth",))
    from .controlplane_cases import evaluation, promotion_legacy_fixture, training

    s.case("TRN-02", "training-controlplane", lambda: training(s), ("reviewed",))
    s.case(
        "PRO-02", "legacy-promotion-controlplane", lambda: promotion_legacy_fixture(s), ("auth",)
    )
    s.case("EVA-01", "diagnostic-evaluation", lambda: evaluation(s), ("paired_release",))
