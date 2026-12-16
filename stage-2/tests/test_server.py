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


if __name__ == "__main__":
    unittest.main()
