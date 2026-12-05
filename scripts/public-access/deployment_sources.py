"""统一Worker模块清单，包含以文本绑定的浏览器脚本。"""

from pathlib import Path


def worker_sources():
    directory = Path(__file__).resolve().parent
    names = (
        "worker.mjs", "access.mjs", "routes.mjs", "api-routes.mjs",
        "turnstile.mjs", "turnstile-client.js",
    )
    return {name: (directory / name).read_text(encoding="utf-8") for name in names}
