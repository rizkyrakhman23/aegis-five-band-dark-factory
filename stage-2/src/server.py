"""The HTTP socket layer: one event-loop thread speaking keep-alive HTTP/1.1.

Why one thread: the state work of a request is a fraction of a millisecond and every mutation
holds the engine lock anyway, so a thread per connection only adds interpreter-lock hand-offs
and wake-ups (50 requests in flight cost 50 of each). One `selectors` loop reads every ready
connection, runs `Api.handle` for each complete request and writes the responses; a burst of 50
is 50 short, back-to-back requests. The only blocking calls inside the loop are the journal
write (a few microseconds, before the response is sent, which is what makes the answers
durable) and a plan's computation (budgeted by the policy).

A request is a request line, a dictionary of lower-cased headers and a body (a `Content-Length`
or a chunked one); a response is one `send`. Everything else (routing, auth, errors) is
`Api.handle`. Partial reads and partial writes are kept per connection, so a slow client never
holds the others up.
"""
from __future__ import annotations

import json
import selectors
import socket
import sys
import traceback
from http import HTTPStatus

from .api import Api, Page

MAX_BODY = 256 * 1024 * 1024
MAX_HEAD = 64 * 1024            # request line and headers together
READ_SIZE = 256 * 1024
COMPACT = json.JSONEncoder(separators=(",", ":")).encode    # built once, not per response
ROUTED_METHODS = frozenset(("GET", "POST", "PUT", "PATCH", "DELETE"))   # as in Stage 1
REASONS = {status.value: status.phrase for status in HTTPStatus}


class Headers(dict):
    """Request headers with case-insensitive `get` (the first occurrence of a name wins)."""

    def get(self, name, default=None):
        return dict.get(self, name.lower(), default)


class BadRequest(Exception):
    """A request that cannot be parsed; answered `400` and the connection closed."""


def parse_head(block: bytes):
    """`(method, target, version, headers)` from the bytes before the blank line."""
    lines = block.decode("latin-1").replace("\r\n", "\n").split("\n")
    parts = lines[0].split()
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise BadRequest("malformed request line")
    headers = Headers()
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon:
            raise BadRequest("malformed header")
        headers.setdefault(name.strip().lower(), value.strip())
    return parts[0], parts[1], parts[2], headers


def chunked_body(buf: bytearray, start: int):
    """`(body, end)` of a complete chunked body that starts at `start`, or None if more input
    is needed. Chunk extensions and trailers are accepted and ignored; framing that is not
    `<hex size>[;ext] CRLF <data> CRLF` raises `BadRequest`."""
    chunks, at = [], start
    while True:
        eol = buf.find(b"\n", at)
        if eol < 0:
            if len(buf) - at > MAX_HEAD:
                raise BadRequest("bad chunk size")
            return None
        field = bytes(buf[at:eol]).split(b";")[0].strip()
        if not field or len(field) > 16 or any(c not in b"0123456789abcdefABCDEF" for c in field):
            raise BadRequest("bad chunk size")
        size = int(field, 16)
        if size > MAX_BODY:
            raise BadRequest("chunk too large")
        at = eol + 1
        if size == 0:                       # trailers end at a blank line
            while True:
                eol = buf.find(b"\n", at)
                if eol < 0:
                    return None
                line = bytes(buf[at:eol]).strip()
                at = eol + 1
                if not line:
                    return b"".join(chunks), at
        if len(buf) < at + size + 2:
            return None
        chunks.append(bytes(buf[at:at + size]))
        at += size
        if buf[at:at + 2] == b"\r\n":
            at += 2
        elif buf[at:at + 1] == b"\n":
            at += 1
        else:
            raise BadRequest("bad chunk framing")


def render(status: int, document, keep: bool, method: str) -> bytes:
    """The bytes of one response."""
    content_type = "application/json"
    if document is None:
        payload = b""
    elif isinstance(document, Page):
        payload, content_type = document.body, document.content_type
    else:
        payload = COMPACT(document).encode()
    lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Unknown')}"]
    if document is not None:
        lines.append(f"Content-Type: {content_type}")
    if isinstance(document, Page):
        lines.append("Cache-Control: no-store")
        lines.append("X-Content-Type-Options: nosniff")
    lines.append(f"Content-Length: {len(payload)}")
    if not keep:
        lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return head if method == "HEAD" or not payload else head + payload


class Connection:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """One client: what it has sent that is not yet a whole request, and what is left to send."""

    __slots__ = ("sock", "inbuf", "out", "head", "body_at", "close_after", "continued",
                 "writing")

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.inbuf = bytearray()
        self.out = b""
        self.head = None          # (method, target, version, headers) once its block has arrived
        self.body_at = 0          # where that request's body starts in `inbuf`
        self.close_after = False
        self.continued = False
        self.writing = False      # registered for writability: a response is part-sent


class Server:  # pylint: disable=too-many-instance-attributes
    """The event loop. `serve_forever`, `shutdown`, `server_close` and `server_address` follow
    the `socketserver` names so callers need not care."""

    def __init__(self, address, api: Api):
        self.api = api
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(address)
        self.listener.listen(1024)
        self.listener.setblocking(False)
        self.server_address = self.listener.getsockname()
        self.sel = selectors.DefaultSelector()
        self.sel.register(self.listener, selectors.EVENT_READ, None)
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self.sel.register(self._wake_r, selectors.EVENT_READ, "wake")
        self._stopping = False

    # --- lifecycle -------------------------------------------------------------------------

    def serve_forever(self) -> None:
        """Run until `shutdown`."""
        while not self._stopping:
            for key, events in self.sel.select(1.0):
                if key.data is None:
                    self._accept()
                elif key.data == "wake":
                    try:
                        self._wake_r.recv(64)
                    except OSError:
                        pass
                else:
                    self._service(key.data, events)

    def shutdown(self) -> None:
        """Stop `serve_forever` (called from another thread)."""
        self._stopping = True
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass

    def server_close(self) -> None:
        """Close the listener and every connection."""
        for key in list(self.sel.get_map().values()):
            try:
                key.fileobj.close()
            except OSError:
                pass
        self.sel.close()
        self._wake_w.close()

    # --- connections -----------------------------------------------------------------------

    def _accept(self) -> None:
        for _ in range(256):
            try:
                sock, _address = self.listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sel.register(sock, selectors.EVENT_READ, Connection(sock))

    def _drop(self, conn: Connection) -> None:
        try:
            self.sel.unregister(conn.sock)
        except (KeyError, ValueError):
            pass
        try:
            conn.sock.close()
        except OSError:
            pass

    def _service(self, conn: Connection, events: int) -> None:
        if events & selectors.EVENT_WRITE and conn.out and not self._flush(conn):
            return
        if events & selectors.EVENT_READ and not conn.out:
            try:
                data = conn.sock.recv(READ_SIZE)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self._drop(conn)
                return
            if not data:
                self._drop(conn)
                return
            conn.inbuf += data
            self._requests(conn)

    def _flush(self, conn: Connection, resume: bool = True) -> bool:
        """Send what is waiting; False when the connection was dropped. Once everything is out,
        `resume` serves the requests that arrived meanwhile (the caller of a `_reply` loops
        over them itself)."""
        try:
            sent = conn.sock.send(conn.out)
        except (BlockingIOError, InterruptedError):
            return True
        except OSError:
            self._drop(conn)
            return False
        conn.out = conn.out[sent:]
        if conn.out:
            if not conn.writing:
                conn.writing = True
                self.sel.modify(conn.sock, selectors.EVENT_WRITE, conn)
            return True
        if conn.close_after:
            self._drop(conn)
            return False
        if conn.writing:
            conn.writing = False
            self.sel.modify(conn.sock, selectors.EVENT_READ, conn)
        if resume and conn.inbuf:            # a pipelined request was waiting
            self._requests(conn)
        return True

    def _requests(self, conn: Connection) -> None:
        """Serve every whole request in the connection's buffer, in order."""
        while not conn.out:
            try:
                request = self._next(conn)
            except BadRequest as error:
                self._reply(conn, render(400, {"error": {"code": "bad_request",
                                                        "message": str(error)}}, False, "GET"),
                            True)
                return
            if request is None:
                return
            method, target, version, headers, raw = request
            connection = headers.get("connection", "").lower()
            keep = "close" not in connection if version == "HTTP/1.1" \
                else "keep-alive" in connection
            if method not in ROUTED_METHODS:         # Stage 1 answered these 501 and hung up
                self._reply(conn, render(501, {"error": {
                    "code": "not_implemented", "message": f"{method} is not supported"}},
                    False, method), True)
                return
            try:
                status, document = self.api.handle(method, target, headers, raw)
            except Exception:  # pylint: disable=broad-exception-caught
                traceback.print_exc(file=sys.stderr)
                status, document = 500, {"error": {"code": "internal_error",
                                                   "message": "internal error"}}
            self._reply(conn, render(status, document, keep, method), not keep)
            if conn.sock.fileno() < 0:
                return

    def _next(self, conn: Connection):
        """The next whole request in the buffer as `(method, target, version, headers, body)`,
        consumed from it, or None when more input is needed."""
        buf = conn.inbuf
        if conn.head is None:
            while buf[:2] == b"\r\n" or buf[:1] == b"\n":    # blank lines between requests
                del buf[:2 if buf[:2] == b"\r\n" else 1]
            end = buf.find(b"\r\n\r\n")
            skip = 4
            alt = buf.find(b"\n\n")
            if end < 0 or (0 <= alt < end):
                end, skip = alt, 2
            if end < 0:
                if len(buf) > MAX_HEAD:
                    raise BadRequest("request head too large")
                return None
            conn.head = parse_head(bytes(buf[:end]))
            conn.body_at = end + skip
        method, target, version, headers = conn.head
        if headers.get("expect", "").lower() == "100-continue" and not conn.continued:
            conn.continued = True
            try:
                conn.sock.send(b"HTTP/1.1 100 Continue\r\n\r\n")
            except OSError:
                pass
        if "chunked" in headers.get("transfer-encoding", "").lower():
            found = chunked_body(buf, conn.body_at)
            if found is None:
                return None
            body, end = found
        else:
            try:
                length = int(headers.get("content-length") or 0)
            except ValueError:
                raise BadRequest("bad Content-Length") from None
            if length < 0 or length > MAX_BODY:
                raise BadRequest("bad Content-Length")
            end = conn.body_at + length
            if len(buf) < end:
                return None
            body = bytes(buf[conn.body_at:end])
        del buf[:end]
        conn.head, conn.continued = None, False
        return method, target, version, headers, body

    def _reply(self, conn: Connection, data: bytes, close: bool) -> None:
        conn.close_after = close
        conn.out = memoryview(data)
        self._flush(conn, resume=False)


def make_server(api: Api, port: int, host: str = "0.0.0.0") -> Server:
    """A server for `api` bound to `host:port`."""
    return Server((host, port), api)
