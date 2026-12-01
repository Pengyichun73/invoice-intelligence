"""日志和诊断包共享的有界契约诊断过滤器。"""

import re

_DIAGNOSTIC = re.compile(
    r"(?:contract:rule=[a-z_]{1,64}:path=[A-Za-z0-9_.]{1,256}"
    r":expected=[a-z0-9_]{1,64}(?::field=[A-Za-z0-9_.]{1,128})?"
    r"|(?:schema:(?:missing|extra)|coverage:(?:missing|extra|duplicate))="
    r"[A-Za-z0-9_.,]{1,384}"
    r"|schema:type=[A-Za-z0-9_.]{1,256}:[a-z0-9_]{1,64}"
    r"|response:[A-Za-z_]{1,64}|content:(?:missing|invalid_json))\Z"
)


def safe_schema_diagnostics(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value[:20]
            if isinstance(item, str) and len(item) <= 512 and _DIAGNOSTIC.fullmatch(item)]
