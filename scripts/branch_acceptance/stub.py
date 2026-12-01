"""确定性协议替身；仅隔离Compose网络可用，不转发任何外部请求。"""

import base64
import hashlib
import io
import json
import math
import ssl
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

from invoice_intelligence.domain.invoice import InvoiceExtraction

STATE = {"fault": None, "remaining": 0, "requests": [], "sequence": 0, "target": None}
JOBS = {}
MODEL_CONTENT = b"SYNTHETIC MODEL ARTIFACT; NO TRAINED WEIGHTS\n"
LOCK = threading.Lock()


def invoice_values(case=0):
    values = {path: "SYNTHETIC-" + path.upper() for path in InvoiceExtraction.model_fields}
    if case < 0:
        return dict.fromkeys(InvoiceExtraction.model_fields)
    values.update(
        bookkeeping_datetime="2026-01-12",
        invoice_date="2026-01-10",
        invoice_total_amount="100.00",
        invoice_total_tax_amount="10.00",
        invoice_total_tax_price="110.00",
        currency="CNY",
        is_seal="DN",
    )
    if case == 1:
        values["po_number"] = None
    if case == 2:
        values["invoice_total_tax_price"] = "999.00"
    if case == 3:
        values["is_seal"] = "NULL"
    if case == 7:
        values["invoice_number"] = None
    return values


def visible_label(path, field, case):
    if path == "attribute_1":
        if case in {4, 5}:
            return "供应商代号"
        if case in {14, 15}:
            return "供应商外码"
    return field.title


def case_from_image(content):
    try:
        image = Image.open(io.BytesIO(base64.b64decode(content)))
        rgb = image.convert("RGB")
        red, green, blue = rgb.split()
        mask = ImageChops.multiply(
            red.point(lambda x: 255 if x > 220 else 0), blue.point(lambda x: 255 if x > 220 else 0)
        )
        mask = ImageChops.multiply(mask, green.point(lambda x: 255 if x < 40 else 0))
        box = mask.getbbox()
        if box is None:
            return -1
        y = min(box[1] + 5, box[3] - 1)
        x = next((x for x in range(box[0], box[2]) if mask.getpixel((x, y))), None)
        if x is None:
            return -1
        if x + 53 >= rgb.width:
            return -1
        return sum((1 << i) for i in range(4) if rgb.getpixel((x + 17 + 12 * i, y))[0] < 128)
    except (ValueError, OSError):
        return -1


def paint_marker(image, case):
    draw = ImageDraw.Draw(image)
    for x, y in [(0, 0), *((50, 80 + i * 50) for i in range(18))]:
        draw.rectangle((x, y, x + 10, y + 12), fill=(255, 0, 255))
        draw.rectangle((x + 60, y, x + 70, y + 12), fill=(255, 0, 255))
        for i in range(4):
            draw.rectangle(
                (x + 12 + 12 * i, y, x + 22 + 12 * i, y + 12),
                fill="black" if case & (1 << i) else "white",
            )


def visual_payload(case):
    values = invoice_values(case)
    if case == 6:
        values["invoice_number"] = "SYNTHETIC-WRONG"
    evidence, bindings = [], []
    for i, (path, field) in enumerate(InvoiceExtraction.model_fields.items()):
        value = values[path]
        evidence.append(
            {
                "field_path": path,
                "source": "visual",
                "page_number": 1,
                "candidate_values": [] if value is None else [str(value)],
                "readability": "missing" if value is None else "readable",
                "validation_signals": [],
                "ambiguous": False,
            }
        )
        label = visible_label(path, field, case)
        bindings.append(
            {
                "observed_label": label,
                "page_number": 1,
                "bounding_box": {
                    "left": 50,
                    "top": 50 + i * 50,
                    "right": 230,
                    "bottom": 78 + i * 50,
                },
                "nearby_text": [],
                "observed_value_type": (
                    "decimal"
                    if path.startswith("invoice_total_")
                    else "date"
                    if path in {"invoice_date", "bookkeeping_datetime"}
                    else "string"
                ),
                "context_observations": [],
            }
        )
    return {
        "invoice": values,
        "evidence": evidence,
        "anomalies": [],
        "field_binding_evidence": bindings if case >= 0 else [],
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/artifacts/model.bin":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(MODEL_CONTENT)))
            self.end_headers()
            self.wfile.write(MODEL_CONTENT)
            return
        if self.path.startswith("/training/jobs/"):
            key = self.path.rsplit("/", 1)[-1]
            if key not in JOBS:
                return self.reply({"error": "not-found"}, 404)
            job = JOBS[key]
            if job["status"] != "cancelled":
                job.update(
                    status="succeeded",
                    artifact_uri="https://stub:8071/artifacts/model.bin",
                    artifact_checksum_sha256=hashlib.sha256(MODEL_CONTENT).hexdigest(),
                )
            return self.reply(job)
        if self.path in {"/health", "/healthz"}:
            return self.reply({"status": "ok", "isolated": True})
        if self.path == "/__stats":
            with LOCK:
                return self.reply(
                    {
                        "counts": dict(Counter(r["path"] for r in STATE["requests"])),
                        "requests": list(STATE["requests"]),
                        "external_requests": 0,
                    }
                )
        return self.reply({"error": "unsupported"}, 404)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size > 8 * 1024 * 1024:
            return self.reply({"error": "bounded"}, 413)
        body = json.loads(self.rfile.read(size) or b"{}")
        if self.path == "/__control":
            if set(body) - {"fault", "remaining", "target"} or body.get("fault") not in {
                None,
                "429",
                "500",
                "timeout",
                "disconnect",
                "malformed",
            }:
                return self.reply({"error": "invalid-control"}, 422)
            with LOCK:
                STATE.update(
                    fault=body.get("fault"),
                    remaining=body.get("remaining", 1),
                    target=body.get("target"),
                )
            return self.reply({"configured": True})
        with LOCK:
            STATE["sequence"] += 1
            number = STATE["sequence"]
            STATE["requests"].append(
                {
                    "sequence": number,
                    "path": self.path,
                    "trace_present": bool(self.headers.get("X-Trace-ID")),
                }
            )
            fault = (
                STATE["fault"]
                if STATE["remaining"] > 0
                and (STATE["target"] is None or STATE["target"] == self.path)
                else None
            )
            if fault:
                STATE["remaining"] -= 1
        if fault in {"429", "500"}:
            return self.reply(
                {"error": {"type": "synthetic", "message": "isolated fault"}}, int(fault)
            )
        if fault == "timeout":
            time.sleep(5)
        if fault == "disconnect":
            self.connection.close()
            return
        if fault == "malformed":
            return self.reply({"synthetic_invalid": True})
        if self.path == "/training/jobs":
            key = body["job_id"]
            job = JOBS.setdefault(
                key,
                {"job_id": key, "status": "submitted", "updated_at": datetime.now(UTC).isoformat()},
            )
            return self.reply(job)
        if self.path.startswith("/training/jobs/") and self.path.endswith("/cancel"):
            key = self.path.split("/")[-2]
            JOBS[key]["status"] = "cancelled"
            return self.reply(JOBS[key])
        if self.path == "/embed":
            vectors = []
            for text in body["texts"]:
                digest = hashlib.sha256(text.encode()).digest()
                vector = [float(digest[i % 32] - 127) for i in range(1024)]
                norm = math.sqrt(sum(x * x for x in vector))
                vectors.append([x / norm for x in vector])
            return self.reply({"vectors": vectors})
        if self.path == "/rerank":
            return self.reply(
                {"scores": [0.9 if body["query"] in text else 0.5 for text in body["documents"]]}
            )
        if self.path == "/ocr":
            case = case_from_image(body["file"])
            texts, boxes = [], []
            for i, (path, field) in enumerate(InvoiceExtraction.model_fields.items()):
                value = invoice_values(case)[path]
                texts.append(visible_label(path, field, case))
                boxes.append([50, 50 + i * 50, 230, 78 + i * 50])
                if value is not None:
                    texts.append(str(value))
                    boxes.append([260, 50 + i * 50, 850, 78 + i * 50])
            return self.reply(
                {
                    "logId": f"synthetic-{number}",
                    "errorCode": 0,
                    "errorMsg": "",
                    "result": {
                        "ocrResults": [
                            {
                                "prunedResult": {
                                    "rec_texts": texts,
                                    "rec_scores": [1.0] * len(texts),
                                    "rec_boxes": boxes,
                                }
                            }
                        ]
                    },
                }
            )
        if self.path == "/v1/responses":
            case = 0
            for message in body.get("input", []):
                for item in message.get("content", []):
                    if item.get("type") == "input_image":
                        case = case_from_image(item["image_url"].split(",", 1)[1])
            payload = visual_payload(case)
            return self.reply(
                {
                    "id": f"synthetic-{number}",
                    "object": "response",
                    "created_at": 1,
                    "model": "synthetic-vision",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "id": f"msg-{number}",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(payload),
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                }
            )
        if self.path == "/v1/chat/completions":
            case = 0
            for message in body.get("messages", []):
                content = message.get("content", [])
                if not isinstance(content, list):
                    continue
                for item in content:
                    if item.get("type") == "image_url":
                        case = case_from_image(item["image_url"]["url"].split(",", 1)[1])
            name = body.get("response_format", {}).get("json_schema", {}).get("name")
            payload = (
                {
                    "groups": [
                        {
                            "regions": [
                                {"page_number": 1, "left": 0, "top": 0, "right": 1, "bottom": 1}
                            ],
                            "uncertain": False,
                        }
                    ],
                    "uncertain": False,
                }
                if name == "invoice_layout"
                else visual_payload(case)
            )
            return self.reply(
                {
                    "id": f"synthetic-{number}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "synthetic-vision",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": json.dumps(payload)},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }
            )
        return self.reply({"error": "unsupported-protocol"}, 404)


if __name__ == "__main__":
    if (Path(__file__).parent / "stub-ca.pem").exists():
        secure = ThreadingHTTPServer(("0.0.0.0", 8071), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            str(Path(__file__).parent / "stub-ca.pem"), str(Path(__file__).parent / "stub-key.pem")
        )
        secure.socket = context.wrap_socket(secure.socket, server_side=True)
        threading.Thread(target=secure.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8070), Handler).serve_forever()
