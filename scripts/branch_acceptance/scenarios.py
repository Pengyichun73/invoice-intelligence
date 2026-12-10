"""真实隔离API贯通；所有请求及状态只保留技术摘要。"""

import base64
import hashlib
import io
import json
import time
import traceback
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

from .environment import write_json


class ScenarioFailure(AssertionError):
    pass


class Session:
    def __init__(self, folder):
        self.folder = folder
        self.manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        self.accounts = json.loads((folder / "accounts.json").read_text(encoding="utf-8"))
        self.base = f"http://127.0.0.1:{self.manifest['ports']['api']}"
        realm = self.manifest.get("realm", self.manifest["project"])
        self.auth = f"http://127.0.0.1:{self.manifest['ports']['auth']}/realms/{realm}"
        self.stub = f"http://127.0.0.1:{self.manifest['ports']['stub']}"
        self.http = httpx.Client(timeout=120, trust_env=False)
        self.tokens, self.refs, self.results, self.requests = {}, {}, [], []

    def token(self, actor):
        if actor in self.tokens:
            payload = self.tokens[actor].split(".")[1]
            expiry = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))[
                "exp"
            ]
            if expiry <= time.time() + 30:
                self.tokens.pop(actor)
        if actor not in self.tokens:
            account = self.accounts[actor]
            response = self.http.post(
                self.auth + "/protocol/openid-connect/token",
                data={
                    "client_id": "branch-console",
                    "grant_type": "password",
                    "username": actor,
                    "password": account["password"],
                },
            )
            if response.status_code != 200:
                raise ScenarioFailure(f"IsolatedLoginFailed:{actor}:{response.status_code}")
            self.tokens[actor] = response.json()["access_token"]
        return self.tokens[actor]

    def call(self, method, path, *, actor="a-admin", expected=(200,), key=None, **kwargs):
        if not path.startswith("/api/v1/") or ".." in path:
            raise ValueError("Only isolated business API paths allowed")
        headers = {} if actor is None else {"Authorization": "Bearer " + self.token(actor)}
        if method != "GET":
            headers["Idempotency-Key"] = (
                key
                or "branch-"
                + hashlib.sha256(
                    (
                        actor + method + path + json.dumps(kwargs.get("json"), sort_keys=True)
                    ).encode()
                ).hexdigest()
            )
        response = self.http.request(method, self.base + path, headers=headers, **kwargs)
        self.requests.append(
            {
                "method": method,
                "path": path,
                "actor": actor,
                "status": response.status_code,
                "trace_id": response.headers.get("x-trace-id"),
            }
        )
        if response.status_code not in expected:
            payload = (
                response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            write_json(
                self.folder / "evidence/last-http-failure.json",
                {
                    "method": method,
                    "path": path,
                    "status": response.status_code,
                    "code": payload.get("code"),
                    "message": payload.get("message"),
                    "trace_id": response.headers.get("x-trace-id"),
                    "validation": [
                        {"loc": item.get("loc"), "type": item.get("type")}
                        for item in payload.get("detail", [])
                        if isinstance(item, dict)
                    ]
                    if response.status_code == 422
                    else None,
                },
            )
            import shutil

            shutil.copyfile(
                self.folder / "evidence/last-http-failure.json",
                self.folder / f"evidence/http-failure-{len(self.requests):05}.json",
            )
            raise ScenarioFailure(f"UnexpectedStatus:{method}:{path}:{response.status_code}")
        if response.headers.get("content-type", "").startswith("application/json"):
            return response.json()
        return response.content

    def case(self, identity, family, action, requires=()):
        blocked = [key for key in requires if key not in self.refs]
        if blocked:
            self.results.append(
                {"id": identity, "family": family, "status": "blocked", "missing": blocked}
            )
            self.save()
            return
        started = time.monotonic()
        try:
            action()
        except Exception as error:
            from sqlalchemy.exc import SQLAlchemyError

            if isinstance(error, SQLAlchemyError):
                driver = getattr(error, "orig", None)
                reason = (
                    "database:"
                    + str(getattr(driver, "sqlstate", None))
                    + ":"
                    + str(getattr(getattr(driver, "diag", None), "constraint_name", None))
                )
            else:
                reason = str(error)[:256]
            self.results.append(
                {
                    "id": identity,
                    "family": family,
                    "status": "failed",
                    "error_type": type(error).__name__,
                    "reason": reason,
                    "location": str(traceback.extract_tb(error.__traceback__)[-1])[:256],
                }
            )
        else:
            self.results.append(
                {
                    "id": identity,
                    "family": family,
                    "status": "passed",
                    "seconds": round(time.monotonic() - started, 3),
                }
            )
        self.save()
        print(json.dumps(self.results[-1], ensure_ascii=False), flush=True)

    def save(self):
        from .inventory import annotate_routes, route_inventory, state_inventory

        root = Path(__file__).resolve().parents[2]
        write_json(
            self.folder / "route-matrix.json", annotate_routes(route_inventory(root), self.requests)
        )
        write_json(self.folder / "state-matrix.json", state_inventory(root))
        write_json(
            self.folder / "scenario-report.json",
            {
                "kind": "isolated-real-middleware",
                "project": self.manifest["project"],
                "scenarios": self.results,
                "requests": self.requests,
                "passed": bool(self.results) and all(x["status"] == "passed" for x in self.results),
                "real_model_requests": 0,
                "business_accuracy_passed": False,
            },
        )
        write_json(self.folder / "evidence/references.json", self.refs)

    def wait_run(self, identity):
        deadline = time.monotonic() + (1800 if self.manifest.get("shared_database") else 120)
        while time.monotonic() < deadline:
            run = self.call("GET", "/api/v1/runs/" + identity)
            if run["status"] in {"completed", "pending_review", "failed"}:
                return run
            time.sleep(2)
        raise ScenarioFailure("SyntheticRunTimeout:" + identity)

    def upload(self, case, *, actor="a-admin"):
        # 固定像素标记和文字都为合成数据，不读取真实票据目录。
        import sys

        sys.path.insert(0, str(Path(__file__).parent))
        from stub import invoice_values, paint_marker, visible_label

        image = Image.new("RGB", (1024, 1200), "white")
        draw = ImageDraw.Draw(image)
        paint_marker(image, case)
        font = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 21)
        from invoice_intelligence.domain.invoice import InvoiceExtraction

        for i, (path, field) in enumerate(InvoiceExtraction.model_fields.items()):
            label = visible_label(path, field, case)
            draw.text((50, 50 + i * 50), label, fill="black", font=font)
            value = invoice_values(case)[path]
            if value is not None:
                draw.text((260, 50 + i * 50), str(value), fill="black", font=font)
        content = io.BytesIO()
        image.save(content, format="PNG")
        return self.call(
            "POST",
            "/api/v1/documents",
            actor=actor,
            expected=(201,),
            key=f"synthetic-upload-{case}-{actor}",
            files={"file": (f"SYNTHETIC-{case}.png", content.getvalue(), "image/png")},
        )

    def extract(self, doc, name):
        run = self.call(
            "POST",
            f"/api/v1/documents/{doc['document_id']}/extract",
            key="synthetic-extract-" + name,
            expected=(202,),
        )
        final = self.wait_run(run["run_id"])
        self.refs[name] = {
            "document_id": doc["document_id"],
            "run_id": run["run_id"],
            "status": final["status"],
            "checksum": doc["checksum"],
        }
        if final["status"] == "failed":
            raise ScenarioFailure("SyntheticExtractionFailed:" + run["run_id"])
        return final


def authentication(s):
    from .controller import command, compose

    identity = compose(s.folder, "ps", "-q", "api")
    networks = json.loads(
        command(["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", identity])
    )
    assert list(networks) == [s.manifest["project"] + "_default"]
    internal = command(
        [
            "docker",
            "network",
            "inspect",
            "--format",
            "{{.Internal}}",
            s.manifest["project"] + "_default",
        ]
    )
    assert internal == "true"
    s.refs["network_isolation"] = True
    s.call("GET", "/api/v1/ready", actor=None, expected=(401,))
    for actor in s.accounts:
        s.token(actor)
    s.call("GET", "/api/v1/reviews", actor="a-reader")
    s.call("GET", "/api/v1/memory/admissions", actor="a-reader", expected=(403,))
    s.call("GET", "/api/v1/ready")
    s.refs["auth"] = True


def documents(s):
    s.call(
        "POST",
        "/api/v1/documents",
        expected=(415, 422, 400),
        files={"file": ("bad.png", b"SYNTHETIC invalid file", "image/png")},
    )
    first = s.upload(0)
    duplicate = s.upload(0)
    assert first["document_id"] == duplicate["document_id"]
    foreign = s.upload(0, actor="b-admin")
    assert foreign["document_id"] != first["document_id"]
    for endpoint in ("preview", "download-url"):
        denied = s.call(
            "GET",
            f"/api/v1/documents/{first['document_id']}/{endpoint}",
            actor="b-admin",
            expected=(404,),
        )
        missing = s.call(
            "GET",
            f"/api/v1/documents/00000000-0000-0000-0000-000000000000/{endpoint}",
            actor="b-admin",
            expected=(404,),
        )
        assert denied.get("code") == missing.get("code")
    s.call("GET", f"/api/v1/documents/{first['document_id']}/preview")
    s.extract(first, "baseline")


def extraction_branches(s):
    for number, name in (
        (1, "missing"),
        (2, "arithmetic"),
        (3, "null"),
        (4, "alias1"),
        (5, "alias2"),
    ):
        s.extract(s.upload(number), name)
    assert s.refs["missing"]["status"] == "pending_review"
    s.call("GET", "/api/v1/runs/" + s.refs["null"]["run_id"] + "/result", expected=(200, 409))
    # 待审Run可能尚无write-once结果，空值语义另外以原始证据阶段读取。
    s.refs["extraction"] = True


def review(s):
    s.extract(s.upload(6), "correction")
    items = s.call("GET", "/api/v1/reviews")["items"]
    target = next(x for x in items if x["run_id"] == s.refs["correction"]["run_id"])
    identity = target["review_id"]
    claimed = s.call(
        "POST",
        f"/api/v1/reviews/{identity}/claim",
        actor="a-reviewer",
        json={"expected_revision": target["revision"], "lease_seconds": 60},
    )
    s.call(
        "POST",
        f"/api/v1/reviews/{identity}/claim",
        actor="a-reviewer2",
        expected=(409,),
        json={"expected_revision": target["revision"], "lease_seconds": 60},
    )
    detail = claimed["task"]
    invoice = dict(detail["current_invoice"])
    from invoice_intelligence.domain.invoice import InvoiceExtraction

    fields = [
        {"field_path": path, "action": "confirm_correct", "reason": "synthetic fixed reference"}
        for path in (
            item["field_path"] for item in detail["request"]["fields"] if item["field_path"]
        )
    ]
    # case6视觉候选错误、OCR及合成原件一致，人工修正只用预先固定答案。
    invoice["invoice_number"] = "SYNTHETIC-INVOICE_NUMBER"
    next(f for f in fields if f["field_path"] == "invoice_number")["action"] = "correct"
    labels = {field.title: path for path, field in InvoiceExtraction.model_fields.items()}
    bindings = []
    for item in detail["request"].get("field_bindings", []):
        decision = item.get("binding_decision") or {}
        if decision.get("status") == "ignored" or (
            decision.get("status") == "accepted" and item.get("association_verified")
        ):
            continue
        path = labels[item["observed_label"]]
        entry = {
            "evidence_id": item["evidence_id"],
            "selected_canonical_field_path": path,
            "action": "map",
            "reason": "synthetic canonical visible label",
        }
        boxes = [
            box for box in item.get("review_ocr_boxes", []) if box["text"] == str(invoice[path])
        ]
        if len(boxes) == 1:
            entry["selected_ocr_reference"] = boxes[0]["reference_id"]
        bindings.append(entry)
    body = {
        "expected_revision": detail["revision"],
        "lease_token": claimed["lease_token"],
        "correction": {"corrected_invoice": invoice, "fields": fields, "field_bindings": bindings},
    }
    s.call(
        "POST",
        f"/api/v1/reviews/{identity}/submit",
        actor="a-reviewer2",
        json=body,
        expected=(403, 409),
    )
    saved = s.call(
        "POST",
        f"/api/v1/reviews/{identity}/submit",
        actor="a-reviewer",
        json=body,
        key="review-correction",
    )
    replay = s.call(
        "POST",
        f"/api/v1/reviews/{identity}/submit",
        actor="a-reviewer",
        json=body,
        key="review-correction",
    )
    assert saved["task"]["revision"] == replay["task"]["revision"]
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        final = s.call("GET", "/api/v1/runs/" + s.refs["correction"]["run_id"])
        if final["status"] == "completed":
            break
        time.sleep(0.5)
    assert final["status"] == "completed"
    s.refs["reviewed"] = s.refs["correction"]


def gold(s):
    doc = s.refs["baseline"]
    path = "/api/v1/memory/gold/" + doc["document_id"]
    fields = {
        p: {"state": "absent", "value": None}
        for p in __import__(
            "invoice_intelligence.domain.invoice", fromlist=["InvoiceExtraction"]
        ).InvoiceExtraction.model_fields
    }
    fields["invoice_number"] = {
        "state": "present",
        "value": "SYNTHETIC-INVOICE_NUMBER",
        "page_number": 1,
        "bounding_box": [0.25, 0.16, 0.85, 0.19],
        "observed_text": "SYNTHETIC-INVOICE_NUMBER",
    }
    versions = {
        "schema_version": "5.0.0",
        "model_version": "synthetic-vision",
        "prompt_version": "synthetic-independent",
        "catalog_version": "synthetic-reference",
    }
    body = {"template_group": "synthetic-layout", "versions": versions, "fields": fields}
    s.call("POST", path + "/annotations", actor="a-reader", json=body, expected=(403,))
    s.call("POST", path + "/annotations", json=body)
    second = json.loads(json.dumps(body))
    second["fields"]["invoice_number"].update(
        value="SYNTHETIC-DISAGREEMENT", observed_text="SYNTHETIC-DISAGREEMENT"
    )
    s.call("POST", path + "/annotations", actor="a-evaluator", json=second)
    comparison = s.call("GET", path + "/comparison", actor="a-adjudicator")
    assert comparison["disagreements"] == ["invoice_number"]
    s.call(
        "POST",
        path + "/adjudication",
        actor="a-adjudicator",
        json={
            "document_checksum": comparison["document_checksum"],
            "annotation_checksums": comparison["annotation_checksums"],
            "field_choices": {"invoice_number": "first"},
        },
    )
    frozen = s.call("GET", path + "/frozen", actor="a-adjudicator")
    assert frozen["status"] == "frozen"
    s.call("POST", path + "/annotations", json=body, expected=(409,))
    s.refs["gold"] = doc["document_id"]


def finance(s):
    run = s.refs["reviewed"]["run_id"]
    created = s.call("POST", "/api/v1/accounting/candidates", json={"run_id": run})
    path = "/api/v1/accounting/candidates/" + created["candidate_id"]
    s.call("GET", path, actor="b-admin", expected=(404,))
    body = {
        "expected_revision": created["revision"],
        "tax_rule_version": "synthetic-tax",
        "chart_of_accounts_version": "synthetic-chart",
        "posting_rule_version": "synthetic-posting",
        "tax_code": "synthetic",
        "taxable_amount": "100",
        "tax_amount": "10",
        "lines": [
            {
                "account_code": "synthetic-debit",
                "side": "debit",
                "amount": "110",
                "currency": "CNY",
            },
            {
                "account_code": "synthetic-credit",
                "side": "credit",
                "amount": "110",
                "currency": "CNY",
            },
        ],
    }
    invalid = json.loads(json.dumps(body))
    invalid["lines"][0]["amount"] = "109"
    s.call("POST", path + "/approve", json=invalid, expected=(422,))
    approved = s.call("POST", path + "/approve", json=body)
    s.call("POST", path + "/post", json={"expected_revision": created["revision"]}, expected=(409,))
    posted = s.call(
        "POST",
        path + "/post",
        json={"expected_revision": approved["revision"]},
        key="financial-post",
    )
    replay = s.call(
        "POST",
        path + "/post",
        json={"expected_revision": approved["revision"]},
        key="financial-post",
    )
    assert replay == posted
    assert len(s.call("GET", path + "/audit")) >= 3
    s.refs["accounting"] = created["candidate_id"]


def transactions(s):
    candidate = s.call(
        "POST",
        "/api/v1/transactions/candidates/analyze",
        expected=(201,),
        json={"run_id": s.refs["reviewed"]["run_id"]},
        key="transaction-analysis",
    )
    path = "/api/v1/transactions/candidates/" + candidate["candidate_transaction_id"]
    s.call("GET", path, actor="b-admin", expected=(404,))
    reviewed = s.call(
        "POST",
        path + "/review",
        json={"decision": "confirmed", "expected_revision": candidate["revision"]},
    )
    assert s.call("GET", path)["revision"] == reviewed["revision"]
    s.call(
        "POST",
        path + "/review",
        json={"decision": "dismissed", "expected_revision": candidate["revision"]},
        expected=(409,),
    )
    s.refs["transaction"] = candidate["candidate_transaction_id"]


def run(folder, *, database_adapter=None):
    s = Session(folder)
    try:
        s.case("AUTH-01", "identity", lambda: authentication(s))
        s.case("DOC-01", "documents", lambda: documents(s), ("auth",))
        s.case("EXT-01", "extraction", lambda: extraction_branches(s), ("baseline",))
        from .governance_cases import admissions_and_pair, aliases_and_fields

        s.case("FLD-01", "field-publication", lambda: aliases_and_fields(s), ("alias1", "alias2"))
        s.case("REV-01", "reviews", lambda: review(s), ("field_release",))
        s.case(
            "MEM-01", "memory-pair", lambda: admissions_and_pair(s), ("reviewed", "field_release")
        )
        s.case("GOLD-01", "gold", lambda: gold(s), ("baseline",))
        s.case("FIN-01", "accounting", lambda: finance(s), ("reviewed",))
        s.case("TRX-01", "transactions", lambda: transactions(s), ("reviewed",))
        from .fault_cases import run_faults

        run_faults(s)
        from .extended_cases import run_extended

        run_extended(s)
        if s.manifest.get("shared_database"):
            from .shared_cases import run_shared

            run_shared(s)
        from .controller import ROOT, command

        def browser():
            s.save()
            command(
                ["node", "scripts/build-branch-preview.mjs", s.folder],
                log=s.folder / "browser-build.log",
                timeout=180,
            )
            command(
                [
                    ROOT / "artifacts/ui-venv/Scripts/python.exe",
                    ROOT / "frontend/tests/branch.browser.py",
                    "--folder",
                    s.folder,
                ],
                log=s.folder / "browser.log",
                timeout=420,
            )
            s.refs["browser"] = True

        s.case("UI-01", "real-browser", browser, ("browser_training_job",))
        if s.manifest.get("shared_database"):
            from .shared_backup import backup_restore
        else:
            from .backup_cases import backup_restore

        s.case(
            "BKP-01",
            "backup-restore",
            lambda: backup_restore(s, database_adapter=database_adapter) if database_adapter else backup_restore(s),
            ("paired_release", "training", "promotion", "gold", "browser")
            + (
                ("real_concurrency", "real_compensation", "real_lifecycle")
                if s.manifest.get("shared_database")
                else ()
            ),
        )
    finally:
        s.save()
        s.http.close()
    if any(item["status"] != "passed" for item in s.results):
        raise ScenarioFailure("IsolatedBranchAcceptanceIncomplete")
