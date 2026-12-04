"""仅本机运维使用托管Hub，不导出或持久化云账户认证。"""

import json
import tomllib
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = ROOT / ".data/invited-public"


def rpc(method, parameters):
    config = tomllib.loads(Path.home().joinpath(".codex/config.toml").read_text(encoding="utf-8"))
    address = config["mcp_servers"]["magpie"]["url"]
    uri = urlsplit(address)
    if uri.hostname not in {"127.0.0.1", "localhost", "::1"} or uri.scheme not in {"http", "https"} or uri.username:
        raise RuntimeError("ManagedHubMustBeLoopback")
    identity = uuid.uuid4().hex
    with httpx.Client(timeout=240, trust_env=False) as client:
        response = client.post(address, json={"jsonrpc": "2.0", "id": identity, "method": method, "params": parameters},
                               headers={"Accept": "application/json, text/event-stream"})
    response.raise_for_status()
    try:
        envelope = response.json()
    except ValueError:
        messages = [json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith("data:")]
        envelope = next(row for row in messages if row.get("id") == identity)
    if envelope.get("error") or envelope.get("id") != identity:
        raise RuntimeError("ManagedHubResponseInvalid")
    return envelope["result"]


def call(name, arguments):
    value = rpc("tools/call", {"name": name, "arguments": arguments})
    for _ in range(8):
        if not isinstance(value, dict):
            return value
        if value.get("isError") or value.get("error"):
            # 失败载荷可能含敏感请求内容，不将其复制进日志。
            if name == 'cloudflare-api__execute':
                import re
                message = '\n'.join(part.get('text', '') for part in value.get('content', []))
                status = re.search(r'HTTP (\d{3})', message)
                codes = re.findall(r'"code"\s*:\s*(\d+)', message)
                reason = re.findall(r'"message"\s*:\s*"([^"\n]{1,300})"', message)
                print({'http_status': status.group(1) if status else None, 'error_codes': codes,
                       'safe_error': [v for v in reason if not any(x in v.lower() for x in ('secret','token','key'))][:2]})
            raise RuntimeError("ManagedOperationFailed:" + name)
        if "content" not in value:
            return value
        text = "\n".join(part["text"] for part in value["content"] if part.get("type") == "text")
        value = json.loads(text)
    raise RuntimeError("ManagedEnvelopeTooDeep")


def vercel(name, arguments):
    value = call("vercel__" + name, arguments)
    return value.get("result", value) if isinstance(value, dict) else value


def cloudflare(account, method, path, body=None, query=None):
    request = {"method": method, "path": path}
    if body is not None:
        request["body"] = body
    if query:
        request["query"] = query
    code = "async()=>await cloudflare.request(" + json.dumps(request, ensure_ascii=True) + ")"
    result = call("cloudflare-api__execute", {"account_id": account, "code": code, "truncate": False})
    if not result.get("success", False):
        raise RuntimeError("CloudflareOperationNotConfirmed")
    return result


def save(path, value):
    path = Path(path).resolve()
    if not path.is_relative_to(PRIVATE.resolve()):
        raise ValueError("PrivateOutputScopeInvalid")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def load(path, default=None):
    return json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else default
