import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("filename", ["compose.local.yml", "compose.local-public.yml"])
def test_hybrid_databases_are_remote_and_originals_remain_local(filename):
    result = subprocess.run(
        ["docker", "compose", "-f", filename, "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    config = json.loads(result.stdout)
    services = config["services"]
    for name in ("postgres", "postgres-auth", "postgres-checkpoint",
                 "local-bge-embedding", "local-bge-rerank"):
        assert name not in services
    for name in ("api", "extraction-worker", "invoice-segmentation-worker", "memory-admission",
                 "transaction-analysis-worker", "storage-lifecycle-worker", "migration"):
        service = services[name]
        environment = service["environment"]
        assert "@database-tunnel:5432/" in environment[
            "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"
        ]
        assert "@database-tunnel:5433/" in environment[
            "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN"
        ]
        assert environment["INVOICE_INTELLIGENCE_FILE_STORAGE_BACKEND"] == "local"
        assert "database-tunnel" in service["depends_on"]
        assert not any(name.startswith("postgres") for name in service["depends_on"])
        assert any(mount["source"] == "invoice_documents" for mount in service["volumes"])
    tunnel = services["database-tunnel"]
    assert not tunnel.get("ports")
    assert not services["object-storage"].get("ports")
    assert "jdbc:postgresql://database-tunnel:5434/" in services["keycloak"][
        "environment"
    ]["KC_DB_URL"]
    assert all(port["host_ip"] == "127.0.0.1" for port in services["frontend"]["ports"])
    if filename == "compose.local-public.yml":
        authority = "https://invoice.takagihub.online/realms/invoice-acceptance"
        assert services["api"]["environment"]["INVOICE_INTELLIGENCE_OIDC_ISSUER"] == authority
        assert services["keycloak"]["environment"]["KC_HOSTNAME"] == (
            "https://invoice.takagihub.online"
        )
        assert services["frontend"]["build"]["args"]["VITE_OIDC_AUTHORITY"] == authority
    else:
        authority = "http://127.0.0.1:18080/realms/invoice-acceptance"
        assert services["api"]["environment"]["INVOICE_INTELLIGENCE_OIDC_ISSUER"] == authority
        assert services["frontend"]["build"]["args"]["VITE_OIDC_AUTHORITY"] == authority
        assert services["keycloak"]["environment"]["KC_HOSTNAME"] == "http://127.0.0.1:18080"
        assert "KC_PROXY_HEADERS" not in services["keycloak"]["environment"]
        assert not any("tunnel" in name or name == "vercel-gateway" for name in services
                       if name != "database-tunnel")


def test_server_storage_is_isolated_and_only_binds_loopback():
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".env.compose", "-f", "deploy/storage/compose.yml",
         "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    config = json.loads(result.stdout)
    assert config["name"] == "invoice-intelligence-storage"
    assert set(config["services"]) == {"postgres", "postgres-checkpoint", "postgres-auth"}
    for service in config["services"].values():
        assert all(port["host_ip"] == "127.0.0.1" for port in service["ports"])
        assert service["secrets"] and service["volumes"]
        assert service["restart"] == "unless-stopped"
        assert int(service["mem_limit"]) <= 1024 ** 3
