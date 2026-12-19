"""What a policy sees of the fleet for one plan: eligible deployments, the next free patch day,
and the ranked list of closable open exposures; plus the *work meter* that bounds every search.

Nothing in a plan depends on the wall clock. A plan's cost is bounded by counting work: `steps`
(exposures and groups a policy looks at) and `nodes` (search nodes of rule 4's set search). The
same fleet therefore always yields the same plan, on any machine, before or after a restart.
"""
from __future__ import annotations

import heapq

from .releases import package_index

POLICY_STEPS = 150_000     # work a policy may do before `finish` takes over (`late`)
CANDIDATE_STEPS = 250_000  # past this the candidate scan settles for enough rows (`over`)
SEARCH_NODES = 12_000      # set-search nodes one plan may spend on rule 4 (`search_late`)
LOOKAHEAD = 70             # days searched for a deployment's next free patch day


class PlanView:
    """A read-only view of the fleet for the plan of `day` with `slots` slots."""

    def __init__(self, state, day: int, slots: int, budget: int = POLICY_STEPS,
                 hard: int = CANDIDATE_STEPS, search: int = SEARCH_NODES):
        self.state, self.day, self.slots = state, day, slots
        self.budget, self.hard, self.search = budget, hard, search
        self.steps = 0          # work done by policies and the candidate scan
        self.nodes = 0          # set-search nodes spent by rule 4

    def tick(self, work: int = 1) -> None:
        """Record `work` units of policy work."""
        self.steps += work

    def late(self) -> bool:
        """Whether the policy's work budget for this plan is spent."""
        return self.steps > self.budget

    def search_late(self) -> bool:
        """Whether the node budget for searching sets of upgrades (rule 4) is spent."""
        return self.nodes > self.search

    def over(self) -> bool:
        """Whether the plan's hard stop has passed: finish with whatever is at hand."""
        return self.steps > self.hard

    def eligible(self) -> list:
        """Deployments a plan of this day may upgrade (in their windows, not frozen), by
        deployment id."""
        day = self.day
        return [d for _, d in sorted(self.state.deployments.items()) if d.eligible(day)]

    def gap(self, deployment) -> int:
        """Days from the plan's day to the deployment's next free patch day (at least 1)."""
        for step in range(1, LOOKAHEAD + 1):
            if deployment.eligible(self.day + step):
                return step
        return LOOKAHEAD


def candidates(view: PlanView, need: int = 0, used=frozenset()) -> list:
    """Every open exposure (not accepted on the plan's day) on an eligible deployment that some
    newer, unyanked release would close, as a heap ordered by weight on the plan's day (highest first), then deployment id,
    advisory id. Each entry is `(-weight, deployment_id, advisory_id, pk, running position,
    mask of newer closing releases)`. Past the plan's hard stop the scan ends early once its
    rows cover `need` distinct (deployment, package) pairs not in `used` (the order beyond that
    is approximate, the plan stays lawful)."""
    state, day = view.state, view.day
    advisories, rows, table, covered = state.advisories, [], {}, 0
    accepted = state.accepted_until if state.acceptances else None
    for deployment in view.eligible():
        if need and covered >= need and view.over():
            break
        deployment_id, criticality = deployment.deployment_id, deployment.criticality
        packages = set()
        held = state.by_deployment[deployment_id]
        view.tick(1 + len(held))
        for exposure in held.values():
            advisory_id = exposure.advisory_id
            if accepted is not None and accepted(deployment_id, advisory_id, day) is not None:
                continue                     # accepted on the plan's day: left off the list
            entry = table.get(advisory_id)
            if entry is None:
                advisory = advisories[advisory_id]
                index = package_index(state, advisory.pk)
                exploited = advisory.exploited_day is not None and advisory.exploited_day <= day
                entry = table[advisory_id] = (index, index.closers(advisory),
                                              advisory.severity * (10 if exploited else 1))
            at = entry[0].pos[exposure.key]
            newer = entry[1] >> (at + 1)
            if not newer:
                continue
            weight = criticality * entry[2]
            if day > exposure.fix_by:
                weight *= 5
            packages.add(exposure.pk)
            rows.append((-weight, deployment_id, advisory_id, exposure.pk, at, newer))
        covered += sum(1 for pk in packages if (deployment_id, pk) not in used)
    heapq.heapify(rows)
    return rows
