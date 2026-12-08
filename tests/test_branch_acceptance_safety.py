"""全局验收工具必须在任何停启或写入前拒绝错误归属。"""

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


def module():
    return importlib.import_module("branch_acceptance.environment")


@pytest.mark.parametrize("project", ["invoice-intelligence", "other", "branch-acceptance-../x", ""])
def test_foreign_project_is_rejected(project):
    with pytest.raises(ValueError):
        module().validate_project(project)


def test_isolated_compose_has_no_development_mounts_or_external_network(tmp_path):
    env = module()
    config = env.compose_config(
        "branch-acceptance-synthetic",
        tmp_path,
        "synthetic-image",
        {
            "api": 28020,
            "auth": 28021,
            "stub": 28022,
        },
        {
            "business": "synthetic",
            "checkpoint": "synthetic",
            "auth": "synthetic",
            "storage": "synthetic",
        },
    )
    assert config["networks"]["default"]["internal"] is True
    assert all(not volume.get("external") for volume in config["volumes"].values())
    assert all("env_file" not in service for service in config["services"].values())
    for service in config["services"].values():
        for value in service.get("ports", []):
            assert value.startswith("127.0.0.1:")
    assert "host.docker.internal" not in str(config)
    assert ".env.compose" not in str(config)
    assert not config["services"]["api"].get("ports")
    assert config["services"]["gateway"]["networks"] == ["default", "edge"]


def test_unsafe_artifact_root_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        module().validate_folder(tmp_path / ".." / "outside", tmp_path)


def test_nonempty_restore_target_cannot_be_reused(tmp_path):
    folder = tmp_path / "existing"
    folder.mkdir()
    (folder / "sentinel").write_text("retained", encoding="utf-8")
    with pytest.raises(ValueError):
        module().new_restore_folder(folder)
    assert (folder / "sentinel").read_text(encoding="utf-8") == "retained"


def test_received_run_is_not_a_terminal_success(monkeypatch):
    scenarios = importlib.import_module("branch_acceptance.scenarios")
    session = object.__new__(scenarios.Session)
    responses = iter(({"status": "received"}, {"status": "processing"}, {"status": "completed"}))
    session.call = lambda *args: next(responses)
    monkeypatch.setattr(scenarios.time, "sleep", lambda seconds: None)
    assert session.wait_run("synthetic")["status"] == "completed"


@pytest.mark.parametrize("case", range(10))
def test_fixture_marker_survives_real_image_enhancement(case):
    import base64
    from io import BytesIO
    from types import SimpleNamespace

    from PIL import Image

    from invoice_intelligence.infrastructure.documents.processor import PillowMuPdfDocumentProcessor

    stub = importlib.import_module("branch_acceptance.stub")
    image = Image.new("RGB", (1024, 1200), "white")
    stub.paint_marker(image, case)
    normalized = PillowMuPdfDocumentProcessor._enhance_image(
        image,
        SimpleNamespace(
            image_preprocessing_contrast=1.15,
            image_preprocessing_sharpness=1.5,
        ),
    )
    output = BytesIO()
    normalized.save(output, format="PNG")
    assert stub.case_from_image(base64.b64encode(output.getvalue()).decode()) == case


def test_foreign_container_cannot_enter_restore_list():
    controller = importlib.import_module("branch_acceptance.controller")
    with pytest.raises(ValueError):
        controller.verify_original_inventory(
            [{"id": "unrelated", "image": "saved"}],
            inspect=lambda identity: ("other-project", "saved"),
        )


def test_container_replaced_since_snapshot_is_rejected():
    controller = importlib.import_module("branch_acceptance.controller")
    with pytest.raises(ValueError):
        controller.verify_original_inventory(
            [{"id": "original", "image": "saved"}],
            inspect=lambda identity: ("invoice-intelligence", "different"),
        )


def test_restore_removes_isolated_containers_volumes_and_original_restart_survives_cleanup_failure(
    tmp_path,
):
    import json

    controller = importlib.import_module("branch_acceptance.controller")
    folder = tmp_path / "run"
    folder.mkdir()
    manifest = {
        "project": "branch-acceptance-synthetic",
        "image": "invoice-branch-acceptance:20261127-120000-000000",
        "original_pause_started": True,
        "original": [
            {"id": "original-api", "name": "/invoice-intelligence-api-1", "image": "sha256:api"},
            {"id": "original-postgres", "name": "/invoice-intelligence-postgres-1",
             "image": "sha256:pg"},
        ],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "original-before.json").write_text(
        json.dumps({"database": {"synthetic": 1}, "stop_digest": "same"}), encoding="utf-8"
    )
    calls = []
    controller.compose = lambda target, *args, **kwargs: calls.append(args) or (
        (_ for _ in ()).throw(RuntimeError("CleanupFailed"))
        if args[0] == "down"
        else ""
    )
    controller.verify_original_inventory = lambda rows: None

    def fake_command(args, **kwargs):
        calls.append(tuple(args))
        if args[:3] == ["docker", "image", "inspect"]:
            return "sha256:synthetic"
        if "inspect" not in args:
            return ""
        if "{{.Image}}" not in args:
            return "healthy"
        return {
            "original-api": "sha256:api",
            "original-postgres": "sha256:pg",
        }[args[-1]]

    controller.command = fake_command
    controller.wait_http = lambda url: None
    controller.baseline = lambda: {"database": {"synthetic": 1}, "stop_digest": "same"}
    controller.time.sleep = lambda seconds: None
    with pytest.raises(RuntimeError, match="CleanupFailed"):
        controller.restore(folder)
    assert calls[0] == ("down", "--volumes", "--remove-orphans")
    assert ("docker", "image", "rm", "invoice-branch-acceptance:20261127-120000-000000") in calls
    assert ("docker", "image", "rm", "invoice-branch-base:20261127-120000-000000") in calls
    assert any(call[:2] == ("docker", "start") and "original-postgres" in call for call in calls)
    assert any(call[:2] == ("docker", "start") and "original-api" in call for call in calls)
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["restored"] is True


def test_region_fixture_does_not_fabricate_values_without_a_marker():
    import base64
    from io import BytesIO

    from PIL import Image

    stub = importlib.import_module("branch_acceptance.stub")
    image = Image.new("RGB", (1024, 1200), "white")
    stub.paint_marker(image, 7)
    crop = image.crop((34, 730, 900, 810))
    output = BytesIO()
    crop.save(output, format="PNG")
    assert stub.case_from_image(base64.b64encode(output.getvalue()).decode()) == 7
    image = Image.new("RGB", (100, 100), "white")
    output = BytesIO()
    image.save(output, format="PNG")
    case = stub.case_from_image(base64.b64encode(output.getvalue()).decode())
    assert case == -1
    assert all(value is None for value in stub.visual_payload(case)["invoice"].values())


def test_concurrent_controller_cannot_take_live_lock(tmp_path):
    protection = importlib.import_module("branch_acceptance.protection")
    path = tmp_path / "active.lock"
    with protection.exclusive_run(path, tmp_path, alive=lambda pid: True):
        with pytest.raises(RuntimeError, match="AlreadyRunning"):
            with protection.exclusive_run(path, tmp_path, alive=lambda pid: True):
                pass
    assert not path.exists()


def test_stale_controller_requires_explicit_restore(tmp_path):
    import json

    protection = importlib.import_module("branch_acceptance.protection")
    path = tmp_path / "active.lock"
    path.write_text(
        json.dumps({"pid": 123, "folder": str(tmp_path), "nonce": "old"}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="ExplicitRestore"):
        with protection.exclusive_run(path, tmp_path, alive=lambda pid: False):
            pass
    assert path.exists()
