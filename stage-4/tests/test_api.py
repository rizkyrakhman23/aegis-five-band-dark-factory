"""Spec checks that need no network: precedence, retries, state rules, restarts, transfer."""
import unittest

from tests.helpers import RESET, Case


class Precedence(Case):
    def test_token_then_role_then_path_then_body(self):
        self.assertEqual(self.http("POST", "/releases", body={})[0], 401)
        self.assertEqual(self.http("POST", "/releases", "nope", {})[0], 401)
        self.assertEqual(self.http("POST", "/releases", "SCAN", {}, "k")[0], 403)
        self.assertEqual(self.http("POST", "/deployments/zz/scans", "SCAN", {}, "k")[0], 404)
        self.assertEqual(self.http("POST", "/deployments/d1/scans", "SCAN", {}, "k")[0], 422)
        self.assertEqual(self.http("POST", "/releases", "FEED", {"package": "p", "version": "1.0.0",
                                                                  "day": 0})[0], 422)  # no key

    def test_other_teams_deployment_is_404_and_unknown_fields_422(self):
        self.assertEqual(self.http("GET", "/deployments/d1", "T1")[0], 200)
        self.assertEqual(self.http("GET", "/deployments/d1", "T2")[0], 404)
        self.assertEqual(self.http("GET", "/summary", "T1")[0], 403)
        self.assertEqual(self.post("FEED", "/releases", {"package": "p", "version": "1.0.0",
                                                         "day": 0, "extra": 1})[0], 422)
        self.assertEqual(self.post("FEED", "/releases", {"package": "p", "version": "01.0.0",
                                                         "day": 0})[0], 422)
        self.assertEqual(self.post("FEED", "/releases", {"package": "p", "version": "1.0.0",
                                                         "day": True})[0], 422)

    def test_nested_unknown_field_and_dup_packages(self):
        self.release("1.0.0")
        bad = {"day": 0, "packages": [{"package": "libz", "version": "1.0.0", "x": 1}]}
        self.assertEqual(self.post("SCAN", "/deployments/d1/scans", bad)[0], 422)
        twice = {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}] * 2}
        self.assertEqual(self.post("SCAN", "/deployments/d1/scans", twice)[0], 422)


class Retries(Case):
    def test_replay_returns_first_response_even_a_refusal_and_before_stale(self):
        first = self.http("POST", "/releases", "FEED",
                          {"package": "libz", "version": "1.0.0", "day": 5}, "same")
        self.assertEqual(first[0], 201)
        self.assertEqual(self.http("POST", "/releases", "FEED",
                                   {"package": "libz", "version": "1.0.0", "day": 5}, "same"), first)
        dup = self.http("POST", "/releases", "FEED",
                        {"package": "libz", "version": "1.0.0", "day": 6}, "other")
        self.assertEqual(dup[1]["error"]["code"], "already_released")
        self.assertEqual(self.http("POST", "/releases", "FEED",
                                   {"package": "libz", "version": "1.0.0", "day": 6}, "other"), dup)
        self.assertEqual(self.http("POST", "/releases", "FEED",
                                   {"package": "libz", "version": "1.0.1", "day": 6}, "other")[0], 409)
        stale = self.release("2.0.0", day=1)
        self.assertEqual(stale[1]["error"]["code"], "stale_time")

    def test_key_reuse_on_other_body_or_path(self):
        self.http("POST", "/releases", "FEED", {"package": "libz", "version": "1.0.0", "day": 0}, "k")
        got = self.http("POST", "/releases", "FEED", {"package": "libz", "version": "1.0.1", "day": 0}, "k")
        self.assertEqual((got[0], got[1]["error"]["code"]), (409, "idempotency_key_reuse"))

    def test_replay_survives_restart_and_state_is_rebuilt(self):
        self.release("1.0.0")
        self.release("1.1.0")
        self.advise()
        answer = self.http("POST", "/releases", "FEED",
                           {"package": "libz", "version": "1.2.0", "day": 2}, "keep")
        self.scan("d1", 2, libz="1.0.0")
        self.restart()
        self.assertEqual(self.http("POST", "/releases", "FEED",
                                   {"package": "libz", "version": "1.2.0", "day": 2}, "keep"), answer)
        listed = self.http("GET", "/exposures", "OPS")[1]["exposures"]
        self.assertEqual([(e["deployment_id"], e["opened_day"]) for e in listed], [("d1", 2)])
        self.assertEqual(self.http("GET", "/summary", "OPS")[1]["day"], 2)


class Rules(Case):
    def test_exposure_opens_via_advisory_or_scan_and_reopens_new(self):
        self.release("1.0.0")
        self.release("1.1.0")
        self.scan("d1", 1, libz="1.0.0")
        self.advise(day=3)
        got = self.http("GET", "/exposures", "OPS")[1]["exposures"][0]
        self.assertEqual((got["opened_day"], got["fix_by"]), (3, 93))
        self.scan("d1", 4, libz="1.1.0")
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1]["exposures"], [])
        self.scan("d1", 9, libz="1.0.0")
        got = self.http("GET", "/exposures", "OPS")[1]["exposures"][0]
        self.assertEqual((got["opened_day"], got["fix_by"]), (9, 99))

    def test_summary_weights_and_changes_do_not_move_fix_by(self):
        self.release("1.0.0")
        self.release("1.1.0")
        self.scan("d1", 0, libz="1.0.0")
        self.advise(severity=95)                                  # fix_by 7
        self.post("FEED", "/advisories/A1/exploited", {"day": 1})
        self.assertEqual(self.http("GET", "/summary", "OPS")[1]["risk"], 3 * 95 * 10)
        self.post("OPS", "/deployments/d1/changes", {"day": 8, "criticality": 5})
        summary = self.http("GET", "/summary", "OPS")[1]
        self.assertEqual((summary["day"], summary["overdue"], summary["risk"]), (8, 1, 5 * 95 * 50))
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1]["exposures"][0]["fix_by"], 7)

    def test_baseline_plan_ranks_by_weight_and_respects_windows_and_rule_4(self):
        from src import policy
        saved, policy.PLAN_POLICY = policy.PLAN_POLICY, policy.baseline
        self.addCleanup(setattr, policy, "PLAN_POLICY", saved)
        for v in ("1.0.0", "1.0.5", "1.1.0", "1.2.0"):
            self.release(v)
        self.advise(severity=40)
        self.scan("d1", 0, libz="1.0.0")        # window 0, criticality 3
        self.scan("d2", 0, libz="1.0.5")        # windows 0,3, criticality 5
        self.scan("d3", 0, libz="1.0.0")        # every day, criticality 1
        status, plan = self.plan(day=0, slots=2)
        self.assertEqual(status, 201)
        self.assertEqual([(u["deployment_id"], u["version"]) for u in plan["plan"]["upgrades"]],
                         [("d2", "1.1.0"), ("d1", "1.1.0")])
        status, plan = self.plan(day=7, slots=10)       # d1 and d2 not windowed? 7%7==0: all
        self.assertEqual(len(plan["plan"]["upgrades"]), 3)
        self.assertEqual(self.plan(day=7, slots=1)[1]["error"]["code"], "already_planned")
        self.assertEqual(self.plan(day=8, slots=0)[1]["plan"]["upgrades"], [])

    def test_active_policy_plans_are_legal_and_fill_slots(self):
        for v in ("1.0.0", "1.0.5", "1.1.0", "1.2.0"):
            self.release(v)
        self.advise(severity=40)
        for dep in ("d1", "d2", "d3"):
            self.scan(dep, 0, libz="1.0.0")
        upgrades = self.plan(day=0, slots=2)[1]["plan"]["upgrades"]
        self.assertEqual(len(upgrades), 2)
        self.assertEqual(len({u["deployment_id"] for u in upgrades}), 2)
        self.assertTrue(all(u["version"] in ("1.1.0", "1.2.0") for u in upgrades))
        rest = self.plan(day=7, slots=10)[1]["plan"]["upgrades"]
        self.assertEqual(len(rest), 3)          # rule 4: nothing closing is left out

    def test_stale_time_and_max_day_only_rises_on_success(self):
        self.release("1.0.0", day=5)
        self.assertEqual(self.release("1.0.0", day=9)[0], 409)         # refusal: day stays 5
        self.assertEqual(self.release("1.0.1", day=5)[0], 201)
        self.assertEqual(self.release("1.0.2", day=4)[1]["error"]["code"], "stale_time")

    def test_tokens(self):
        status, got = self.post("OPS", "/tokens", {"team_id": "t1", "token": "N1", "day": 0})
        self.assertEqual((status, got), (200, {"token": {"team_id": "t1", "day": 0}}))
        self.assertEqual(self.http("GET", "/deployments/d1", "T1")[0], 401)
        self.assertEqual(self.http("GET", "/deployments/d1", "N1")[0], 200)
        self.assertEqual(self.post("OPS", "/tokens", {"team_id": "t1", "token": "T1", "day": 0})[0], 409)
        self.assertEqual(self.post("OPS", "/tokens", {"team_id": "t9", "token": "x", "day": 0})[0], 404)
        self.assertEqual(self.post("OPS", "/tokens", {"role": "feed", "team_id": "t1",
                                                      "token": "x", "day": 0})[0], 422)
        self.assertEqual(self.post("OPS", "/tokens", {"role": "feed", "token": "F2", "day": 0})[0], 200)
        self.assertEqual(self.http("POST", "/releases", "FEED",
                                   {"package": "libz", "version": "1.0.0", "day": 0}, "z")[0], 401)

    def test_exposure_paging(self):
        self.release("1.0.0")
        for i in range(3):
            self.advise(f"A{i}")
        self.scan("d1", 0, libz="1.0.0")
        self.scan("d2", 0, libz="1.0.0")
        page = self.http("GET", "/exposures?limit=4", "OPS")[1]
        self.assertEqual((len(page["exposures"]), page["has_more"]), (4, True))
        last = page["exposures"][-1]
        rest = self.http("GET", f"/exposures?limit=4&after={last['deployment_id']}/{last['advisory_id']}",
                         "OPS")[1]
        self.assertEqual((len(rest["exposures"]), rest["has_more"]), (2, False))
        self.assertEqual(self.http("GET", "/exposures?limit=0", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/exposures?after=abc", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/exposures?deployment_id=zz", "OPS")[0], 404)
        self.assertEqual(self.http("GET", "/exposures?deployment_id=d2", "T1")[0], 404)
        self.assertEqual(len(self.http("GET", "/exposures", "T1")[1]["exposures"]), 3)


class Transfer(Case):
    def build(self):
        for v in ("1.0.0", "1.1.0"):
            self.release(v)
        self.advise(day=1)
        self.scan("d1", 2, libz="1.0.0")
        self.plan(day=3, slots=1)

    def test_export_import_round_trip_and_replays(self):
        self.build()
        document = self.http("GET", "/_test/export")[1]
        before = self.http("GET", "/exposures", "OPS")[1]
        self.assertEqual(self.http("POST", "/_test/reset", body=RESET)[0], 204)
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1]["exposures"], [])
        self.assertEqual(self.http("POST", "/_test/import", body=document)[0], 204)
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1], before)
        self.assertEqual(self.http("POST", "/plans", "OPS", {"day": 3, "slots": 1}, "again")[0], 409)
        self.restart()
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1], before)

    def test_corrupt_or_foreign_import_changes_nothing(self):
        self.build()
        document = self.http("GET", "/_test/export")[1]
        before = self.http("GET", "/summary", "OPS")[1]
        tampered = dict(document, journal=document["journal"][:-1])
        for bad in ({}, [], "x", None, {"teams": []}, tampered, dict(document, version=9)):
            self.assertEqual(self.http("POST", "/_test/import", body=bad)[0], 422)
        self.assertEqual(self.http("POST", "/_test/import", raw=b"not json")[0], 422)
        self.assertEqual(self.http("GET", "/summary", "OPS")[1], before)

    def test_invalid_reset_changes_nothing(self):
        self.build()
        before = self.http("GET", "/summary", "OPS")[1]
        bad = dict(RESET, deployments=[{"deployment_id": "d9", "team_id": "nope",
                                        "criticality": 3, "windows": [0]}])
        self.assertEqual(self.http("POST", "/_test/reset", body=bad)[0], 422)
        self.assertEqual(self.http("GET", "/summary", "OPS")[1], before)


if __name__ == "__main__":
    unittest.main()
