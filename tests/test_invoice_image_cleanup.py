"""镜像清理只对明确历史仓库生效；运行及停止容器、回退和离线依赖均受保护。"""

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "invoice_cleanup", Path(__file__).resolve().parents[1] / "scripts/cleanup-invoice-images.py"
)
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)


def image(identity, *tags, digests=()):
    return {"Id": identity, "RepoTags": list(tags), "RepoDigests": list(digests), "Size": 100}


def test_exact_project_scope_keeps_current_base_rollback_and_other_projects():
    rows = [
        image("api", cleanup.API, cleanup.ROLLBACK),
        image("base", cleanup.BASE),
        image("frontend", "invoice-intelligence-frontend:local"),
        image("old", "invoice-recovery-api-base:20261014"),
        image("foreign", "other-project:latest"),
        image("unknown", "invoice-intelligence-not-a-known-version:latest"),
        image("dangling"),
    ]
    assert [row["Id"] for row in cleanup.candidates(rows, [])] == ["old"]


def test_any_container_reference_other_tag_or_registry_digest_blocks_image_deletion():
    repo = "invoice-intelligence-extraction-worker:latest"
    rows = [
        image("running", repo), image("stopped", repo),
        image("shared", repo, "other-project:latest"),
        image("digest", repo, digests=("registry/protected@sha256:abc",)),
        image("legacy", repo, "invoice-intelligence-memory-admission:latest"),
        image("local-digest", repo, digests=("invoice-intelligence-extraction-worker@sha256:abc",)),
    ]
    containers = [{"image": "running"}, {"image": "stopped"}]
    assert [row["Id"] for row in cleanup.candidates(rows, containers)] == ["legacy", "local-digest"]


def test_local_models_are_explicit_and_never_override_container_references():
    rows = [image("model", "invoice-intelligence-local-bge-embedding:latest")]
    assert cleanup.candidates(rows, []) == []
    assert cleanup.candidates(rows, [], True) == rows
    assert cleanup.candidates(rows, [{"image": "model"}], True) == []
