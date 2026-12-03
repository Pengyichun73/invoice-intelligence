import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("filename", ["compose.desktop.yml", "compose.desktop-public.yml"])
def test_desktop_shares_image_without_gpu_or_bge_dependencies(filename):
    result = subprocess.run(
        ["docker", "compose", "-f", filename, "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    services = json.loads(result.stdout)["services"]
    assert "local-bge-embedding" not in services
    assert "local-bge-rerank" not in services
    assert "index-rebuild" not in services
    assert "evaluation-worker" not in services
    for name in (
        "api", "extraction-worker", "invoice-segmentation-worker", "memory-admission",
        "transaction-analysis-worker", "storage-lifecycle-worker", "conflict-reevaluation",
        "migration",
    ):
        service = services[name]
        assert service["image"] == "invoice-intelligence-api:latest"
        assert service["environment"]["INVOICE_INTELLIGENCE_EMBEDDING_PROVIDER"] == "siliconflow"
        assert service["environment"]["INVOICE_INTELLIGENCE_RERANKING_PROVIDER"] == "siliconflow"
        assert not service.get("gpus")
        assert not any("local-bge" in item for item in service.get("depends_on", {}))
        assert any(item["source"] == "siliconflow_api_key" for item in service["secrets"])
    assert "postgres" in services["api"]["depends_on"]
    assert "postgres-checkpoint" in services["api"]["depends_on"]
    assert "migration" in services["api"]["depends_on"]


def test_optional_bge_and_maintenance_services_are_preserved():
    result = subprocess.run(
        ["docker", "compose", "-f", "compose.desktop.yml", "--profile", "*",
         "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    services = json.loads(result.stdout)["services"]
    assert services["local-bge-embedding"]["profiles"] == ["local-bge"]
    assert services["local-bge-rerank"]["profiles"] == ["local-bge"]
    assert services["index-rebuild"]["profiles"] == ["maintenance"]
    assert services["evaluation-worker"]["profiles"] == ["maintenance"]


@pytest.mark.parametrize("filename", ["compose.desktop.yml", "compose.desktop-public.yml"])
def test_originals_and_lifecycle_share_local_volume_despite_external_defaults(
    filename, monkeypatch,
):
    monkeypatch.setenv("FILE_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("OBJECT_STORAGE_ENDPOINT_URL", "https://storage.example.invalid")
    result = subprocess.run(
        ["docker", "compose", "-f", filename, "--profile", "maintenance",
         "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    config = json.loads(result.stdout)
    services = config["services"]
    for name in (
        "api", "extraction-worker", "invoice-segmentation-worker", "memory-admission",
        "index-rebuild", "evaluation-worker", "storage-lifecycle-worker",
    ):
        service = services[name]
        environment = service["environment"]
        assert environment["INVOICE_INTELLIGENCE_FILE_STORAGE_BACKEND"] == "local"
        assert environment["INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL"] == (
            "http://object-storage:9000"
        )
        assert environment["INVOICE_INTELLIGENCE_FILE_STORAGE_ROOT"] == (
            "/var/lib/invoice-intelligence/documents"
        )
        mounts = [mount for mount in service["volumes"]
                  if mount["target"] == "/var/lib/invoice-intelligence/documents"]
        assert len(mounts) == 1
        assert mounts[0]["type"] == "volume" and mounts[0]["source"] == "invoice_documents"
    assert config["volumes"]["invoice_documents"]["name"] == (
        "invoice-intelligence_invoice_documents"
    )
    assert config["volumes"]["object_storage_data"]["name"] == (
        "invoice-intelligence_object_storage_data"
    )
    minio = services["object-storage"]
    assert all(port["host_ip"] == "127.0.0.1" for port in minio["ports"])
    assert any(mount["source"] == "object_storage_data" for mount in minio["volumes"])
