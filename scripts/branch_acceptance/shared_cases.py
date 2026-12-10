"""在独立测试库使用真实PG的并发、租约和补偿分支。"""

import asyncio
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select, update

from .controller import compose
from .controlplane_cases import engine_for
from .governance_cases import BASE, publication


def concurrency(s):
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_extraction_queue import (
        SQLAlchemyExtractionQueueRepository,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        ExtractionWorkItemRow,
        ReviewTaskRow,
    )

    engine = engine_for(s)
    try:
        # Run终态先于Worker完成ACK；等现有合成工作收尾再安排租约注入。
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with engine.connect() as connection:
                active = connection.scalar(
                    select(ExtractionWorkItemRow.task_id)
                    .where(ExtractionWorkItemRow.status.in_(["pending", "leased"]))
                    .limit(1)
                )
            if active is None:
                break
            time.sleep(0.2)
        compose(s.folder, "stop", "extraction-worker", timeout=90)
        with engine.connect() as connection:
            assert not connection.scalar(
                select(ExtractionWorkItemRow.task_id)
                .where(ExtractionWorkItemRow.status.in_(["pending", "leased"]))
                .limit(1)
            )
        before = s.http.get(s.stub + "/__stats").json()["counts"]
        document = s.upload(15)
        run = s.call(
            "POST",
            "/api/v1/documents/" + document["document_id"] + "/extract",
            expected=(202,),
            key="synthetic-lease-only",
        )
        queue = SQLAlchemyExtractionQueueRepository(engine)

        async def claims():
            return await asyncio.gather(
                queue.claim("synthetic-worker-a", 60), queue.claim("synthetic-worker-b", 60)
            )

        claimed = [lease for lease in asyncio.run(claims()) if lease is not None]
        assert len(claimed) == 1 and claimed[0].identity.run_id == run["run_id"]
        first = claimed[0]
        with engine.begin() as connection:
            connection.execute(
                update(ExtractionWorkItemRow)
                .where(
                    ExtractionWorkItemRow.task_id == first.task_id,
                    ExtractionWorkItemRow.claim_token == first.claim_token,
                )
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
            )
        second = asyncio.run(queue.claim("synthetic-worker-c", 60))
        assert second.task_id == first.task_id and second.claim_token != first.claim_token
        assert second.attempt_count == first.attempt_count + 1
        assert not asyncio.run(queue.finish(first))
        assert not asyncio.run(queue.renew(first, 60))
        assert not asyncio.run(
            queue.retry(first, error_code="synthetic_late", max_attempts=4, delay_seconds=0)
        )
        assert asyncio.run(
            queue.retry(
                second,
                error_code="synthetic_budget_exhausted",
                max_attempts=second.attempt_count,
                delay_seconds=0,
            )
        )
        assert not asyncio.run(queue.finish(second))
        assert s.call("GET", "/api/v1/runs/" + run["run_id"])["status"] == "failed"
        tasks = s.call("GET", "/api/v1/reviews")["items"]
        task = next(item for item in tasks if item["run_id"] == s.refs["missing"]["run_id"])
        path = "/api/v1/reviews/" + task["review_id"]
        first_review = s.call(
            "POST",
            path + "/claim",
            actor="a-reviewer",
            json={"expected_revision": task["revision"], "lease_seconds": 60},
        )
        second_body = {"expected_revision": first_review["task"]["revision"], "lease_seconds": 60}
        s.call(
            "POST",
            path + "/claim",
            actor="a-reviewer2",
            json=second_body,
            expected=(409,),
            key="review-contender",
        )
        with engine.begin() as connection:
            connection.execute(
                update(ReviewTaskRow)
                .where(ReviewTaskRow.review_id == task["review_id"])
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
            )
        second_review = s.call(
            "POST",
            path + "/claim",
            actor="a-reviewer2",
            json=second_body,
            key="review-after-expiry",
        )
        s.call(
            "POST",
            path + "/release",
            actor="a-reviewer",
            expected=(409,),
            json={
                "expected_revision": first_review["task"]["revision"],
                "lease_token": first_review["lease_token"],
            },
        )
        s.call(
            "POST",
            path + "/release",
            actor="a-reviewer2",
            json={
                "expected_revision": second_review["task"]["revision"],
                "lease_token": second_review["lease_token"],
            },
        )
        assert before == s.http.get(s.stub + "/__stats").json()["counts"]
        s.refs["real_concurrency"] = True
    finally:
        engine.dispose()
        compose(s.folder, "up", "-d", "--no-deps", "extraction-worker")


def compensation(s):
    if s.refs.get("compensation_target"):
        _confirm_compensation(s, "verify-compensation")
        return
    # 相同批准来源没有有效变化时必须409；先建立新的真实合成批准来源。
    candidate = None
    for case, actor in ((14, "a-reviewer"), (15, "a-reviewer2")):
        name = "compensation-alias-" + str(case)
        s.extract(s.upload(case, actor="a-reviewer"), name)
        item = s.call(
            "POST",
            "/api/v1/field-semantics/annotations/sources/" + s.refs[name]["run_id"] + "/labels",
            actor=actor,
            expected=(201,),
            json={
                "page_number": 1,
                "box": [50 / 1024, 400 / 1200, 230 / 1024, 428 / 1200],
                "observed_label": "供应商外码",
                "canonical_field_path": "attribute_1",
                "reason": "new independent synthetic visible synonym",
            },
        )
        candidate = item["candidate_id"]
    listing = s.call("GET", "/api/v1/field-semantics?alias_status=pending&limit=100")
    item = next(x for x in listing["alias_candidates"] if x["alias_id"] == candidate)
    s.call(
        "POST",
        "/api/v1/field-semantics/aliases/" + candidate + "/approve",
        actor="a-governor",
        json={"reason": "two independent synthetic sources", "expected_revision": item["revision"]},
    )
    catalogs = s.call("GET", "/api/v1/field-semantics/catalogs")
    s.refs["catalog_sources"] = [
        x["catalog_version"]
        for x in catalogs
        if x["is_valid"]
        and x["approved_alias_count"] > 0
        and x["catalog_version"].startswith("tenant-alias-")
    ]
    checked = publication(s, s.refs["catalog_sources"], "paired", activate=False)
    s.refs["compensation_target"] = checked["release_reference"]
    s.save()
    _confirm_compensation(s, "compensation")


def _confirm_compensation(s, action):
    raw = compose(
        s.folder,
        "exec",
        "-T",
        "api",
        "python",
        "/acceptance/shared_probe.py",
        action,
        timeout=3600,
    )
    result = json.loads(
        next(line for line in raw.splitlines() if line.startswith('{"compensation_passed"'))
    )
    assert result["compensation_passed"]
    assert result["restored_old_pair"] and result["explicit_retry_completed"]
    current = s.call("GET", BASE + "/" + s.refs["publication-paired"])
    assert current["status"] == "completed"
    assert current["release_reference"] == s.refs["compensation_target"]
    s.refs["paired_release"] = current["release_reference"]
    s.refs["real_compensation"] = True
    s.refs["compensation_recovered_from_saved_proof"] = result.get(
        "recovered_from_saved_proof", False
    )


def lifecycle(s):
    s.save()
    raw = compose(
        s.folder,
        "exec",
        "-T",
        "api",
        "python",
        "/acceptance/shared_probe.py",
        "lifecycle",
        timeout=120,
    )
    result = json.loads(
        next(line for line in raw.splitlines() if line.startswith('{"lifecycle_passed"'))
    )
    assert result["lifecycle_passed"]
    s.refs["real_lifecycle"] = True


def late_worker(s):
    attempt = uuid4().hex[:12]
    compose(s.folder, "stop", "extraction-worker", timeout=90)
    primary_error = None
    try:
        document = s.upload(0)
        run = s.call(
            "POST",
            "/api/v1/documents/" + document["document_id"] + "/extract",
            expected=(202,),
            key="synthetic-late-worker-" + document["document_id"] + "-" + attempt,
        )
        s.refs["late_worker_run"] = run["run_id"]
        s.save()
        raw = compose(
            s.folder,
            "exec",
            "-T",
            "api",
            "python",
            "/acceptance/shared_probe.py",
            "late-worker",
            timeout=900,
        )
        result = json.loads(
            next(line for line in raw.splitlines() if line.startswith('{"late_worker_passed"'))
        )
        assert result["late_worker_passed"]
        checkpoint_run = s.call(
            "POST",
            "/api/v1/documents/" + document["document_id"] + "/extract",
            expected=(202,),
            key="synthetic-checkpoint-takeover-" + document["document_id"] + "-" + attempt,
        )
        s.refs["checkpoint_worker_run"] = checkpoint_run["run_id"]
        s.save()
        raw = compose(
            s.folder,
            "exec",
            "-T",
            "api",
            "python",
            "/acceptance/shared_probe.py",
            "checkpoint-worker",
            timeout=90,
        )
        assert json.loads(
            next(
                line for line in raw.splitlines() if line.startswith('{"checkpoint_worker_passed"')
            )
        )["checkpoint_worker_passed"]
        s.refs["real_late_worker"] = True
    except Exception as error:
        primary_error = error
        raise
    finally:
        try:
            compose(s.folder, "up", "-d", "--no-deps", "extraction-worker")
        except Exception as recovery_error:
            if primary_error is None:
                raise
            print(
                "late_worker_recovery_failed:"
                + type(recovery_error).__name__,
                file=sys.stderr,
            )


def run_shared(s):
    s.case("CC-01", "postgres-lease-fencing", lambda: concurrency(s), ("paired_release",))
    s.case("CC-02", "late-worker-business-fencing", lambda: late_worker(s), ("real_concurrency",))
    s.case(
        "REL-02",
        "real-switch-compensation",
        lambda: compensation(s),
        ("paired_release", "real_concurrency", "real_late_worker"),
    )
    s.case("LIFE-01", "real-object-lifecycle", lambda: lifecycle(s), ("real_compensation",))
