"""Stage-4 rules: amendments, withdrawals, late exploit flags, late scans, `known`, accepted
risk, and taking over a stage-3 export."""
import hashlib

from src.engine import canonical
from tests.helpers import Case


class Stage4(Case):
    def libz(self, severity=50):
        """libz 1.0.0 / 1.1.0 / 1.2.0; A1 covers below 1.1.0; d3 runs 1.0.0 since day 0."""
        for version in ("1.0.0", "1.1.0", "1.2.0"):
            self.release(version)
        self.advise(severity=severity, ranges=[{"introduced": None, "fixed": "1.1.0"}])
        self.assertEqual(self.scan("d3", 0, libz="1.0.0")[0], 200)

    def listed(self, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        status, got = self.http("GET", "/exposures" + ("?" + query if query else ""), "OPS")
        self.assertEqual(status, 200, got)
        return got["exposures"]

    def summary(self, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return self.http("GET", "/summary" + ("?" + query if query else ""), "OPS")

    def ids(self, rows):
        return [(r["deployment_id"], r["opened_day"]) for r in rows]

    # --- amendments and withdrawals ---------------------------------------------------------

    def test_an_amendment_changes_ranges_and_severity(self):
        self.libz()
        self.scan("d1", 2, libz="1.1.0")
        status, got = self.post("FEED", "/advisories/A1/amendments",
                                {"day": 3, "ranges": [{"introduced": None, "fixed": "1.2.0"}]})
        self.assertEqual(status, 200)
        self.assertEqual((got["advisory"]["amended_day"], got["advisory"]["withdrawn_day"]),
                         (3, None))
        self.assertEqual(self.ids(self.listed()), [("d1", 3), ("d3", 0)])
        self.assertEqual(self.ids(self.listed(as_of=2)), [("d3", 0)])
        status, got = self.post("FEED", "/advisories/A1/amendments", {"day": 4, "severity": 95})
        self.assertEqual(got["advisory"]["severity"], 95)
        self.assertEqual([r["fix_by"] for r in self.listed()], [10, 7])   # +7 on severity 95
        self.assertEqual([r["fix_by"] for r in self.listed(as_of=3)], [93, 90])
        self.post("FEED", "/advisories/A1/amendments",
                  {"day": 5, "ranges": [{"introduced": None, "fixed": "1.1.0"}]})
        self.assertEqual(self.ids(self.listed()), [("d3", 0)])

    def test_amendment_validation(self):
        self.libz()
        for body in ({"day": 3}, {"day": 3, "severity": 101}, {"day": 3, "ranges": []},
                     {"day": 3, "severity": 5, "x": 1},
                     {"day": 3, "ranges": [{"introduced": "1.0", "fixed": None}]}):
            self.assertEqual(self.post("FEED", "/advisories/A1/amendments", body)[0], 422, body)
        self.assertEqual(self.post("FEED", "/advisories/NOPE/amendments",
                                   {"day": 3, "severity": 5})[0], 404)
        self.assertEqual(self.post("SCAN", "/advisories/A1/amendments",
                                   {"day": 3, "severity": 5})[0], 403)
        self.assertEqual(self.advisory_view("A1")["amended_day"], None)

    def advisory_view(self, advisory_id):
        return self.http("GET", f"/advisories/{advisory_id}", "OPS")[1]["advisory"]

    def test_a_withdrawal_closes_everything_and_locks_the_advisory(self):
        self.libz()
        status, got = self.post("FEED", "/advisories/A1/withdrawal", {"day": 4})
        self.assertEqual((status, got["advisory"]["withdrawn_day"]), (200, 4))
        self.assertEqual(self.listed(), [])
        self.assertEqual(len(self.listed(as_of=3)), 1)
        for path, body in (("withdrawal", {"day": 5}), ("amendments", {"day": 5, "severity": 3}),
                           ("exploited", {"day": 5})):
            status, got = self.post("FEED", f"/advisories/A1/{path}", body)
            self.assertEqual((status, got["error"]["code"]), (409, "withdrawn"), path)
        self.assertEqual(self.post("FEED", "/advisories/A1/withdrawal", {"day": 3})[0], 409)
        self.scan("d1", 6, libz="1.0.0")                  # a new scan: nothing is exposed
        self.assertEqual(self.listed(), [])
        self.restart()
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.advisory_view("A1")["withdrawn_day"], 4)

    # --- exploits found late ----------------------------------------------------------------

    def test_exploited_since(self):
        self.libz()
        for since in (-1, 6, "3", True, 1.5):
            self.assertEqual(self.post("FEED", "/advisories/A1/exploited",
                                       {"day": 5, "since": since})[0], 422, since)
        self.advise("A2", day=4)
        self.release("1.3.0", day=5)
        status, got = self.post("FEED", "/advisories/A2/exploited", {"day": 5, "since": 3})
        self.assertEqual((status, got["error"]["code"]), (409, "before_publication"))
        status, got = self.post("FEED", "/advisories/A1/exploited", {"day": 5, "since": 2})
        self.assertEqual((status, got["advisory"]["exploited_day"]), (200, 2))
        self.assertTrue(self.listed(as_of=2)[0]["exploited"])
        self.assertFalse(self.listed(as_of=1)[0]["exploited"])

    # --- late scans ---------------------------------------------------------------------------

    def test_a_late_scan_rewrites_the_days_it_covers(self):
        self.libz()
        self.release("1.3.0", day=20)
        self.assertEqual(self.scan("d1", 6, libz="1.0.0")[0], 200)
        self.assertEqual(self.scan("d2", 5, libz="1.0.0")[0], 409)       # 15 below 20
        rows = self.listed(deployment_id="d1")
        self.assertEqual((rows[0]["opened_day"], rows[0]["fix_by"]), (6, 96))
        self.assertEqual([r["deployment_id"] for r in self.listed(as_of=6)], ["d1", "d3"])
        self.assertEqual([r["deployment_id"] for r in self.listed(as_of=5)], ["d3"])
        status, got = self.http("GET", "/deployments/d1", "OPS")
        self.assertEqual(got["deployment"]["last_scan_day"], 6)
        self.restart()
        self.assertEqual([r["deployment_id"] for r in self.listed(as_of=6)], ["d1", "d3"])

    def test_a_late_scan_only_runs_until_the_next_scan(self):
        self.libz()
        self.scan("d1", 10, libz="1.2.0")
        self.release("1.3.0", day=12)
        self.assertEqual(self.scan("d1", 4, libz="1.0.0")[0], 200)
        self.assertEqual(self.http("GET", "/deployments/d1", "OPS")[1]["deployment"]["packages"],
                         [{"ecosystem": "plain", "package": "libz", "version": "1.2.0"}])
        self.assertEqual(self.http("GET", "/deployments/d1", "OPS")[1]["deployment"]["last_scan_day"], 10)
        rows = self.listed(deployment_id="d1", as_of=9)
        self.assertEqual((rows[0]["opened_day"], rows[0]["version"]), (4, "1.0.0"))
        self.assertEqual(self.listed(deployment_id="d1", as_of=10), [])
        self.assertEqual(self.listed(deployment_id="d1"), [])

    def test_a_late_scan_before_an_amendment_meets_it(self):
        self.libz()
        self.post("FEED", "/advisories/A1/amendments", {"day": 8, "severity": 95})
        self.scan("d1", 12, libz="1.2.0")
        self.scan("d1", 3, libz="1.0.0")                  # exposed from 3, until the day-12 scan
        row = self.listed(deployment_id="d1", as_of=9)[0]
        self.assertEqual((row["opened_day"], row["fix_by"]), (3, 10))
        row = self.listed(deployment_id="d1", as_of=7)[0]
        self.assertEqual(row["fix_by"], 93)

    def test_known_leaves_out_late_scans_accepted_afterwards(self):
        self.libz()
        self.release("1.3.0", day=10)                      # day 10 requests begin
        self.scan("d1", 6, libz="1.0.0")                   # late: accepted after day 10 began
        self.release("1.4.0", day=12)
        self.assertEqual([r["deployment_id"] for r in self.listed(as_of=6)], ["d1", "d3"])
        self.assertEqual([r["deployment_id"] for r in self.listed(as_of=6, known=9)], ["d3"])
        self.assertEqual([r["deployment_id"] for r in self.listed(as_of=6, known=10)],
                         ["d1", "d3"])
        self.assertEqual(self.summary(as_of=6, known=9)[1]["open_exposures"], 1)
        self.assertEqual(self.summary(as_of=6, known=12)[1]["open_exposures"], 2)
        self.assertEqual(self.summary(as_of=6, known=9)[1]["risk"], 50)
        for query in ("known=9", "as_of=6&known=5", "as_of=6&known=13", "as_of=6&known=x",
                      "as_of=7&known=6"):
            self.assertEqual(self.http("GET", "/exposures?" + query, "OPS")[0], 422, query)
            self.assertEqual(self.http("GET", "/summary?" + query, "OPS")[0], 422, query)

    def test_known_sees_only_the_flags_accepted_by_then(self):
        self.libz()
        self.release("1.3.0", day=10)
        self.post("FEED", "/advisories/A1/exploited", {"day": 10, "since": 4})
        self.release("1.4.0", day=12)
        self.assertTrue(self.listed(as_of=5)[0]["exploited"])
        self.assertFalse(self.listed(as_of=5, known=9)[0]["exploited"])
        self.assertTrue(self.listed(as_of=5, known=10)[0]["exploited"])
        self.assertEqual(self.summary(as_of=5, known=9)[1]["risk"], 50)
        self.assertEqual(self.summary(as_of=5)[1]["risk"], 500)

    # --- accepted risk --------------------------------------------------------------------------

    def accept(self, token="OPS", deployment="d3", advisory="A1", until=20, day=5):
        return self.post(token, "/acceptances", {"deployment_id": deployment,
                                                 "advisory_id": advisory, "until": until,
                                                 "day": day})

    def test_an_accepted_exposure_weighs_nothing_and_is_not_overdue(self):
        self.libz(severity=95)                             # fix_by 7
        status, got = self.accept("T1")
        self.assertEqual((status, got), (201, {"acceptance": {
            "deployment_id": "d3", "advisory_id": "A1", "from": 5, "until": 20}}))
        self.post("FEED", "/releases", {"package": "x", "version": "1.0.0", "day": 9})
        row = self.listed()[0]
        self.assertEqual((row["accepted_until"], row["overdue"]), (20, False))
        self.assertEqual(self.summary()[1]["risk"], 0)
        self.assertEqual(self.summary()[1]["overdue"], 0)
        self.assertEqual(self.summary(as_of=4)[1]["risk"], 95)
        self.assertEqual(self.summary(as_of=4)[1]["open_exposures"], 1)
        self.assertIsNone(self.listed(as_of=4)[0]["accepted_until"])
        self.post("FEED", "/releases", {"package": "x", "version": "1.1.0", "day": 21})
        self.assertEqual(self.summary()[1]["risk"], 95 * 5)           # past `until`
        self.assertIsNone(self.listed()[0]["accepted_until"])
        self.assertEqual(self.accept("OPS", until=30, day=21)[0], 201)
        self.assertEqual(self.listed(as_of=21)[0]["accepted_until"], 30)
        self.assertEqual(self.listed(as_of=15)[0]["accepted_until"], 20)

    def test_acceptance_errors(self):
        self.libz()
        self.assertEqual(self.accept("T2")[0], 404)                   # d3 is t1's
        self.assertEqual(self.accept(deployment="nope")[0], 404)
        status, got = self.accept(advisory="nope")
        self.assertEqual((status, got["error"]["code"]), (409, "not_exposed"))
        self.assertEqual(self.accept(deployment="d1")[1]["error"]["code"], "not_exposed")
        for body in ({"deployment_id": "d3", "advisory_id": "A1", "until": 4, "day": 5},
                     {"deployment_id": "d3", "advisory_id": "A1", "until": 9},
                     {"deployment_id": "d3", "advisory_id": "A1", "until": 9, "day": 5, "x": 1}):
            self.assertEqual(self.post("OPS", "/acceptances", body)[0], 422, body)
        self.assertEqual(self.post("FEED", "/acceptances", {})[0], 403)
        self.assertEqual(self.http("POST", "/acceptances", "OPS", {
            "deployment_id": "d3", "advisory_id": "A1", "until": 9, "day": 5})[0], 422)  # no key
        self.assertEqual(self.accept()[0], 201)
        self.assertEqual(self.post("FEED", "/releases", {"package": "x", "version": "1.0.0",
                                                         "day": 9})[0], 201)
        self.assertEqual(self.accept(day=6)[0], 409)                  # stale

    def test_an_acceptance_is_idempotent_and_survives_a_restart(self):
        self.libz()
        first = self.http("POST", "/acceptances", "OPS", {
            "deployment_id": "d3", "advisory_id": "A1", "until": 20, "day": 5}, "same")
        self.restart()
        again = self.http("POST", "/acceptances", "OPS", {
            "deployment_id": "d3", "advisory_id": "A1", "until": 20, "day": 5}, "same")
        self.assertEqual(first, again)
        self.assertEqual(self.listed()[0]["accepted_until"], 20)
        self.assertEqual(self.http("POST", "/acceptances", "OPS", {
            "deployment_id": "d3", "advisory_id": "A1", "until": 21, "day": 5},
            "same")[1]["error"]["code"], "idempotency_key_reuse")

    def test_an_accepted_exposure_is_left_off_the_plan(self):
        self.libz()
        self.assertEqual(self.plan(0, 5)[1]["plan"]["upgrades"][0]["deployment_id"], "d3")
        self.accept(until=30, day=7)
        from src import policy
        self.assertEqual(policy.choose_plan(self.engine.state, 7, 5, policy.baseline), [])
        self.assertTrue(policy.choose_plan(self.engine.state, 7, 5, policy.baseline) == [])

    # --- upgrades -----------------------------------------------------------------------------

    def downgraded(self, version=3):
        doc = self.http("GET", "/_test/export")[1]
        doc["version"] = version
        doc.pop("inherited")
        content = {"reset": doc["reset"], "journal": doc["journal"], "floor": doc["floor"]}
        for row in doc["journal"]:
            row["response"].get("advisory", {}).pop("amended_day", None)
            row["response"].get("advisory", {}).pop("withdrawn_day", None)
        doc["checksum"] = hashlib.sha256(canonical(content).encode()).hexdigest()
        return doc

    def test_a_stage_three_export_is_taken_over(self):
        self.libz()
        self.scan("d1", 20, libz="1.0.0")
        self.http("POST", "/advisories/A1/exploited", "FEED", {"day": 20}, "flag1")
        doc = self.downgraded()
        self.assertEqual(self.http("POST", "/_test/import", body=doc)[0], 204)
        self.assertEqual(self.scan("d2", 19, libz="1.0.0")[0], 409)   # a stage-3 service: strict
        self.assertEqual(self.scan("d2", 20, libz="1.0.0")[0], 200)
        self.release("1.5.0", day=40)
        self.assertEqual(self.scan("d2", 26, libz="1.1.0")[0], 200)   # late scans from here on
        self.assertEqual(self.scan("d2", 15, libz="1.1.0")[0], 409)
        for query in ("as_of=5&known=19",):
            self.assertEqual(self.http("GET", "/exposures?" + query, "OPS")[0], 422, query)
        self.assertEqual(self.http("GET", "/exposures?as_of=5&known=20", "OPS")[0], 200)
        # the recorded first response is repeated as the stage-3 service sent it
        self.assertEqual(self.http("POST", "/advisories/A1/exploited", "FEED", {"day": 20},
                                   "flag1")[1]["advisory"].get("amended_day", "absent"), "absent")
        # the takeover survives our own export, import and restart
        again = self.http("GET", "/_test/export")[1]
        self.assertEqual(again["version"], 4)
        self.assertEqual(self.http("POST", "/_test/import", body=again)[0], 204)
        self.restart()
        self.assertEqual(self.scan("d2", 25, libz="1.1.0")[0], 409)
        self.assertEqual(self.http("GET", "/exposures?as_of=5&known=19", "OPS")[0], 422)

    def test_our_own_export_replays_late_scans_and_revisions(self):
        self.libz()
        self.release("1.3.0", day=20)
        self.scan("d1", 6, libz="1.0.0")
        self.post("FEED", "/advisories/A1/amendments", {"day": 21, "severity": 95})
        self.accept(day=22)
        before = (self.listed(), self.listed(as_of=6), self.listed(as_of=6, known=19))
        doc = self.http("GET", "/_test/export")[1]
        self.assertEqual(self.http("POST", "/_test/import", body=doc)[0], 204)
        self.assertEqual(before, (self.listed(), self.listed(as_of=6),
                                  self.listed(as_of=6, known=19)))
        self.restart()
        self.assertEqual(before, (self.listed(), self.listed(as_of=6),
                                  self.listed(as_of=6, known=19)))
