"""The plan policy on a fleet built straight into a State: bit-mask closers against a brute-force
scan, and the time budget (a policy out of time still yields a lawful, full plan)."""
import heapq
import random
import unittest

from src import domain, policy
from src.releases import package_index
from src.versions import inside, vkey


def fleet(seed=1, packages=6, versions=12, deployments=20, advisories=30):
    rnd = random.Random(seed)
    version = lambda i: f"1.{i}.0"
    state = domain.State({
        "teams": [{"team_id": "t0", "token": "tt"}], "feed_token": "f", "scanner_token": "s",
        "ops_token": "o",
        "deployments": [{"deployment_id": f"d{i:02d}", "team_id": "t0", "criticality": rnd.randint(1, 5),
                         "windows": list(range(7))} for i in range(deployments)]})
    for p in range(packages):
        for i in rnd.sample(range(versions), versions):          # released out of order
            domain.release(state, {"ecosystem": "plain", "package": f"p{p}", "version": version(i),
                                   "day": 0, "requires": []})
    for a in range(advisories):
        cuts = sorted(rnd.sample(range(1, versions), 2 * rnd.randint(1, 3)))
        ranges = [{"introduced": None if k == 0 else version(cuts[k]),
                   "fixed": version(cuts[k + 1])} for k in range(0, len(cuts), 2)]
        domain.advise(state, {"advisory_id": f"a{a:02d}", "ecosystem": "plain",
                              "package": f"p{a % packages}",
                              "ranges": ranges, "severity": rnd.randint(1, 100),
                              "likelihood": rnd.randint(0, 1000), "day": 0})
    for d in range(deployments):
        domain.scan(state, f"d{d:02d}", {"day": 0, "packages": [
            {"ecosystem": "plain", "package": f"p{p}", "version": version(rnd.randint(0, 3))}
            for p in rnd.sample(range(packages), 4)]})
    return state


class PolicyTest(unittest.TestCase):
    def test_masks_agree_with_a_scan_of_every_release(self):
        state = fleet()
        self.assertTrue(state.exposures)
        for exposure in state.exposures.values():
            advisory = state.advisories[exposure.advisory_id]
            index = package_index(state, exposure.pk)
            at = index.pos[exposure.key]
            newer = index.closers(advisory) >> (at + 1)
            brute = [t for key, t in state.releases[exposure.pk]
                     if key > exposure.key and not inside(key, advisory.parsed)]
            found = [index.texts[at + 1 + k] for k in range(index.count - at - 1) if newer >> k & 1]
            self.assertEqual(brute, found)

    def test_index_follows_new_releases(self):
        state = fleet()
        pk = ("plain", "p0")
        before = package_index(state, pk).count
        domain.release(state, {"ecosystem": "plain", "package": "p0", "version": "9.9.9", "day": 1,
                                      "requires": []})
        self.assertEqual(package_index(state, pk).count, before + 1)

    def test_out_of_time_policy_still_gives_lawful_full_plans(self):
        state = fleet(seed=2)
        for slots in (1, 7, 25, 1000):
            for budget in (100, 0):        # roomy, then already past the budget
                view = policy.PlanView(state, 7, slots, budget=budget, hard=budget)
                plan = policy.finish(view, policy.PLAN_POLICY(view))
                self.assertIsNone(policy.check_upgrades(state, 7, slots, plan))
                pairs = {(u["deployment_id"], ("plain", u["package"])) for u in plan}
                if policy.slot_cost(plan) < slots:      # rule 4: nothing else closes anything
                    rows = policy.candidates(policy.PlanView(state, 7, slots, budget=100, hard=100))
                    self.assertTrue(all((r[1], r[3]) in pairs for r in rows))

    def test_baseline_ranking_is_by_weight(self):
        state = fleet(seed=3)
        view = policy.PlanView(state, 7, 5)
        rows = policy.candidates(view)
        ordered = [heapq.heappop(rows) for _ in range(len(rows))]
        self.assertEqual(ordered, sorted(ordered))
        weights = [-r[0] for r in ordered]
        for row, weight in zip(ordered, weights):
            exposure = state.by_deployment[row[1]][row[2]]
            self.assertEqual(weight, state.weight(exposure, 7))


if __name__ == "__main__":
    unittest.main()
