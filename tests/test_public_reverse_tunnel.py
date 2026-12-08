import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("filename", ["compose.local-public.yml", "compose.desktop-public.yml"])
def test_public_entry_uses_reverse_ssh_instead_of_quick_tunnel(filename):
    response = subprocess.run(
        ["docker", "compose", "-f", filename, "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    services = json.loads(response.stdout)["services"]
    assert "vercel-tunnel" not in services
    tunnel = services["public-tunnel"]
    assert tunnel["restart"] == "no"
    assert not tunnel.get("ports")
    assert tunnel["depends_on"]["vercel-gateway"]["condition"] == "service_healthy"
    assert {item["source"] for item in tunnel["secrets"]} == {
        "public_tunnel_key", "public_known_hosts",
    }


def test_reverse_forward_is_loopback_and_separate_from_database_tunnel():
    script = (ROOT / "docker/public-tunnel.sh").read_text(encoding="utf-8")
    assert "-R 127.0.0.1:18082:vercel-gateway:8080" in script
    assert "StrictHostKeyChecking=yes" in script
    assert "ExitOnForwardFailure=yes" in script
    assert "ServerAliveInterval=15" in script
    assert "invoice_storage_ed25519" not in script
    assert "-L " not in script


def test_caddy_only_proxies_project_paths_without_stripping_bearer_tokens():
    config = (ROOT / "deploy/caddy/invoice.caddy").read_text(encoding="utf-8")
    assert "origin-invoice.takagihub.online" in config
    assert "reverse_proxy 127.0.0.1:18082" in config
    assert "/api/* /realms/invoice-acceptance/* /resources/*" in config
    assert 'respond "Not found" 404' in config
    assert "-Authorization" not in config
    assert "basic_auth" not in config
    assert "header_up X-Forwarded-Proto https" in config
