"""The socket layer over a real connection: keep-alive, bodies, malformed requests."""
import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

from src.api import Api
from src.engine import Engine
from src.server import make_server
from src.storage import Journal
from tests.helpers import RESET


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.server = make_server(Api(Engine(Journal(os.path.join(cls.dir, "j.log")))), 0,
                                 "127.0.0.1")
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def call(self, conn, method, path, body=None, headers=None):
        data = None if body is None else json.dumps(body)
        conn.request(method, path, data, headers or {})
        response = conn.getresponse()
        raw = response.read()
        return response, (json.loads(raw) if raw and response.getheader(
            "Content-Type", "").startswith("application/json") else raw)

    def test_keep_alive_serves_many_requests_on_one_connection(self):
        c = self.conn()
        self.assertEqual(self.call(c, "POST", "/_test/reset", RESET)[0].status, 204)
        for _ in range(3):
            response, body = self.call(c, "GET", "/health")
            self.assertEqual((response.status, body), (200, {"status": "ok"}))
        header = {"Authorization": "Bearer FEED", "Idempotency-Key": "kk"}
        response, body = self.call(c, "POST", "/releases",
                                   {"package": "p", "version": "1.0.0", "day": 0}, header)
        self.assertEqual((response.status, body["release"]["ecosystem"]), (201, "plain"))
        again, same = self.call(c, "POST", "/releases",
                                {"package": "p", "version": "1.0.0", "day": 0},
                                {"authorization": "Bearer FEED", "idempotency-key": "kk"})
        self.assertEqual((again.status, same), (201, body))        # header names: any case
        self.assertEqual(self.call(c, "GET", "/nope")[0].status, 404)
        self.assertEqual(self.call(c, "DELETE", "/health")[0].status, 405)

    def test_dashboard_is_html(self):
        response, body = self.call(self.conn(), "GET", "/dashboard")
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/html"))
        self.assertIn(b"dashboard-token", body)

    def test_chunked_body_and_connection_close(self):
        c = self.conn()
        c.putrequest("POST", "/_test/reset")
        c.putheader("Transfer-Encoding", "chunked")
        c.putheader("Connection", "close")
        c.endheaders()
        payload = json.dumps(RESET).encode()
        c.send(b"%x\r\n%s\r\n0\r\n\r\n" % (len(payload), payload))
        response = c.getresponse()
        response.read()
        self.assertEqual(response.status, 204)
        self.assertEqual(response.getheader("Connection"), "close")

    def test_garbage_is_a_400_not_a_crash(self):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"NOT A REQUEST\r\n\r\n")
            self.assertIn(b" 400 ", sock.recv(4096).split(b"\r\n")[0])
        self.assertEqual(self.call(self.conn(), "GET", "/health")[0].status, 200)

    def test_requests_in_pieces_pipelined_and_large(self):
        import socket
        import time
        self.call(self.conn(), "POST", "/_test/reset", RESET)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            raw = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
            for piece in (raw[:7], raw[7:20], raw[20:]):         # one request, three sends
                sock.sendall(piece)
                time.sleep(0.02)
            self.assertIn(b"200 OK", sock.recv(4096))
            sock.sendall(raw * 3)                                  # three at once
            seen = b""
            while seen.count(b'{"status":"ok"}') < 3:
                seen += sock.recv(4096)
        body = json.dumps({"package": "big", "version": "1.0.0", "day": 0, "pad": "x" * (3 << 20)})
        c = self.conn()
        c.request("POST", "/releases", body, {"Authorization": "Bearer FEED",
                                               "Idempotency-Key": "huge"})
        response = c.getresponse()
        self.assertEqual(response.status, 422)                     # unknown field `pad`
        response.read()
        for i in range(400):                                       # a response bigger than a send
            self.call(c, "POST", "/releases", {"package": f"p{i}", "version": "1.0.0", "day": 0},
                      {"Authorization": "Bearer FEED", "Idempotency-Key": f"b{i}"})
        response, document = self.call(c, "GET", "/_test/export")
        self.assertEqual(response.status, 200)
        self.assertGreaterEqual(len(document["journal"]), 400)
        self.assertGreater(len(json.dumps(document)), 100_000)

    # --- chunked bodies and unsupported methods, over a raw socket ------------------------

    def raw_exchange(self, pieces, responses=1, pause=0.03):
        """Send `pieces` one by one on a fresh connection; the `(status, body)` list it answered."""
        import socket
        import time
        self.call(self.conn(), "POST", "/_test/reset", RESET)
        seen, answers = b"", []
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            for piece in pieces:
                sock.sendall(piece)
                time.sleep(pause)
            while len(answers) < responses:
                head, sep, rest = seen.partition(b"\r\n\r\n")
                if sep:
                    length = int(next((line.split(b":")[1] for line in head.split(b"\r\n")
                                       if line.lower().startswith(b"content-length")), b"0"))
                    if pieces[0].startswith(b"HEAD"):
                        length = 0                      # a HEAD answer has no body
                    if len(rest) >= length:
                        answers.append((int(head.split()[1]), rest[:length]))
                        seen = rest[length:]
                        continue
                data = sock.recv(65536)
                if not data:
                    break
                seen += data
        return answers

    @staticmethod
    def chunked_post(key, body, extra=b""):
        head = (b"POST /releases HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer FEED\r\n"
                b"Idempotency-Key: " + key + b"\r\nContent-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n" + extra + b"\r\n")
        half = len(body) // 2
        return head, [body[:half], body[half:]]

    def test_valid_chunked_posts(self):
        body = json.dumps({"package": "chunky", "version": "1.0.0", "day": 0}).encode()
        head, parts = self.chunked_post(b"c1", body)
        plain = b"".join(b"%X\r\n%s\r\n" % (len(part), part) for part in parts)
        self.assertEqual(self.raw_exchange([head + plain + b"0\r\n\r\n"])[0][0], 201)
        # extensions, upper/lower-case hex, trailers
        ext = b"".join(b"%x;name=value\r\n%s\r\n" % (len(part), part) for part in parts)
        head, _ = self.chunked_post(b"c2", body)
        status, reply = self.raw_exchange([head + ext + b"0;done\r\nX-Trailer: 1\r\n\r\n"])[0]
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(reply)["release"]["package"], "chunky")
        # every piece in its own send, even the size line split in two
        head, _ = self.chunked_post(b"c3", body)
        pieces = [head, b"%X" % len(parts[0]), b"\r\n", parts[0], b"\r\n",
                  b"%X\r\n" % len(parts[1]), parts[1], b"\r", b"\n", b"0\r", b"\n\r", b"\n"]
        self.assertEqual(self.raw_exchange(pieces)[0][0], 201)

    def test_chunked_post_then_pipelined_requests(self):
        body = json.dumps({"package": "pipe", "version": "1.0.0", "day": 0}).encode()
        head, parts = self.chunked_post(b"p1", body)
        wire = head + b"".join(b"%X\r\n%s\r\n" % (len(part), part) for part in parts) + b"0\r\n\r\n"
        health = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
        answers = self.raw_exchange([wire + health + wire.replace(b"p1", b"p2").replace(b"1.0.0", b"1.0.1") + health],
                                    responses=4)
        self.assertEqual([status for status, _ in answers], [201, 200, 201, 200])
        answers = self.raw_exchange([wire, health], responses=2)           # replay: same bytes
        self.assertEqual([status for status, _ in answers], [201, 200])

    def test_malformed_chunking_is_a_400_and_does_not_poison_the_server(self):
        body = b'{"package":"bad","version":"1.0.0","day":0}'
        head, _ = self.chunked_post(b"m1", body)
        for wire in (b"zz\r\n" + body + b"\r\n0\r\n\r\n",              # not hex
                     b"%X\r\n%s0\r\n\r\n" % (len(body), body),             # no CRLF after data
                     b"-5\r\nabcde\r\n0\r\n\r\n",
                     b"\r\n\r\n"):
            self.assertEqual(self.raw_exchange([head + wire])[0][0], 400)
        self.assertEqual(self.call(self.conn(), "GET", "/health")[0].status, 200)

    def test_methods_stage_1_never_routed_are_501(self):
        for method in (b"HEAD", b"OPTIONS", b"TRACE", b"FOO"):
            status, _ = self.raw_exchange([method + b" /health HTTP/1.1\r\nHost: x\r\n\r\n"])[0]
            self.assertEqual((method, status), (method, 501))
        for method in (b"PUT", b"PATCH"):
            status, _ = self.raw_exchange([method + b" /health HTTP/1.1\r\nHost: x\r\n\r\n"])[0]
            self.assertEqual((method, status), (method, 405))


if __name__ == "__main__":
    unittest.main()
