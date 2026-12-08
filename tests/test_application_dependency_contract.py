"""离线基础镜像契约回归，不使用 Docker 或远程依赖。"""

import io
import runpy
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "docker" / "verify-application-dependencies.py"
CONFIG = (
    '[build-system]\nrequires=["setuptools>=75","wheel"]\n[project]\n'
    'dependencies=["httpx>=0.27,<1.0"]\nrequires-python=">=3.12,<3.13"\n'
)


@pytest.mark.parametrize("change", ["none", "runtime", "build", "python", "missing", "invalid"])
def test_dependency_contract_reuse_requires_matching_saved_metadata(monkeypatch, change):
    monkeypatch.setattr(sys, "stdin", io.StringIO(CONFIG))
    monkeypatch.setattr(sys, "version_info", (3, 11) if change == "python" else (3, 12))
    saved = CONFIG
    if change == "runtime":
        saved = saved.replace("httpx>=0.27", "httpx>=0.28")
    if change == "build":
        saved = saved.replace("setuptools>=75", "setuptools>=76")
    if change == "invalid":
        saved = "not toml"

    def read_metadata(self, **kwargs):
        assert str(self).replace("\\", "/") == "/app/pyproject.toml"
        if change == "missing":
            raise OSError("synthetic unavailable metadata")
        return saved

    monkeypatch.setattr(Path, "read_text", read_metadata)
    if change == "none":
        runpy.run_path(str(SCRIPT), run_name="__main__")
    else:
        with pytest.raises(SystemExit):
            runpy.run_path(str(SCRIPT), run_name="__main__")
