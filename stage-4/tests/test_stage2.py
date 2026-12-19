"""Stage-2 rules: ecosystems and their version orders, slots, yanks, freezes, the dashboard
document, and taking over a stage-1 export."""
import json
import os
import subprocess
import sys
import unittest

from src.versions import parse_version
from tests.helpers import RESET, Case

OLDER_NEWER = {
    "plain": [("1.9.0", "1.10.0"), ("0.0.9", "0.1.0")],
    "wren": [("1.0.0-alpha", "1.0.0-alpha.1"), ("1.0.0-alpha.beta", "1.0.0-alpha.1"),
             ("1.0.0-alpha.beta", "1.0.0-beta"), ("1.0.0-beta.11", "1.0.0-rc.1"),
             ("1.0.0-rc.1", "1.0.0"), ("1.0.0-rc.1", "1.0.0-1"), ("1.0.0-9", "1.0.0-10"),
             ("1.0.0-Z", "1.0.0-a"), ("1.2.3", "1.10.0")],
    "heron": [("1.0.dev1", "1.0a1"), ("1.0a1", "1.0b1"), ("1.0b2", "1.0rc1"),
              ("1.0rc1", "1.0"), ("1.0", "1.0.post1"), ("1.0.post1", "1.0.1"),
              ("9.0", "1!0.1"), ("2.0", "2.0.0.1"), ("1.0.post2", "1.0.post10")],
    "crane": [("1.0~rc1-1", "1.0-1"), ("1.0-1", "1.0-2"), ("1.0", "1.0a"), ("1.0a", "1.0."),
              ("1.0.", "1.0+"), ("1.2", "1.10"), ("1.0", "1.0.0"), ("1:9", "2:0"),
              ("1.0-9", "1.0-10"), ("1.0~", "1.0")],
}
SAME = {
    "plain": [], "wren": [("1.4.0+a", "1.4.0+b"), ("1.4.0-rc.1+x", "1.4.0-rc.1")],
    "heron": [("2.0", "2.0.0"), ("0!2.0", "2.0"), ("1.0rc1", "1.0.0rc1")],
    "crane": [("1.02", "1.2"), ("1.2", "1.2-0"), ("0:1.2", "1.2-00")],
}
INVALID = {
    "plain": ["1.0", "1.0.0.0", "01.0.0", "1.0.0-rc", "", "1.0.x", "1.0.1000000000", "v1.0.0"],
    "wren": ["1.0", "1.0.0-", "1.0.0-01", "1.0.0-a..b", "1.0.0+", "1.0.0-rc_1", "1.0.01"],
    "heron": ["", "1.0.0.0.0.0", "1.0.post", "1.0rc", "1.0.rc1", "1.0a1b2", "!1.0", "01.0"],
    "crane": ["", "a1", "1.0-", "1.0-a-b", "01:1.0", "1.0000000000", "1:", ":1.0", "1.0_1"],
}


class Orders(unittest.TestCase):
    def test_each_ecosystem_orders_its_versions(self):
        for ecosystem, pairs in OLDER_NEWER.items():
            for older, newer in pairs:
                a, b = parse_version(ecosystem, older), parse_version(ecosystem, newer)
                self.assertIsNotNone(a, (ecosystem, older))
                self.assertIsNotNone(b, (ecosystem, newer))
                self.assertLess(a, b, (ecosystem, older, newer))

    def test_two_spellings_of_one_version_are_equal(self):
        for ecosystem, pairs in SAME.items():
            for a, b in pairs:
                self.assertEqual(parse_version(ecosystem, a), parse_version(ecosystem, b),
                                 (ecosystem, a, b))

    def test_invalid_text_is_not_a_version(self):
        for ecosystem, texts in INVALID.items():
            for text in texts:
                self.assertIsNone(parse_version(ecosystem, text), (ecosystem, text))
        self.assertIsNone(parse_version("heron", "1." + "0." * 40 + "1"))
        self.assertIsNone(parse_version("crane", "1" + "a" * 64))
        self.assertIsNone(parse_version("pip", "1.0.0"))


class Ecosystems(Case):
    def rel(self, eco, package, version, day=0):
        return self.post("FEED", "/releases", {"ecosystem": eco, "package": package,
                                               "version": version, "day": day})

    def scan_eco(self, deployment, *running, day=0):
        packages = [{"ecosystem": e, "package": p, "version": v} for e, p, v in running]
        return self.post("SCAN", f"/deployments/{deployment}/scans",
                         {"day": day, "packages": packages})

    def test_a_package_is_its_ecosystem_and_name(self):
        self.assertEqual(self.rel("wren", "libz", "1.0.0")[0], 201)
        self.assertEqual(self.release("1.0.0")[1]["release"]["ecosystem"], "plain")
        self.assertEqual(self.rel("wren", "libz", "1.0.0")[1]["error"]["code"], "already_released")
        self.assertEqual(self.rel("pip", "libz", "1.0.0")[0], 422)
        self.assertEqual(self.rel(None, "libz", "1.0.1")[0], 422)
        self.assertEqual(self.rel("heron", "libz", "1.0.0.0.0.0")[0], 422)
        status, got = self.scan_eco("d1", ("wren", "libz", "1.0.0"), ("plain", "libz", "1.0.0"))
        self.assertEqual(status, 200)
        self.assertEqual([(p["ecosystem"], p["package"]) for p in got["deployment"]["packages"]],
                         [("plain", "libz"), ("wren", "libz")])
        self.assertEqual(self.scan_eco("d1", ("wren", "libz", "1.0.0"),
                                       ("wren", "libz", "1.0.0"))[0], 422)

    def test_one_version_written_two_ways(self):
        self.rel("heron", "libz", "2.0")
        self.assertEqual(self.rel("heron", "libz", "2.0.0")[1]["error"]["code"], "already_released")
        status, got = self.scan_eco("d1", ("heron", "libz", "2.0.0"))
        self.assertEqual(status, 200)
        self.assertEqual(got["deployment"]["packages"][0]["version"], "2.0.0")
        self.post("FEED", "/advisories", {"advisory_id": "A1", "ecosystem": "heron",
                                          "package": "libz", "severity": 50, "likelihood": 1,
                                          "ranges": [{"introduced": "2", "fixed": None}],
                                          "day": 0})
        got = self.http("GET", "/exposures?ecosystem=heron", "OPS")[1]["exposures"]
        self.assertEqual([(e["version"], e["ecosystem"]) for e in got], [("2.0.0", "heron")])
        self.assertEqual(self.http("GET", "/exposures?ecosystem=plain", "OPS")[1]["exposures"], [])
        self.assertEqual(self.http("GET", "/exposures?ecosystem=pip", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/exposures?ecosystem=", "OPS")[0], 422)

    def test_a_range_must_be_ordered_in_its_ecosystem(self):
        body = {"advisory_id": "A1", "ecosystem": "heron", "package": "libz", "severity": 5,
                "likelihood": 1, "day": 0}
        for introduced, fixed in (("1.0", "1.0.0"), ("2", "1"), ("1.0rc1", "1.0.dev1")):
            ranges = [{"introduced": introduced, "fixed": fixed}]
            self.assertEqual(self.post("FEED", "/advisories", {**body, "ranges": ranges})[0], 422)
        ranges = [{"introduced": "1.0.dev1", "fixed": "1.0rc1"}]
        self.assertEqual(self.post("FEED", "/advisories", {**body, "ranges": ranges})[0], 201)

    def test_upgrades_to_one_version_share_a_slot(self):
        for v in ("1.0-1", "1.0-2"):
            self.rel("crane", "libq", v)
        self.post("FEED", "/advisories", {"advisory_id": "A1", "ecosystem": "crane",
                                          "package": "libq", "severity": 50, "likelihood": 10,
                                          "ranges": [{"introduced": None, "fixed": "1.0-2"}],
                                          "day": 0})
        for d in ("d1", "d2", "d3"):
            self.scan_eco(d, ("crane", "libq", "1.0-1"))
        status, got = self.plan(day=0, slots=1)
        self.assertEqual(status, 201)
        upgrades = got["plan"]["upgrades"]
        self.assertEqual(sorted(u["deployment_id"] for u in upgrades), ["d1", "d2", "d3"])
        self.assertEqual({(u["ecosystem"], u["package"], u["version"]) for u in upgrades},
                         {("crane", "libq", "1.0-2")})

    def test_plain_upgrades_take_a_slot_each(self):
        for v in ("1.0.0", "1.1.0"):
            self.release(v)
        self.advise()
        for d in ("d1", "d2", "d3"):
            self.scan(d, libz="1.0.0")
        self.assertEqual(len(self.plan(day=0, slots=2)[1]["plan"]["upgrades"]), 2)

    def test_yanked_releases_are_never_targets(self):
        for v in ("1.0.0", "1.1.0", "1.2.0"):
            self.rel("wren", "libz", v)
        self.post("FEED", "/advisories", {"advisory_id": "A1", "ecosystem": "wren",
                                          "package": "libz", "severity": 50, "likelihood": 10,
                                          "ranges": [{"introduced": None, "fixed": "1.1.0"}],
                                          "day": 0})
        self.scan_eco("d3", ("wren", "libz", "1.0.0"))
        status, got = self.post("FEED", "/yanks", {"ecosystem": "wren", "package": "libz",
                                                   "version": "1.1.0+b", "day": 0})
        self.assertEqual((status, got), (200, {"yank": {"ecosystem": "wren", "package": "libz",
                                                        "version": "1.1.0", "day": 0}}))
        again = self.post("FEED", "/yanks", {"ecosystem": "wren", "package": "libz",
                                             "version": "1.1.0", "day": 0})
        self.assertEqual((again[0], again[1]["error"]["code"]), (409, "already_yanked"))
        unknown = self.post("FEED", "/yanks", {"package": "libz", "version": "1.1.0", "day": 0})
        self.assertEqual((unknown[0], unknown[1]["error"]["code"]), (409, "unknown_release"))
        self.assertEqual(self.post("SCAN", "/yanks", {"package": "x", "version": "1.0.0",
                                                      "day": 0})[0], 403)
        upgrades = self.plan(day=0, slots=3)[1]["plan"]["upgrades"]
        self.assertEqual([(u["deployment_id"], u["version"]) for u in upgrades], [("d3", "1.2.0")])
        self.assertEqual(self.scan_eco("d1", ("wren", "libz", "1.1.0"))[0], 200)   # still scannable

    def test_a_frozen_deployment_gets_no_upgrade(self):
        for v in ("1.0.0", "1.1.0"):
            self.release(v)
        self.advise()
        self.scan("d3", libz="1.0.0")
        body = {"deployment_id": "d3", "from": 1, "until": 2, "day": 0}
        self.assertEqual(self.post("T1", "/freezes", body)[1], {"freeze": body})
        self.assertEqual(self.post("T2", "/freezes", body)[1]["error"]["code"], "not_found")
        self.assertEqual(self.post("OPS", "/freezes", {**body, "deployment_id": "zz"})[0], 404)
        self.assertEqual(self.post("FEED", "/freezes", body)[0], 403)
        self.assertEqual(self.post("OPS", "/freezes", {**body, "from": 0, "day": 1})[0], 422)
        self.assertEqual(self.post("OPS", "/freezes", {**body, "until": 0})[0], 422)
        self.assertEqual(len(self.plan(day=1, slots=5)[1]["plan"]["upgrades"]), 0)
        self.assertEqual(len(self.plan(day=3, slots=5)[1]["plan"]["upgrades"]), 1)

    def test_stage_two_state_survives_a_restart(self):
        self.rel("heron", "libz", "2.0")
        self.post("FEED", "/yanks", {"ecosystem": "heron", "package": "libz", "version": "2.0.0",
                                     "day": 0})
        answer = self.post("T1", "/freezes", {"deployment_id": "d1", "from": 0, "until": 3, "day": 0},
                           key="fk")
        self.restart()
        again = self.http("POST", "/freezes", "T1",
                          {"deployment_id": "d1", "from": 0, "until": 3, "day": 0}, "fk")
        self.assertEqual(again, answer)
        self.assertEqual(self.post("FEED", "/yanks", {"ecosystem": "heron", "package": "libz",
                                                      "version": "2", "day": 0})[0], 409)


class Dashboard(Case):
    def test_the_page_is_self_contained(self):
        status, page = self.http("GET", "/dashboard")
        self.assertEqual(status, 200)
        html = page.body.decode()
        for testid in ("dashboard-token", "dashboard-open", "dashboard-refresh", "summary-day",
                       "summary-open-exposures", "summary-overdue", "summary-exploited-open",
                       "summary-risk", "exposures-ecosystem", 'data-testid="exposures"'):
            self.assertIn(testid, html)
        for external in ("http://", "https://", "//cdn", "@import"):
            self.assertNotIn(external, html)

    def test_data_is_ok_only_for_the_ops_token(self):
        self.assertFalse(self.http("GET", "/dashboard/data", "nope")[1]["ok"])
        self.assertEqual(self.http("GET", "/dashboard/data", "T1")[1]["reason"], "forbidden")
        self.release("1.0.0")
        self.release("1.1.0")
        self.advise()
        self.scan("d1", libz="1.0.0")
        got = self.http("GET", "/dashboard/data", "OPS")[1]
        self.assertTrue(got["ok"])
        self.assertEqual(got["summary"]["open_exposures"], 1)
        self.assertEqual(got["exposures"], self.http("GET", "/exposures", "OPS")[1]["exposures"])
        self.assertEqual(self.http("GET", "/dashboard/data?ecosystem=wren", "OPS")[1]["exposures"], [])


STAGE1 = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                      "stage-1")
EXPORT_SCRIPT = r'''
import json, os, sys, tempfile
sys.path.insert(0, os.getcwd())
from src.api import Api
from src.engine import Engine
from src.storage import Journal
reset = json.loads(sys.argv[1])
api = Api(Engine(Journal(os.path.join(tempfile.mkdtemp(), "j.log"))))
n = [0]
def call(method, path, token=None, body=None):
    n[0] += 1
    headers = {"Authorization": "Bearer " + token, "Idempotency-Key": "k%d" % n[0]} if token else {}
    return api.handle(method, path, headers, json.dumps(body).encode() if body is not None else b"")
assert call("POST", "/_test/reset", None, reset)[0] == 204
for v in ("1.0.0", "1.1.0", "1.2.0"):
    call("POST", "/releases", "FEED", {"package": "libz", "version": v, "day": 0})
call("POST", "/advisories", "FEED", {"advisory_id": "A1", "package": "libz", "severity": 50,
     "likelihood": 100, "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}], "day": 0})
call("POST", "/deployments/d1/scans", "SCAN", {"day": 1, "packages": [{"package": "libz", "version": "1.0.0"}]})
call("POST", "/deployments/d2/scans", "SCAN", {"day": 1, "packages": [{"package": "libz", "version": "1.1.0"}]})
print(json.dumps({"export": call("GET", "/_test/export")[1], "plan": call("POST", "/plans", "OPS", {"day": 2, "slots": 1})}))
'''


@unittest.skipUnless(os.path.isdir(STAGE1), "needs the frozen stage-1 folder next to this one")
class Upgrade(Case):
    def make_export(self):
        out = subprocess.run([sys.executable, "-I", "-c", EXPORT_SCRIPT, json.dumps(RESET)],
                             cwd=STAGE1, capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_a_stage_one_export_continues_here(self):
        made = self.make_export()
        self.counter = 100            # the export already used keys k1..k8
        document = made["export"]
        self.assertEqual(document["version"], 1)
        self.assertEqual(self.http("POST", "/_test/import", body=document)[0], 204)
        first_plan = made["plan"]
        # a response completed before the export is repeated exactly as it was
        self.assertEqual(self.http("POST", "/plans", "OPS", {"day": 2, "slots": 1}, "k%d" % 7),
                         tuple(first_plan))
        got = self.http("GET", "/deployments/d1", "OPS")[1]["deployment"]
        self.assertEqual(got["packages"], [{"ecosystem": "plain", "package": "libz",
                                            "version": "1.0.0"}])
        listed = self.http("GET", "/exposures", "OPS")[1]["exposures"]
        self.assertEqual([(e["deployment_id"], e["ecosystem"], e["opened_day"]) for e in listed],
                         [("d1", "plain", 1), ("d2", "plain", 1)][:len(listed)])
        self.assertEqual(self.plan(day=2, slots=1)[1]["error"]["code"], "already_planned")
        self.assertEqual(self.release("1.3.0", day=3)[0], 201)
        # and our own export imports again, keeping the first responses of the stage-1 service
        again = self.http("GET", "/_test/export")[1]
        self.assertEqual(again["version"], 4)
        self.assertEqual(self.http("POST", "/_test/import", body=again)[0], 204)
        self.assertEqual(self.http("POST", "/plans", "OPS", {"day": 2, "slots": 1}, "k%d" % 7),
                         tuple(first_plan))
        self.restart()
        self.assertEqual(self.http("POST", "/plans", "OPS", {"day": 2, "slots": 1}, "k%d" % 7),
                         tuple(first_plan))

    def test_a_damaged_stage_one_export_changes_nothing(self):
        document = self.make_export()["export"]
        self.release("9.9.9")
        document["journal"][0]["request"]["package"] = "other"
        self.assertEqual(self.http("POST", "/_test/import", body=document)[0], 422)
        self.assertEqual(self.release("9.9.9")[1]["error"]["code"], "already_released")


if __name__ == "__main__":
    unittest.main()
