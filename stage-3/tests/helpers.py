"""In-process harness: drive `Api` over a throw-away journal, no sockets."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api import Api  # noqa: E402
from src.engine import Engine  # noqa: E402
from src.storage import Journal  # noqa: E402

RESET = {
    "teams": [{"team_id": "t1", "token": "T1"}, {"team_id": "t2", "token": "T2"}],
    "deployments": [
        {"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0]},
        {"deployment_id": "d2", "team_id": "t2", "criticality": 5, "windows": [0, 3]},
        {"deployment_id": "d3", "team_id": "t1", "criticality": 1, "windows": [0, 1, 2, 3, 4, 5, 6]},
    ],
    "feed_token": "FEED", "scanner_token": "SCAN", "ops_token": "OPS",
}


class Case(unittest.TestCase):
    """A fresh service per test; `restart()` rebuilds it from the same journal file."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "j.sqlite3")
        self.boot()
        self.counter = 0
        self.assertEqual(self.http("POST", "/_test/reset", body=RESET)[0], 204)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def boot(self):
        self.engine = Engine(Journal(self.path))
        self.api = Api(self.engine)

    def restart(self):
        """Wait for the writer to drain (what a response already guarantees), then reopen."""
        self.engine.journal.wait(self.engine.journal.issued)
        self.boot()

    def http(self, method, path, token=None, body=None, key=None, raw=None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if key:
            headers["Idempotency-Key"] = key
        data = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
        status, document = self.api.handle(method, path, headers, data)
        return status, document

    def post(self, token, path, body, key=None):
        self.counter += 1
        return self.http("POST", path, token, body, key or f"k{self.counter}")

    def release(self, version, day=0, package="libz"):
        return self.post("FEED", "/releases", {"package": package, "version": version, "day": day})

    def advise(self, advisory_id="A1", day=0, **changes):
        body = {"advisory_id": advisory_id, "package": "libz",
                "ranges": [{"introduced": "1.0.0", "fixed": "1.1.0"}],
                "severity": 50, "likelihood": 100, "day": day, **changes}
        return self.post("FEED", "/advisories", body)

    def scan(self, deployment_id, day=0, **running):
        packages = [{"package": p, "version": v} for p, v in sorted(running.items())]
        return self.post("SCAN", f"/deployments/{deployment_id}/scans",
                         {"day": day, "packages": packages})

    def plan(self, day=0, slots=1):
        return self.post("OPS", "/plans", {"day": day, "slots": slots})
