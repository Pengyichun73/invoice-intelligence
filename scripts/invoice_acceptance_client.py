"""仅访问本机验收环境，令牌和字段值不写日志。"""

import importlib.util
import json
import re
import subprocess
import time
from pathlib import Path

import httpx
import jwt

ROOT = Path(__file__).resolve().parents[1]
CREDENTIALS = ROOT / "secrets/final-invoice-acceptance.txt"
API = "http://127.0.0.1:8200"
AUTHORITY = "http://127.0.0.1:18080/realms/invoice-acceptance"


class ProbeFailure(RuntimeError):
    def __init__(self, error_type):
        self.error_type = error_type if str(error_type).isidentifier() else "ProbeUnavailable"
        super().__init__(self.error_type)


def authenticated(account):
    spec = importlib.util.spec_from_file_location(
        "acceptance_auth", ROOT / "scripts/verify-acceptance-auth.py"
    )
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    token = helper.token_for(account["username"], account["password"])
    key = (
        jwt.PyJWKClient(AUTHORITY + "/protocol/openid-connect/certs")
        .get_signing_key_from_jwt(token)
        .key
    )
    claims = jwt.decode(
        token, key=key, algorithms=["RS256"], audience="invoice-intelligence-api", issuer=AUTHORITY
    )
    return token, claims


class AcceptanceClient:
    def __init__(self, account):
        self.account = account
        self.token, self.claims = authenticated(account)
        self.http = httpx.Client(
            base_url=API,
            timeout=180,
            trust_env=False,
            headers={"Authorization": f"Bearer {self.token}"},
        )

    def ensure_auth(self):
        if self.claims["exp"] - time.time() < 60:
            token, claims = authenticated(self.account)
            if claims["tenant_id"] != self.claims["tenant_id"]:
                raise RuntimeError("TrustedTenantChanged")
            self.token, self.claims = token, claims
            self.http.headers["Authorization"] = f"Bearer {token}"

    def probe(self, action, **arguments):
        self.ensure_auth()
        code = (ROOT / "scripts/invoice_acceptance_probe.py").read_text(encoding="utf-8")
        request = {"action": action, "bearer_token": self.token, **arguments}
        result = subprocess.run(
            ["docker", "exec", "-i", "invoice-intelligence-api-1", "python", "-c", code],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=240,
        )
        # 容器日志可能含前置日志，只解析最后一个 JSON envelope；不输出 stdout/stderr。
        rows = [line for line in result.stdout.splitlines() if line.startswith('{"ok":')]
        envelope = json.loads(rows[-1]) if rows else {"ok": False, "error_type": "ProbeUnavailable"}
        if not envelope["ok"]:
            raise ProbeFailure(envelope["error_type"])
        data = envelope["data"]
        if "tenant_id" in data and data["tenant_id"] != self.claims["tenant_id"]:
            raise RuntimeError("TrustedTenantChanged")
        if action in {"pins", "preflight"}:
            names = [
                f"invoice-intelligence-{name}-1"
                for name in (
                    "api",
                    "extraction-worker",
                    "invoice-segmentation-worker",
                    "evaluation-worker",
                    "storage-lifecycle-worker",
                    "memory-admission",
                    "conflict-reevaluation",
                    "transaction-analysis-worker",
                )
            ]
            versions = subprocess.check_output(
                ["docker", "inspect", "--format", "{{.Name}} {{.Image}}", *names], text=True
            )
            data["application_images"] = dict(line.split() for line in versions.splitlines())
        return data

    def request(self, method, path, **kwargs):
        if not path.startswith("/api/v1/") or ".." in path or "\\" in path:
            raise ValueError("Only local business API paths are allowed")
        if method != "GET" and not (
            method == "POST"
            and (
                path == "/api/v1/documents"
                or re.fullmatch(r"/api/v1/documents/[0-9a-f-]{36}/extract", path)
            )
        ):
            raise ValueError("Acceptance client only permits upload and extraction writes")
        self.ensure_auth()
        try:
            response = self.http.request(method, path, **kwargs)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError):
            if method != "GET":
                raise
            time.sleep(1)
            response = self.http.request(method, path, **kwargs)
        if response.status_code >= 400:
            error = RuntimeError(f"HTTP_{response.status_code}")
            error.status = response.status_code
            error.trace_id = response.headers.get("X-Trace-ID")
            raise error
        return response.json(), response.headers.get("X-Trace-ID")

    def close(self):
        self.http.close()
