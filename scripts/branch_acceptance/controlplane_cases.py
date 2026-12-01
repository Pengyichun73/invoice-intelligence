"""控制面前置夹具仅在独立PostgreSQL建立；不把合成指标当业务效果。"""

import importlib.util
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session as DatabaseSession

from .controller import compose


def engine_for(s):
    config = json.loads((s.folder / "compose.json").read_text(encoding="utf-8"))
    shared = s.manifest.get("shared_database")
    if shared:
        from .shared_controller import validate_database

        validate_database(shared["database"])
        username, database, secret = shared["user"], shared["database"], shared["password"]
    else:
        secret = config["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"]
        username, database = "branch", "branch_acceptance"
    engine = create_engine(
        URL.create(
            "postgresql+psycopg",
            username=username,
            password=secret,
            host="127.0.0.1",
            port=s.manifest["ports"]["db"],
            database=database,
        ),
        pool_pre_ping=True,
    )
    with engine.connect() as connection:
        assert connection.exec_driver_sql("select current_database()").scalar_one() == database
    return engine


def seed_training_dataset(s):
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        TrainingDatasetRecordRow,
        TrainingDatasetVersionRow,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_training_registry import (
        _dataset_key,
    )

    engine = engine_for(s)
    key = _dataset_key("synthetic-a", "branch-dataset", "v1")
    now = datetime.now(UTC)
    try:
        with DatabaseSession(engine) as session:
            if session.get(TrainingDatasetVersionRow, key) is not None:
                return
            session.add(
                TrainingDatasetVersionRow(
                    dataset_key=key,
                    tenant_scope="synthetic-a",
                    dataset_id="branch-dataset",
                    dataset_version="v1",
                    source_tenant_ids_json=["synthetic-a"],
                    schema_version="5.0.0",
                    generation_rule_version="synthetic-controlplane-v1",
                    redaction_policy_version="synthetic-v1",
                    split_rule_version="synthetic-v1",
                    split_salt_version="synthetic-v1",
                    created_by="branch-fixture",
                    cross_tenant=False,
                    authorization_id=None,
                    status="exported",
                    record_count=1,
                    fingerprint="c" * 64,
                    dataset_json={"fixture_kind": "controlplane_only"},
                    created_at=now,
                    completed_at=now,
                )
            )
            session.flush()
            session.add(
                TrainingDatasetRecordRow(
                    record_id="branch-record",
                    dataset_key=key,
                    source_tenant_id="synthetic-a",
                    split="train",
                    source_document_ids_json=[s.refs["reviewed"]["document_id"]],
                    candidate_ids_json=[],
                    group_fingerprint="g" * 64,
                    fingerprint="r" * 64,
                    record_json={
                        "record": {
                            "query": "synthetic field label",
                            "positive": "synthetic field pattern",
                            "hard_negatives": [],
                        }
                    },
                    created_at=now,
                )
            )
            session.commit()
    finally:
        engine.dispose()


def training(s):
    seed_training_dataset(s)
    body = {
        "dataset_export_id": "branch-export-success",
        "tenant_scope": "synthetic-a",
        "dataset_id": "branch-dataset",
        "dataset_version": "v1",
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
    main = s.call("POST", "/api/v1/training/jobs", json=body, key="training-success")
    assert (
        s.call("POST", "/api/v1/training/jobs", json=body, key="training-success")["job_id"]
        == main["job_id"]
    )
    s.call("GET", "/api/v1/training/jobs/" + main["job_id"], actor="b-admin", expected=(404,))
    cancelled = s.call(
        "POST",
        "/api/v1/training/jobs",
        json={**body, "model_version": "synthetic-candidate-cancel"},
        key="training-cancel",
    )
    s.call(
        "POST",
        "/api/v1/training/jobs/" + cancelled["job_id"] + "/cancel",
        json={"reason": "synthetic explicit cancellation"},
    )
    compose(s.folder, "up", "-d", "--no-deps", "training-worker")
    try:
        for job, expected in ((main, "succeeded"), (cancelled, "cancelled")):
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                saved = s.call("GET", "/api/v1/training/jobs/" + job["job_id"])
                if saved["status"] in {"succeeded", "failed", "cancelled", "quarantined"}:
                    break
                time.sleep(0.5)
            assert saved["status"] == expected, saved.get("failure_code")
    finally:
        compose(s.folder, "stop", "training-worker")
    browser = s.call(
        "POST",
        "/api/v1/training/jobs",
        json={**body, "model_version": "synthetic-candidate-browser"},
        key="training-browser",
    )
    s.refs["browser_training_job"] = browser["job_id"]
    s.refs["training"] = main["job_id"]


def evaluation(s):
    snapshot = s.call(
        "POST",
        "/api/v1/evaluations/snapshots",
        json={
            "dataset_version": "branch-diagnostic-v1",
            "schema_version": "5.0.0",
            "cases": [
                {
                    "case_id": "synthetic-case",
                    "field_path": "invoice_number",
                    "expected_present": True,
                    "predicted_present": True,
                    "field_correct": True,
                    "evidence_covered": True,
                    "review_required": False,
                    "negative_false_recall": False,
                    "ocr_vision_consistent": True,
                }
            ],
        },
    )
    overview = s.call("GET", "/api/v1/field-semantics/catalog-publications/overview")
    job = s.call(
        "POST",
        "/api/v1/evaluations/jobs",
        json={
            "snapshot_id": snapshot["snapshot_id"],
            "dataset_version": snapshot["dataset_version"],
            "schema_version": "5.0.0",
            "index_version": overview["released_binding"]["index_version"],
            "model_version": "synthetic-vision",
            "prompt_version": "invoice-example-retrieval-v1",
            "threshold_version": "hybrid-thresholds-v1",
        },
    )
    s.call("GET", "/api/v1/evaluations/jobs/" + job["job_id"], actor="b-admin", expected=(404,))
    compose(s.folder, "up", "-d", "--no-deps", "evaluation-worker")
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            saved = s.call("GET", "/api/v1/evaluations/jobs/" + job["job_id"])
            if saved["status"] in {"completed", "failed", "quarantined"}:
                break
            time.sleep(0.5)
        assert saved["status"] == "completed", saved.get("failure_code")
        assert saved["evidence_class"] == "diagnostic_only"
        assert saved["report"]
        s.refs["evaluation"] = job["job_id"]
    finally:
        compose(s.folder, "stop", "evaluation-worker")


def promotion_legacy_fixture(s):
    # 复用可信证据夹具的生成器，当前版本和旧版分别生成，不声称实际模型准确性。
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "promotion_fixture", root / "tests/test_promotion_trusted_evidence.py"
    )
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    fixture.NOW = datetime.now(UTC)
    engine = engine_for(s)
    try:
        with DatabaseSession(engine) as session:

            class Collector:
                def __init__(self):
                    self.rows = []

                def add_all(self, rows):
                    self.rows.extend(rows)

                def add(self, row):
                    self.rows.append(row)

            collected = Collector()
            for number in (11, 12, 13, 14):
                fixture._seed_bundle(
                    collected,
                    number,
                    hard_failure=number == 13,
                    schema_version="3.0.0" if number == 14 else "5.0.0",
                )
            from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
                Base,
                IndexVersionRow,
                PromptVersionRow,
            )

            collected.add(
                PromptVersionRow(
                    prompt_version_id="branch-prompt-id",
                    tenant_id="tenant-a",
                    version=fixture.PROMPT,
                    created_at=fixture.NOW,
                )
            )
            collected.add(
                IndexVersionRow(
                    index_version_id="branch-index-id",
                    tenant_id="tenant-a",
                    version="index-v1",
                    schema_version="5.0.0",
                    dense_model_version_id="model-id-11",
                    prompt_version_id="branch-prompt-id",
                    is_active=True,
                    is_valid=True,
                    created_at=fixture.NOW,
                    activated_at=fixture.NOW,
                )
            )
            for table in Base.metadata.sorted_tables:
                rows = [row for row in collected.rows if row.__table__.name == table.name]
                if rows:
                    session.add_all(rows)
                    session.flush()
            session.commit()
    finally:
        engine.dispose()

    def create(number):
        return s.call(
            "POST",
            "/api/v1/model-promotion",
            actor="legacy-operator",
            expected=(201,),
            json={
                "candidate_id": f"promotion-{number}",
                "evaluation_run_id": f"evaluation-{number}",
                "artifact_id": f"artifact-{number}",
            },
        )

    first, second, bad = create(11), create(12), create(13)
    old = create(14)
    assert "SCHEMA_VERSION_MISMATCH" in old["compatibility_errors"]
    assert bad["hard_failure_code"]
    s.call(
        "POST",
        "/api/v1/model-promotion/promotion-13/approve",
        actor="legacy-operator",
        json={"expected_revision": bad["revision"], "target_status": "canary"},
        expected=(409,),
    )
    for item in (first, second):
        path = "/api/v1/model-promotion/" + item["candidate_id"]
        canary = s.call(
            "POST",
            path + "/approve",
            actor="legacy-operator",
            json={"expected_revision": item["revision"], "target_status": "canary"},
        )
        active = s.call(
            "POST",
            path + "/approve",
            actor="legacy-operator",
            json={"expected_revision": canary["revision"], "target_status": "active"},
        )
    rolled = s.call(
        "POST",
        "/api/v1/model-promotion/promotion-12/rollback",
        actor="legacy-operator",
        json={"expected_revision": active["revision"], "target_candidate_id": "promotion-11"},
    )
    assert rolled["status"] == "active" and rolled["candidate_id"] == "promotion-11"
    assert (
        s.call("GET", "/api/v1/model-promotion/promotion-12", actor="legacy-operator")["status"]
        == "rollback"
    )
    s.refs["promotion"] = "promotion-12"
