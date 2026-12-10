"""故障验证只操作批次命名的隔离容器，原项目绝不进入控制函数。"""

import time
from uuid import uuid4

from .controller import compose
from .environment import validate_project


def worker_restart(s):
    validate_project(s.manifest["project"])
    before = (
        s.call("GET", "/api/v1/runs")["items"]
        if isinstance(s.call("GET", "/api/v1/runs"), dict)
        else s.call("GET", "/api/v1/runs")
    )
    compose(s.folder, "restart", "extraction-worker", "invoice-segmentation-worker")
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        overview = s.call("GET", "/api/v1/field-semantics/catalog-publications/overview")
        if overview["release_status"] == "consistent":
            break
        time.sleep(0.5)
    assert overview["release_status"] == "consistent"
    for item in before:
        saved = s.call("GET", "/api/v1/runs/" + item["run_id"])
        assert saved["status"] == item["status"]


def provider_failure(s):
    before = s.http.get(s.stub + "/__stats").json()["counts"]
    s.http.post(s.stub + "/__control", json={"fault": "500", "remaining": 1})
    # 替身真实协议请求，验证故障安排不依赖外网。
    failed = s.http.post(s.stub + "/v1/responses", json={})
    assert failed.status_code == 500
    after = s.http.get(s.stub + "/__stats").json()["counts"]
    assert after.get("/v1/responses", 0) == before.get("/v1/responses", 0) + 1


def provider_pipeline_faults(s):
    target = "/v1/chat/completions"
    # 续跑必须创建新的提取Run；固定键会幂等返回旧Run而不发送新的Provider请求。
    attempt = uuid4().hex[:12]
    for fault, case in (("500", 8), ("429", 9), ("timeout", 10), ("disconnect", 11)):
        s.http.post(
            s.stub + "/__control", json={"fault": fault, "remaining": 1, "target": target}
        ).raise_for_status()
        before = s.http.get(s.stub + "/__stats").json()["counts"].get(target, 0)
        s.extract(s.upload(case), "provider-" + fault + "-" + attempt)
        sent = s.http.get(s.stub + "/__stats").json()["counts"].get(target, 0) - before
        assert 2 <= sent <= 6, (fault, sent)
    s.http.post(
        s.stub + "/__control", json={"fault": "malformed", "remaining": 99, "target": target}
    ).raise_for_status()
    try:
        doc = s.upload(13)
        started = s.call(
            "POST",
            "/api/v1/documents/" + doc["document_id"] + "/extract",
            expected=(202,),
            key="provider-malformed-" + attempt,
        )
        final = s.wait_run(started["run_id"])
        assert final["status"] == "failed"
        before = s.http.get(s.stub + "/__stats").json()["counts"]
        for _ in range(3):
            s.call("GET", "/api/v1/runs/" + started["run_id"])
        assert before == s.http.get(s.stub + "/__stats").json()["counts"]
    finally:
        s.http.post(
            s.stub + "/__control", json={"fault": None, "remaining": 0, "target": target}
        ).raise_for_status()


def committed_response_lost(s):
    import httpx
    from sqlalchemy import func, select

    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import DocumentRow

    from .controlplane_cases import engine_for

    engine = engine_for(s)
    try:

        def count():
            with engine.connect() as connection:
                return connection.scalar(
                    select(func.count())
                    .select_from(DocumentRow)
                    .where(DocumentRow.tenant_id == "synthetic-a")
                )

        before = count()
        s.http.post(
            s.base + "/__gateway/control", json={"target": "/api/v1/documents", "remaining": 1}
        ).raise_for_status()
        try:
            s.upload(12)
        except httpx.HTTPError:
            pass
        else:
            raise AssertionError("Committed response should be unavailable")
        assert count() == before + 1
        # 先以隔离DB事实确认提交，再用同一幂等身份回读响应，不更换键重写。
        recovered = s.upload(12)
        assert recovered["document_id"] and count() == before + 1
    finally:
        engine.dispose()


def middleware(s):
    validate_project(s.manifest["project"])
    shared = s.manifest.get("shared_database")
    if shared:
        s.http.post(s.base + "/__gateway/storage", json={"unavailable": True}).raise_for_status()
    else:
        compose(s.folder, "stop", "object-storage")
    try:
        s.call(
            "GET",
            "/api/v1/documents/" + s.refs["baseline"]["document_id"] + "/preview",
            expected=(503, 500),
        )
    finally:
        if shared:
            s.http.post(
                s.base + "/__gateway/storage", json={"unavailable": False}
            ).raise_for_status()
        else:
            compose(s.folder, "start", "object-storage")
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            s.call("GET", "/api/v1/documents/" + s.refs["baseline"]["document_id"] + "/preview")
            return
        except AssertionError:
            time.sleep(1)
    raise AssertionError("ObjectStorageRecoveryTimeout")


def run_faults(s):
    s.case("WRK-01", "worker-recovery", lambda: worker_restart(s), ("baseline",))
    s.case("PRV-01", "provider-fault-control", lambda: provider_failure(s), ("auth",))
    s.case(
        "PRV-02",
        "provider-pipeline-failures",
        lambda: provider_pipeline_faults(s),
        ("paired_release",),
    )
    s.case("NET-01", "commit-response-lost", lambda: committed_response_lost(s), ("auth",))
    s.case("OBJ-01", "object-storage-recovery", lambda: middleware(s), ("baseline",))
