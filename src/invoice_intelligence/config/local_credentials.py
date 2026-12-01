"""本地兼容服务凭据读取，不写入文件或日志。"""

import os

from pydantic import SecretStr


def local_codex_api_key() -> SecretStr | None:
    value = os.environ.get("LOCAL_CODEX_API_KEY", "").strip()
    if not value and os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                stored, _ = winreg.QueryValueEx(key, "LOCAL_CODEX_API_KEY")
                value = stored.strip() if isinstance(stored, str) else ""
        except FileNotFoundError:
            pass
    return SecretStr(value) if value else None
