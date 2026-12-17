"""The V3 policy (`src/joint.py`): lawful proposals, determinism, and work budgets instead of clocks."""
import unittest

import random

from src import joint, policy
from tests.test_policy import fleet


def plan_of(state, day, slots, **limits):
    view = policy.PlanView(state, day, slots, **limits)
    chosen = policy.PLAN_POLICY(view)
    return policy.finish(view, chosen), view


def signature(plan):
    return sorted((u["deployment_id"], u["package"], u["version"]) for u in plan)


class JointTest(unittest.TestCase):
    def test_closed_form_loss_equals_the_day_by_day_sum(self):
        rnd = random.Random(11)
        for _ in range(3000):
            first, count = rnd.randint(0, 60), rnd.randint(0, 70)
            days = range(first, first + count)
            exploited = rnd.choice([None, rnd.randint(0, 140)])
            fix_by = rnd.randint(0, 140)
            crit, sev = rnd.randint(1, 5), rnd.randint(1, 100)
            brute = sum(joint._weight(crit, sev, exploited, d, fix_by) for d in days)
            self.assertEqual(joint._loss(crit, sev, exploited, days, fix_by), brute)

    def test_the_active_policy_is_the_joint_one(self):
        self.assertEqual(policy.PLAN_POLICY.__name__, "joint")

    def test_proposals_are_lawful_for_any_slot_count(self):
        state = fleet(seed=5)
        for slots in (1, 2, 3, 7, 25, 1000):
            plan, _ = plan_of(state, 7, slots)
            self.assertIsNone(policy.check_upgrades(state, 7, slots, plan), slots)

    def test_the_raw_proposal_is_lawful_too(self):
        state = fleet(seed=6)
        for slots in (2, 5, 12):
            view = policy.PlanView(state, 7, slots)
            self.assertIsNone(policy.check_upgrades(state, 7, slots, policy.PLAN_POLICY(view)))

    def test_same_input_same_plan(self):
        state = fleet(seed=7)
        first, view = plan_of(state, 7, 9)
        for _ in range(3):
            again, other = plan_of(state, 7, 9)
            self.assertEqual(first, again)
            self.assertEqual((view.steps, view.nodes), (other.steps, other.nodes))

    def test_work_counters_not_clocks_bound_the_work(self):
        state = fleet(seed=8)
        _, view = plan_of(state, 7, 9)
        self.assertGreater(view.steps, 0)
        tight, view = plan_of(state, 7, 9, budget=50, hard=200, search=10)
        self.assertIsNone(policy.check_upgrades(state, 7, 9, tight))
        again, _ = plan_of(state, 7, 9, budget=50, hard=200, search=10)
        self.assertEqual(tight, again)               # a cap is reproducible, never a race

    def test_an_exhausted_budget_still_closes_rule_four(self):
        state = fleet(seed=9)
        for slots in (3, 10):
            plan, _ = plan_of(state, 7, slots, budget=0, hard=0, search=0)
            self.assertIsNone(policy.check_upgrades(state, 7, slots, plan))
            if policy.slot_cost(plan) < slots:
                rows = policy.candidates(policy.PlanView(state, 7, slots, budget=10**6, hard=10**6))
                pairs = {(u["deployment_id"], ("plain", u["package"])) for u in plan}
                self.assertTrue(all((r[1], r[3]) in pairs for r in rows))


if __name__ == "__main__":
    unittest.main()
