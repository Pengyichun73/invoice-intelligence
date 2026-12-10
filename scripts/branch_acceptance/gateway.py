"""固定目标入口，连接宿主机与internal网络；不支持任意代理或CONNECT。"""

import http.client
import json
import os
import re
import select
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAULT = {"target": None, "remaining": 0}
FAULT_LOCK = threading.Lock()
API_HOST = os.environ.get("BRANCH_API_HOST", "api")
STORAGE_PREFIX = os.environ.get("BRANCH_STORAGE_PREFIX", "")
STORAGE_FAULT = False


def database_targets(environment):
    """只支持既有本机两种归属或固定SSH端口，不接受任意代理目标。"""
    mode = environment.get("BRANCH_DB_TRANSPORT", "local")
    prefix = environment.get("BRANCH_STORAGE_PREFIX", "")
    host = environment.get("BRANCH_DB_HOST", "postgres")
    if mode == "hybrid":
        if host != "database-tunnel" or not re.fullmatch(r"branch-[a-f0-9]{12}", prefix):
            raise ValueError("Owned hybrid gateway binding required")
        return [(15432, host, 5432), (15433, host, 5433),
                (19530, "invoice-intelligence-milvus-1", 19530)]
    if mode != "local" or host not in {"postgres", "invoice-intelligence-postgres-1"}:
        raise ValueError("Fixed database transport required")
    targets = [(15432, host, 5432)]
    if prefix:
        targets.extend([(15433, "invoice-intelligence-postgres-checkpoint-1", 5432),
                        (19530, "invoice-intelligence-milvus-1", 19530)])
    return targets


def response_length(method, upstream_length, content):
    return (
        upstream_length if method == "HEAD" and upstream_length is not None else str(len(content))
    )


def relay_stream(source, target):
    peers = (source, target)
    while True:
        ready, _, _ = select.select(peers, [], [], 10)
        if not ready:
            # Checkpointer持有长连接；空闲不等于连接失效。
            continue
        for peer in ready:
            content = peer.recv(65536)
            if not content:
                return
            destination = target if peer is source else source
            destination.sendall(content)


def handler(host, port):
    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def forward(self):
            global STORAGE_FAULT
            size = int(self.headers.get("Content-Length", "0"))
            if (
                size > 16 * 1024 * 1024
                or not self.path.startswith("/")
                or self.path.startswith("//")
            ):
                self.send_error(400)
                return
            body = self.rfile.read(size) if size else None
            if host == API_HOST and self.path == "/__gateway/storage" and STORAGE_PREFIX:
                value = json.loads(body or b"{}")
                if (
                    self.command != "POST"
                    or set(value) != {"unavailable"}
                    or not isinstance(value["unavailable"], bool)
                ):
                    self.send_error(422)
                    return
                with FAULT_LOCK:
                    STORAGE_FAULT = value["unavailable"]
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if port == 9000 and STORAGE_PREFIX:
                bucket = self.path.split("?", 1)[0].split("/")[1]
                if not bucket.startswith(STORAGE_PREFIX + "-"):
                    self.send_error(403)
                    return
                with FAULT_LOCK:
                    unavailable = STORAGE_FAULT
                if unavailable:
                    self.send_error(503)
                    return
            if self.command == "POST" and self.path == "/__gateway/control" and host == API_HOST:
                value = json.loads(body or b"{}")
                if (
                    set(value) != {"target", "remaining"}
                    or value["target"] != "/api/v1/documents"
                    or value["remaining"] != 1
                ):
                    self.send_error(422)
                    return
                with FAULT_LOCK:
                    FAULT.update(value)
                content = b'{"configured":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            publication = host == API_HOST and self.path.startswith("/api/v1/field-semantics/catalog-publications/")
            connection = http.client.HTTPConnection(host, port, timeout=600 if publication else 150)
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in {"connection", "transfer-encoding"}
            }
            try:
                connection.request(self.command, self.path, body=body, headers=headers)
                response = connection.getresponse()
                content = response.read()
                with FAULT_LOCK:
                    drop = (
                        host == API_HOST
                        and self.command == "POST"
                        and FAULT["remaining"] > 0
                        and self.path == FAULT["target"]
                        and 200 <= response.status < 300
                    )
                    if drop:
                        FAULT["remaining"] -= 1
                if drop:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in {"transfer-encoding", "connection", "content-length"}:
                        self.send_header(key, value)
                self.send_header(
                    "Content-Length",
                    response_length(self.command, response.getheader("Content-Length"), content),
                )
                self.end_headers()
                self.wfile.write(content)
            except (OSError, http.client.HTTPException):
                self.send_error(502, "Isolated target unavailable")
            finally:
                connection.close()

        do_GET = forward
        do_POST = forward
        do_PUT = forward
        do_DELETE = forward
        do_OPTIONS = forward
        do_HEAD = forward

    return Proxy


if __name__ == "__main__":

    def tcp_handler(target_host, target_port):
        class DatabaseProxy(socketserver.BaseRequestHandler):
            def handle(self):
                with socket.create_connection((target_host, target_port), timeout=10) as target:
                    relay_stream(self.request, target)

        return DatabaseProxy

    class DatabaseServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    tcp_targets = database_targets(os.environ)
    for listen, host, target in tcp_targets:
        database = DatabaseServer(("0.0.0.0", listen), tcp_handler(host, target))
        threading.Thread(target=database.serve_forever, daemon=True).start()
    http_targets = [
        (8000, API_HOST, 8000),
        (8080, os.environ.get("BRANCH_AUTH_HOST", "keycloak"), 8080),
        (8070, "stub", 8070),
    ]
    if STORAGE_PREFIX:
        http_targets.append((9000, "invoice-intelligence-object-storage-1", 9000))
    for listen, host, target in http_targets:
        server = ThreadingHTTPServer(("0.0.0.0", listen), handler(host, target))
        threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Event().wait()
