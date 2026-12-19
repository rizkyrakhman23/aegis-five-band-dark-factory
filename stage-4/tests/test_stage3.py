"""Stage-3 rules: requirements, `via`, joint upgrades under rules 3 and 4, reading the past, and
taking over a stage-2 export."""
import itertools

from tests.helpers import Case


def req(package, low=None, high=None):
    return {"package": package, "range": {"introduced": low, "fixed": high}}


class Stage3(Case):
    def rel(self, package, version, *requires, day=0, eco="wren"):
        return self.post("FEED", "/releases", {"ecosystem": eco, "package": package,
                                               "version": version, "day": day,
                                               "requires": list(requires)})

    def run_scan(self, deployment, day=0, **running):
        packages = [{"ecosystem": "wren", "package": p, "version": v}
                    for p, v in sorted(running.items())]
        return self.post("SCAN", f"/deployments/{deployment}/scans",
                         {"day": day, "packages": packages})

    def advisory(self, package="libz", fixed="1.1.0", advisory_id="A1", day=0, severity=80):
        return self.post("FEED", "/advisories", {
            "advisory_id": advisory_id, "ecosystem": "wren", "package": package,
            "ranges": [{"introduced": None, "fixed": fixed}], "severity": severity,
            "likelihood": 100, "day": day})

    def exposures(self, **params):
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return self.http("GET", "/exposures" + ("?" + query if query else ""), "OPS")

    # --- requires ---------------------------------------------------------------------------

    def test_a_release_always_shows_requires(self):
        status, got = self.rel("api", "1.0.0", req("libz", "1.0.0", "2.0.0"))
        self.assertEqual(status, 201)
        self.assertEqual(got["release"]["requires"], [req("libz", "1.0.0", "2.0.0")])
        self.assertEqual(self.rel("libz", "1.0.0")[1]["release"]["requires"], [])
        self.assertEqual(self.release("1.0.0")[1]["release"]["requires"], [])

    def test_requires_is_validated(self):
        bad = [
            [req("api")],                                       # itself
            [req("libz"), req("libz", "1.0.0")],                 # twice
            [req(f"p{i}") for i in range(11)],                   # more than 10
            [{"package": "libz"}],                               # no range
            [{"package": "libz", "range": {"introduced": None}}],
            [{"package": "libz", "range": {"introduced": "2.0.0", "fixed": "1.0.0"}}],
            [{"package": "libz", "range": {"introduced": "x", "fixed": None}}],
            [{"package": "libz", "range": {"introduced": None, "fixed": None}, "extra": 1}],
            [{"ecosystem": "wren", "package": "libz",
              "range": {"introduced": None, "fixed": None}}],    # a requirement names no ecosystem
            [req("Bad Name")],
            "libz", None, {},
        ]
        for requires in bad:
            status, got = self.post("FEED", "/releases", {
                "ecosystem": "wren", "package": "api", "version": "1.0.0", "day": 0,
                "requires": requires})
            self.assertEqual((status, got["error"]["code"]), (422, "validation_failed"), requires)
        self.assertEqual(self.rel("api", "1.0.0", *[req(f"p{i}") for i in range(10)])[0], 201)
        # bounds are in the release's ecosystem: a heron range may use heron versions
        status, _ = self.post("FEED", "/releases", {
            "ecosystem": "heron", "package": "api", "version": "1.0", "day": 0,
            "requires": [{"package": "libz", "range": {"introduced": "1.0rc1", "fixed": "2.0"}}]})
        self.assertEqual(status, 201)
        status, _ = self.post("FEED", "/releases", {
            "ecosystem": "heron", "package": "api", "version": "1.1", "day": 0,
            "requires": [{"package": "libz", "range": {"introduced": "1.0.0-rc", "fixed": None}}]})
        self.assertEqual(status, 422)

    # --- via --------------------------------------------------------------------------------

    def test_via_names_top_level_packages(self):
        for v in ("1.0.0", "1.1.0"):
            self.rel("libz", v)
        self.rel("api", "1.0.0", req("libz", "1.0.0", "2.0.0"))
        self.rel("worker", "1.0.0", req("libz", "1.0.0"))
        self.rel("cli", "1.0.0")
        self.advisory()
        self.run_scan("d3", api="1.0.0", worker="1.0.0", libz="1.0.0", cli="1.0.0")
        got = self.exposures()[1]["exposures"]
        self.assertEqual([(e["package"], e["via"]) for e in got], [("libz", ["api", "worker"])])

    def test_via_itself_when_top_level_and_empty_in_a_cycle(self):
        self.rel("a", "1.0.0", req("b"))
        self.rel("b", "1.0.0", req("a"))
        self.rel("c", "1.0.0", req("a"))
        self.rel("lone", "1.0.0")
        for package in ("a", "b", "lone"):
            self.advisory(package=package, fixed="2.0.0", advisory_id="X" + package)
        self.run_scan("d3", a="1.0.0", b="1.0.0", lone="1.0.0")
        got = {e["package"]: e["via"] for e in self.exposures()[1]["exposures"]}
        self.assertEqual(got, {"a": [], "b": [], "lone": ["lone"]})
        self.run_scan("d3", a="1.0.0", b="1.0.0", c="1.0.0", lone="1.0.0")
        got = {e["package"]: e["via"] for e in self.exposures()[1]["exposures"]}
        self.assertEqual(got, {"a": ["c"], "b": ["c"], "lone": ["lone"]})

    def test_via_uses_only_running_packages_and_diamonds_do_not_repeat(self):
        self.rel("base", "1.0.0")
        self.rel("left", "1.0.0", req("base"))
        self.rel("right", "1.0.0", req("base"))
        self.rel("top", "1.0.0", req("left"), req("right"), req("ghost"))
        self.advisory(package="base", fixed="2.0.0")
        self.run_scan("d3", base="1.0.0", left="1.0.0", right="1.0.0", top="1.0.0")
        self.assertEqual(self.exposures()[1]["exposures"][0]["via"], ["top"])

    # --- plans ------------------------------------------------------------------------------

    def bundle(self, day=0):
        for v in ("1.0.0", "1.1.0", "2.0.0"):
            self.rel("libz", v, day=day)
        self.rel("api", "1.0.0", req("libz", None, "1.1.0"), day=day)
        self.rel("api", "2.0.0", req("libz", "1.1.0"), day=day)
        self.rel("worker", "1.0.0", req("libz", None, "1.1.0"), day=day)
        self.rel("worker", "2.0.0", req("libz", "1.1.0", "2.0.0"), day=day)
        self.advisory(day=day)
        self.run_scan("d3", day=day, libz="1.0.0", api="1.0.0", worker="1.0.0")

    def plan_of(self, slots, day=0):
        status, got = self.plan(day, slots)
        self.assertEqual(status, 201, got)
        return sorted((u["package"], u["version"]) for u in got["plan"]["upgrades"])

    def test_a_bundle_needs_three_slots(self):
        self.bundle()
        self.assertEqual(self.plan_of(3), [("api", "2.0.0"), ("libz", "1.1.0"),
                                           ("worker", "2.0.0")])

    def test_two_slots_may_leave_the_bundle_open(self):
        self.bundle()
        plan = self.plan_of(2)
        self.assertNotIn(("libz", "2.0.0"), plan)
        self.assertNotIn(("libz", "1.1.0"), plan)       # alone it breaks both clients
        self.assertTrue(len(plan) <= 2)

    def test_a_requirement_on_an_unrun_package_blocks_an_upgrade(self):
        self.rel("libz", "1.0.0")
        self.rel("libz", "1.1.0")
        self.rel("api", "1.0.0")
        self.rel("api", "2.0.0", req("ghost"))
        self.advisory(package="api", fixed="2.0.0")
        self.run_scan("d3", api="1.0.0")
        self.assertEqual(self.plan_of(1), [])

    def test_single_upgrade_keeps_what_requires_it(self):
        for v in ("1.0.0", "1.1.0", "2.0.0"):
            self.rel("libz", v)
        self.rel("api", "1.0.0", req("libz", "1.0.0", "2.0.0"))
        self.advisory()
        self.run_scan("d3", libz="1.0.0", api="1.0.0")
        self.assertEqual(self.plan_of(1), [("libz", "1.1.0")])

    def test_an_unrelated_broken_pair_is_not_rule_threes_business(self):
        # api already runs outside what it requires; moving the unrelated libz is allowed
        for v in ("1.0.0", "1.1.0"):
            self.rel("libz", v)
        self.rel("api", "1.0.0", req("libz", "5.0.0"))
        self.rel("other", "1.0.0")
        self.rel("other", "2.0.0")
        self.advisory(package="other", fixed="2.0.0")
        self.run_scan("d3", libz="1.0.0", api="1.0.0", other="1.0.0")
        self.assertEqual(self.plan_of(1), [("other", "2.0.0")])

    def test_walk_restarts_after_an_addition(self):
        # worker's own exposure outranks libz's; once api and worker move, libz can follow
        self.bundle()
        self.advisory(package="api", fixed="2.0.0", advisory_id="B1", severity=90)
        self.advisory(package="worker", fixed="2.0.0", advisory_id="B2", severity=95)
        self.run_scan("d3", libz="1.0.0", api="1.0.0", worker="1.0.0")
        self.assertEqual(self.plan_of(3), [("api", "2.0.0"), ("libz", "1.1.0"),
                                           ("worker", "2.0.0")])

    # --- reading the past ---------------------------------------------------------------------

    def test_as_of_exposures_summary_and_deployment(self):
        for v in ("1.0.0", "1.1.0"):
            self.rel("libz", v)
        self.advisory(day=0, severity=80)
        self.run_scan("d3", day=1, libz="1.0.0")                   # opens day 1, fix_by 31
        self.post("OPS", "/deployments/d3/changes", {"day": 2, "criticality": 4})
        self.post("FEED", "/advisories/A1/exploited", {"day": 3})
        self.run_scan("d3", day=5, libz="1.1.0")                   # closes day 5
        self.run_scan("d3", day=6, libz="1.0.0")                   # a new exposure, day 6
        listed = self.exposures(as_of=1)[1]["exposures"]
        self.assertEqual([(e["version"], e["opened_day"], e["exploited"], e["overdue"])
                          for e in listed], [("1.0.0", 1, False, False)])
        summary = self.http("GET", "/summary?as_of=1", "OPS")[1]
        self.assertEqual(summary, {"day": 1, "open_exposures": 1, "overdue": 0,
                                   "exploited_open": 0, "risk": 80})
        summary = self.http("GET", "/summary?as_of=3", "OPS")[1]
        self.assertEqual((summary["risk"], summary["exploited_open"]), (4 * 80 * 10, 1))
        self.assertEqual(self.exposures(as_of=5)[1]["exposures"], [])
        self.assertEqual(self.http("GET", "/summary?as_of=5", "OPS")[1]["open_exposures"], 0)
        listed = self.exposures(as_of=6)[1]["exposures"]
        self.assertEqual([(e["opened_day"], e["fix_by"]) for e in listed], [(6, 36)])
        self.assertEqual(self.exposures()[1]["exposures"], listed)
        past = self.http("GET", "/deployments/d3?as_of=1", "OPS")[1]["deployment"]
        self.assertEqual((past["criticality"], past["last_scan_day"], past["packages"][0]["version"]),
                         (1, 1, "1.0.0"))
        past = self.http("GET", "/deployments/d3?as_of=2", "OPS")[1]["deployment"]
        self.assertEqual(past["criticality"], 4)
        none = self.http("GET", "/deployments/d1?as_of=3", "OPS")[1]["deployment"]
        self.assertEqual((none["last_scan_day"], none["packages"]), (None, []))
        self.assertEqual(self.http("GET", "/deployments/d3?as_of=0", "OPS")[1]["deployment"][
            "last_scan_day"], None)

    def test_as_of_is_validated_after_limit_and_after(self):
        self.rel("libz", "1.0.0")
        self.run_scan("d3", day=4, libz="1.0.0")
        for query in ("as_of=5", "as_of=-1", "as_of=x", "as_of=", "as_of=1.5", "as_of=%202",
                      ):
            status, got = self.http("GET", "/exposures?" + query, "OPS")
            self.assertEqual(status, 422, query)
            self.assertEqual(self.http("GET", "/summary?" + query, "OPS")[0], 422, query)
            self.assertEqual(self.http("GET", "/deployments/d3?" + query, "OPS")[0], 422, query)
        self.assertEqual(self.http("GET", "/exposures?as_of=4&limit=0", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/exposures?as_of=4&after=bad", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/exposures?as_of=4", "OPS")[0], 200)
        self.assertEqual(self.http("GET", "/exposures?as_of=0", "OPS")[0], 200)
        self.assertEqual(self.http("GET", "/deployments/nope?as_of=99", "OPS")[0], 404)
        self.assertEqual(self.http("GET", "/summary?as_of=0", "T1")[0], 403)

    def test_as_of_keeps_other_filters(self):
        for v in ("1.0.0", "1.1.0"):
            self.rel("libz", v)
        self.advisory(advisory_id="A1")
        self.advisory(advisory_id="A2", severity=10)
        for d in ("d1", "d2", "d3"):
            self.run_scan(d, day=1, libz="1.0.0")
        self.run_scan("d1", day=9, libz="1.1.0")
        self.assertEqual(len(self.exposures(as_of=2)[1]["exposures"]), 6)
        page = self.exposures(as_of=2, limit=4)[1]
        self.assertEqual((len(page["exposures"]), page["has_more"]), (4, True))
        last = page["exposures"][-1]
        rest = self.exposures(as_of=2, limit=4, after=f"{last['deployment_id']}/"
                                                       f"{last['advisory_id']}")[1]
        self.assertEqual((len(rest["exposures"]), rest["has_more"]), (2, False))
        self.assertEqual(len(self.exposures(as_of=2, deployment_id="d2")[1]["exposures"]), 2)
        self.assertEqual(self.exposures(as_of=2, ecosystem="plain")[1]["exposures"], [])
        self.assertEqual(len(self.exposures(as_of=2, ecosystem="wren")[1]["exposures"]), 6)
        team = self.http("GET", "/exposures?as_of=2", "T2")[1]["exposures"]
        self.assertEqual({e["deployment_id"] for e in team}, {"d2"})

    def test_the_past_survives_a_restart(self):
        for v in ("1.0.0", "1.1.0"):
            self.rel("libz", v)
        self.advisory()
        self.run_scan("d3", day=1, libz="1.0.0")
        self.run_scan("d3", day=4, libz="1.1.0")
        before = self.exposures(as_of=2)
        self.restart()
        self.assertEqual(self.exposures(as_of=2), before)
        self.assertEqual(self.http("GET", "/summary?as_of=2", "OPS")[1]["open_exposures"], 1)

    # --- upgrades -----------------------------------------------------------------------------

    def test_a_stage_two_export_continues_and_floors_as_of(self):
        self.rel("libz", "1.0.0", eco="plain")
        stage2 = self.http("GET", "/_test/export")[1]
        # what a stage-2 service wrote: version 2, rows without `requires`, no floor
        import copy
        import hashlib
        from src.engine import canonical
        old = copy.deepcopy(stage2)
        old["version"] = 2
        old.pop("floor")
        old.pop("inherited")
        for row in old["journal"]:
            row["request"].pop("requires", None)
            row["response"].get("release", {}).pop("requires", None)
        content = {"reset": old["reset"], "journal": old["journal"]}
        old["checksum"] = hashlib.sha256(canonical(content).encode()).hexdigest()
        # a later day makes the floor visible
        self.post("FEED", "/releases", {"package": "libz", "version": "1.1.0", "day": 12})
        later = self.http("GET", "/_test/export")[1]
        old2 = copy.deepcopy(later)
        old2["version"] = 2
        old2.pop("floor")
        old2.pop("inherited")
        for row in old2["journal"]:
            row["request"].pop("requires", None)
            row["response"].get("release", {}).pop("requires", None)
        old2["checksum"] = hashlib.sha256(canonical(
            {"reset": old2["reset"], "journal": old2["journal"]}).encode()).hexdigest()
        self.assertEqual(self.http("POST", "/_test/import", body=old2)[0], 204)
        self.assertEqual(self.http("GET", "/summary?as_of=11", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/summary?as_of=12", "OPS")[0], 200)
        self.assertEqual(self.http("GET", "/exposures?as_of=3", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/deployments/d1?as_of=3", "OPS")[0], 422)
        # the first response of a request made before the export is repeated exactly
        first = self.http("POST", "/releases", "FEED", {"package": "libz", "version": "1.0.0",
                                                       "day": 0}, "k1")
        self.assertEqual(first[0], 201)
        self.assertNotIn("requires", first[1]["release"])      # exactly as stage 2 sent it
        # and our own export of that state keeps the floor
        again = self.http("GET", "/_test/export")[1]
        self.assertEqual(again["floor"], 12)
        self.assertEqual(self.http("POST", "/_test/import", body=again)[0], 204)
        self.assertEqual(self.http("GET", "/summary?as_of=11", "OPS")[0], 422)
        # a fresh reset forgets the floor
        self.http("POST", "/_test/reset", body=__import__("tests.helpers", fromlist=["RESET"]).RESET)
        self.assertEqual(self.http("GET", "/summary?as_of=0", "OPS")[0], 200)

    def test_the_floor_survives_a_restart(self):
        import hashlib
        from src.engine import canonical
        self.post("FEED", "/releases", {"package": "libz", "version": "1.1.0", "day": 12})
        doc = self.http("GET", "/_test/export")[1]
        doc["version"] = 2
        doc.pop("floor")
        doc.pop("inherited")
        for row in doc["journal"]:
            row["request"].pop("requires", None)
            row["response"].get("release", {}).pop("requires", None)
        doc["checksum"] = hashlib.sha256(canonical(
            {"reset": doc["reset"], "journal": doc["journal"]}).encode()).hexdigest()
        self.assertEqual(self.http("POST", "/_test/import", body=doc)[0], 204)
        self.restart()
        self.assertEqual(self.http("GET", "/summary?as_of=11", "OPS")[0], 422)
        self.assertEqual(self.http("GET", "/summary?as_of=12", "OPS")[0], 200)

    def test_a_stage_three_export_replays_requirements_and_history(self):
        self.bundle()
        plan = self.plan_of(3)
        self.assertEqual(len(plan), 3)
        doc = self.http("GET", "/_test/export")[1]
        self.assertEqual(self.http("POST", "/_test/import", body=doc)[0], 204)
        self.assertEqual(self.http("GET", "/summary?as_of=0", "OPS")[0], 200)
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1]["exposures"][0]["via"],
                         ["api", "worker"])
        self.assertEqual(self.plan(0, 3)[0], 409)       # the day is already planned
        self.restart()
        self.assertEqual(self.http("GET", "/exposures", "OPS")[1]["exposures"][0]["via"],
                         ["api", "worker"])


class Combinatorics(Case):
    """Rule 4 against a brute-force oracle on small random fleets."""

    def test_no_plan_leaves_a_closable_set_while_slots_remain(self):
        self.leaves_nothing_closable(None)           # whatever the active policy is

    def test_the_bare_baseline_leaves_nothing_closable_either(self):
        from src import policy
        self.leaves_nothing_closable(policy.baseline)

    def leaves_nothing_closable(self, pol):
        import random
        from src import domain, planning, policy
        from src.engine import Engine  # noqa: F401
        rnd = random.Random(7)
        for round_number in range(60):
            names = ["a", "b", "c", "d"]
            body_reset = {"teams": [{"team_id": "t", "token": "T"}],
                          "deployments": [{"deployment_id": "d", "team_id": "t",
                                           "criticality": 3, "windows": list(range(7))}],
                          "feed_token": "F", "scanner_token": "S", "ops_token": "O"}
            from src.validation import parse_reset
            state = domain.State(parse_reset(body_reset))
            versions = {n: [f"{i}.0.0" for i in range(rnd.randint(2, 4))] for n in names}
            for n in names:
                for index, v in enumerate(versions[n]):
                    wants = []
                    for other in names:
                        if other != n and rnd.random() < 0.35:
                            low = rnd.choice([None] + versions[other])
                            high = rnd.choice([None] + versions[other])
                            if low and high and low >= high:
                                low = None
                            wants.append(req(other, low, high))
                    domain.release(state, {"ecosystem": "plain", "package": n, "version": v,
                                           "day": 0, "requires": wants})
            for n in names:
                if rnd.random() < 0.7:
                    domain.advise(state, {"advisory_id": "A" + n, "ecosystem": "plain",
                                          "package": n, "ranges": [
                                              {"introduced": None, "fixed": versions[n][-1]}],
                                          "severity": rnd.randint(10, 99), "likelihood": 1,
                                          "day": 0})
            domain.scan(state, "d", {"day": 0, "packages": [
                {"ecosystem": "plain", "package": n, "version": versions[n][0]} for n in names]})
            slots = rnd.randint(1, 5)
            chosen = policy.choose_plan(state, 0, slots, pol)
            self.assertIsNone(planning.check_upgrades(state, 0, slots, chosen), (round_number, chosen))
            if planning.slot_cost(chosen) >= slots:
                continue
            self.assertIsNone(self.closable(state, chosen, slots), (round_number, chosen))

    @staticmethod
    def closable(state, plan, slots):
        """Brute force: a set of upgrades of the deployment, disjoint from the plan's, that rule 3
        allows with the plan, fits the slots and closes an open exposure."""
        from src import planning
        deployment = state.deployments["d"]
        packages = [pk for pk in deployment.running if ("d", pk) not in
                    {("d", (u["ecosystem"], u["package"])) for u in plan}]
        options = []
        for pk in packages:
            running = deployment.running[pk][1]
            options.append([None] + [(pk, text) for key, text in state.releases[pk]
                                     if key > running])
        for combo in itertools.product(*options):
            extra = [{"deployment_id": "d", "ecosystem": pk[0], "package": pk[1], "version": v}
                     for pk, v in (c for c in combo if c)]
            if not extra:
                continue
            if planning.check_upgrades(state, 0, slots, list(plan) + extra):
                continue
            closed = False
            for exposure in state.by_deployment["d"].values():
                advisory = state.advisories[exposure.advisory_id]
                for item in extra:
                    if (item["ecosystem"], item["package"]) == exposure.pk:
                        from src.versions import inside, vkey
                        if not inside(vkey(item["ecosystem"], item["version"]), advisory.parsed):
                            closed = True
            if closed:
                return extra
        return None
