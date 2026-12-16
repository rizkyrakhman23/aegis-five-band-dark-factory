"""The plan-making policy: which upgrades go on a day's plan (spec sections 1, 10 and 14).

This module is the only place that decides *which* upgrades are chosen. It reads the fleet
through `PlanView` and returns upgrades as dicts `{"deployment_id", "package", "version"}`.
`choose_plan` then enforces rules 3 and 4 on whatever a policy returns (`finish`), so a policy
can be swapped in by replacing `PLAN_POLICY` without touching the API or the storage.

Contract of a policy: `policy(view: PlanView) -> list[dict]`, pure and deterministic (a replay
never recomputes a plan, but the same fleet must yield the same plan), and fast: the whole
request has 1 s. Every policy must stay inside `view.late()`: past the plan budget it returns
what it has, and `finish` completes the plan with the cheap baseline ranking.

Cost control (spec data ceiling: 300 deployments x 30 packages, 600 advisories, ~50k exposures):
closure questions go through `releases.PackageIndex` bit masks, never a scan of every release;
V4 ranks groups by a cheap upper bound and stops evaluating as soon as no remaining group can
reach the slots-th best score (exact, not a heuristic); and the budget below caps the rest.
"""
from __future__ import annotations

import heapq
import time
from typing import Callable, Optional

from .releases import package_index
from .versions import vkey

PLAN_BUDGET = 0.10      # seconds the policy may spend before `finish` takes over
PLAN_HARD_STOP = 0.15   # seconds after which even the baseline scan settles for enough rows


class PlanView:
    """A read-only view of the fleet for the plan of `day` with `slots` upgrades."""

    def __init__(self, state, day: int, slots: int, budget: float = PLAN_BUDGET,
                 hard: float = PLAN_HARD_STOP):
        self.state, self.day, self.slots = state, day, slots
        started = time.monotonic()
        self.deadline, self.stop = started + budget, started + hard

    def late(self) -> bool:
        """Whether the policy's time budget for this plan is spent."""
        return time.monotonic() > self.deadline

    def over(self) -> bool:
        """Whether the plan's hard stop has passed: finish with whatever is at hand."""
        return time.monotonic() > self.stop

    def windowed(self) -> list:
        """Deployments whose windows include the plan's day, by deployment id."""
        weekday = self.day % 7
        return [d for _, d in sorted(self.state.deployments.items()) if weekday in d.windows]

    def exposures_of(self, deployment_id: str):
        """The open exposures of a deployment (do not change the fleet while iterating)."""
        return self.state.by_deployment[deployment_id].values()

    def advisory(self, advisory_id: str):
        """An advisory by id."""
        return self.state.advisories[advisory_id]


def check_upgrades(state, day: int, slots: int, upgrades: list) -> Optional[str]:
    """Rule 3 of spec section 1: why `upgrades` may not be a plan for `day`, or None."""
    if len(upgrades) > slots:
        return "more upgrades than slots"
    seen = set()
    for upgrade_ in upgrades:
        deployment = state.deployments.get(upgrade_.get("deployment_id"))
        package, version = upgrade_.get("package"), upgrade_.get("version")
        if deployment is None or day % 7 not in deployment.windows:
            return "deployment outside its windows"
        running = deployment.running.get(package)
        if running is None:
            return "package not running"
        if (package, version) not in state.released or vkey(version) <= vkey(running):
            return "not a released newer version"
        if (deployment.deployment_id, package) in seen:
            return "deployment and package upgraded twice"
        seen.add((deployment.deployment_id, package))
    return None


def upgrade(deployment_id: str, package: str, version: str) -> dict:
    """One planned upgrade as it appears in a plan."""
    return {"deployment_id": deployment_id, "package": package, "version": version}


def candidates(view: PlanView, need: int = 0, used=frozenset()) -> list:
    """Every open exposure on a windowed deployment that some newer release would close, as a
    heap ordered by weight on the plan's day (highest first), then deployment id, advisory id.
    Each entry is `(-weight, deployment_id, advisory_id, package, oldest closing version text)`.
    Past the plan's hard stop the scan ends early once its rows cover `need` distinct
    (deployment, package) pairs not in `used` (the order beyond that is approximate, the plan
    stays lawful)."""
    state, day = view.state, view.day
    advisories, rows, table, covered = state.advisories, [], {}, 0
    for deployment in view.windowed():
        if need and covered >= need and view.over():
            break
        deployment_id, criticality = deployment.deployment_id, deployment.criticality
        packages = set()
        for exposure in state.by_deployment[deployment_id].values():
            advisory_id = exposure.advisory_id
            entry = table.get(advisory_id)
            if entry is None:
                advisory = advisories[advisory_id]
                index = package_index(state, advisory.package)
                exploited = advisory.exploited_day is not None and advisory.exploited_day <= day
                entry = table[advisory_id] = (index, index.outside(advisory),
                                              advisory.severity * (10 if exploited else 1))
            index = entry[0]
            at = index.pos[exposure.version]
            newer = entry[1] >> (at + 1)
            if not newer:
                continue
            weight = criticality * entry[2]
            if day > exposure.fix_by:
                weight *= 5
            packages.add(exposure.package)
            rows.append((-weight, deployment_id, advisory_id, exposure.package,
                         index.texts[at + (newer & -newer).bit_length()]))
        covered += sum(1 for package in packages if (deployment_id, package) not in used)
    heapq.heapify(rows)
    return rows


def baseline(view: PlanView) -> list:
    """The starting policy of spec section 14."""
    return finish(view, [])


def finish(view: PlanView, chosen: list) -> list:
    """Make `chosen` obey rules 3 and 4: drop what rule 3 forbids, then add baseline-ranked
    upgrades while slots remain and some upgrade would still close an exposure."""
    kept, used = [], set()
    for item in chosen:
        pair = (item["deployment_id"], item["package"])
        if pair not in used and len(kept) < view.slots and \
                check_upgrades(view.state, view.day, view.slots, [item]) is None:
            kept.append(upgrade(*pair, item["version"]))
            used.add(pair)
    if len(kept) < view.slots:
        rows = candidates(view, view.slots - len(kept), used)
        while rows and len(kept) < view.slots:
            _weight, deployment_id, _advisory_id, package, version = heapq.heappop(rows)
            if (deployment_id, package) not in used:
                kept.append(upgrade(deployment_id, package, version))
                used.add((deployment_id, package))
    return kept


def days_until_next_window(deployment, day: int) -> int:
    """The smallest k in 1..7 with (day + k) % 7 in the deployment's windows."""
    return next(k for k in range(1, 8) if (day + k) % 7 in deployment.windows)


# --- V4: exact delay cost --------------------------------------------------------------
# Tunables, kept as module constants so the policy is reproducible.
EXPLOIT_Q = 0.5          # P(not yet exploited advisory gets exploited) = min(1, likelihood/1000*Q)
EXTRA_DAYS = 5           # days counted beyond the gap to the deployment's next window
PROPHYLAXIS = True       # spend slots left after closing exposures on moving packages to newest


def _exploit_factor(advisory, day: int) -> float:
    """The x10 factor of an advisory's weight on `day`, as an expectation if not yet exploited."""
    if advisory.exploited_day is not None:
        return 10.0 if advisory.exploited_day <= day else 1.0
    return 1.0 + 9.0 * min(1.0, advisory.likelihood / 1000.0 * EXPLOIT_Q)


def v4(view: PlanView) -> list:
    """Rank (deployment, package) groups by the loss accrued until the deployment's next window
    (plus EXTRA_DAYS) if the group is not upgraded today, with a x5 step after an exposure's
    fix-by day and the expected x10 of exploitation. A group's target is the newest release
    that closes the most of that cost.

    Pass 1 prices every open exposure that a newer release could close and sums a group's cost
    (an upper bound on what any target of the group can close). Pass 2 evaluates groups from the
    highest bound down and stops when the slots-th best score beats every remaining bound, so
    the answer is the exact top `slots` without pricing every release of every group."""
    state, day, slots = view.state, view.day, view.slots
    advisories, table, groups = state.advisories, {}, []
    for deployment in view.windowed():
        if view.late():
            return []
        deployment_id, criticality = deployment.deployment_id, deployment.criticality
        days = days_until_next_window(deployment, day) + EXTRA_DAYS
        horizon, packages = day + days, {}
        for exposure in state.by_deployment[deployment_id].values():
            advisory_id = exposure.advisory_id
            entry = table.get(advisory_id)
            if entry is None:
                advisory = advisories[advisory_id]
                index = package_index(state, advisory.package)
                entry = table[advisory_id] = (index, index.outside(advisory), advisory.severity,
                                              _exploit_factor(advisory, day))
            index = entry[0]
            first = index.pos[exposure.version] + 1
            newer = entry[1] >> first
            if not newer:
                continue
            late_from = exposure.fix_by + 1
            late_days = horizon - (late_from if late_from > day else day)
            cost = criticality * entry[2] * entry[3] * (days + 4 * late_days if late_days > 0
                                                         else days)
            package = exposure.package
            group = packages.get(package)
            if group is None:
                group = packages[package] = [0.0, deployment_id, package, index, first, []]
            group[0] += cost
            group[5].append((cost, newer))
        groups.extend(packages.values())
    groups.sort(key=lambda g: -g[0])
    ranked, best = [], []
    for n, (bound, deployment_id, package, index, first, items) in enumerate(groups):
        if len(best) >= slots and bound < best[0]:
            break
        if not n & 15 and view.late():
            break
        closed = [0.0] * (index.count - first)
        for cost, newer in items:
            while newer:
                low = newer & -newer
                closed[low.bit_length() - 1] += cost
                newer ^= low
        top = max(closed)
        if top <= 0:
            continue
        target = len(closed) - 1 - closed[::-1].index(top)       # the newest of the best
        ranked.append((-top, deployment_id, package, index.texts[first + target]))
        if len(best) < slots:
            heapq.heappush(best, top)
        else:
            heapq.heappushpop(best, top)
    ranked.sort()
    chosen = [upgrade(d, p, v) for _cost, d, p, v in ranked[:slots]]
    if PROPHYLAXIS and len(chosen) < slots and not view.late():
        chosen += _prophylactic(view, {(u["deployment_id"], u["package"]) for u in chosen},
                                slots - len(chosen))
    return chosen


def _prophylactic(view: PlanView, used: set, room: int) -> list:
    """Slots no open exposure needs: move running packages to the newest release that opens no
    exposure, most critical deployment first, so later advisories find them already fixed."""
    state = view.state
    safe: dict = {}
    pool = []
    for deployment in view.windowed():
        if view.late():
            break
        for package, version in deployment.running.items():
            if (deployment.deployment_id, package) in used:
                continue
            index = package_index(state, package)
            if not index.count or index.keys[-1] <= vkey(version):
                continue
            if package not in safe:
                last = index.count - 1
                safe[package] = all(index.outside(state.advisories[a]) >> last & 1
                                    for a in state.by_package.get(package, ()))
            if safe[package]:
                pool.append((-deployment.criticality, deployment.deployment_id, package,
                             index.texts[-1]))
    pool.sort()
    return [upgrade(d, p, v) for _c, d, p, v in pool[:room]]


# The active policy. `finish` still guards it (rules 3 and 4).
PLAN_POLICY: Callable[[PlanView], list] = v4


def choose_plan(state, day: int, slots: int, policy: Optional[Callable] = None) -> list:
    """The plan for `day`: the policy's choice made lawful by `finish`."""
    if not slots:
        return []
    view, policy = PlanView(state, day, slots), policy or PLAN_POLICY
    chosen = policy(view)
    return chosen if policy is baseline else finish(view, chosen)
