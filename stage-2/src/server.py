"""The HTTP socket layer: a threaded stdlib server speaking keep-alive HTTP/1.1."""
from __future__ import annotations

import json
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .api import Api, Page

MAX_BODY = 256 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    """One connection; every method goes through `Api.handle`."""
    protocol_version = "HTTP/1.1"
    server_version = "exposure/1"
    disable_nagle_algorithm = True     # TCP_NODELAY: no 40 ms Nagle/delayed-ACK stalls
    wbufsize = 1 << 16                 # headers and body leave in one write (flushed per request)
    api: Api = None  # set by `make_server`

    def log_message(self, *_args) -> None:  # silence the per-request stderr line
        pass

    def _body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return b"".join(chunks)
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > MAX_BODY:
            raise ValueError("bad Content-Length")
        return self.rfile.read(length) if length else b""

    def _serve(self) -> None:
        try:
            status, document = self.api.handle(self.command, self.path, self.headers,
                                               self._body())
        except Exception:  # pylint: disable=broad-exception-caught
            traceback.print_exc(file=sys.stderr)
            status, document = 500, {"error": {"code": "internal_error",
                                               "message": "internal error"}}
        content_type = "application/json"
        if document is None:
            payload = b""
        elif isinstance(document, Page):
            payload, content_type = document.body, document.content_type
        else:
            payload = json.dumps(document, separators=(",", ":")).encode()
        self.send_response(status)
        if document is not None:
            self.send_header("Content-Type", content_type)
        if isinstance(document, Page):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve


class Server(ThreadingHTTPServer):
    """Many connections, one thread each; sockets are not left half-open on shutdown."""
    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True


def make_server(api: Api, port: int, host: str = "0.0.0.0") -> Server:
    """A server for `api` bound to `host:port`."""
    handler = type("BoundHandler", (Handler,), {"api": api})
    return Server((host, port), handler)
