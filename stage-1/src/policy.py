"""The plan-making policy: which upgrades go on a day's plan (spec sections 1, 10 and 14).

This module is the only place that decides *which* upgrades are chosen. It reads the fleet
through `PlanView` and returns upgrades as dicts `{"deployment_id", "package", "version"}`.
`domain.plan` then enforces rules 3 and 4 on whatever a policy returns (`finish`), so a policy
can be swapped in by replacing `PLAN_POLICY` without touching the API or the storage.

Contract of a policy: `policy(view: PlanView) -> list[dict]`, pure and deterministic (a replay
never recomputes a plan, but the same fleet must yield the same plan), and fast: the whole
request has 1 s, so budget well under 250 ms.
"""
from __future__ import annotations

import bisect
from typing import Callable, Optional

from .versions import inside, vkey

_MAX_TEXT = "\U0010ffff"


class PlanView:
    """A read-only view of the fleet for the plan of `day` with `slots` upgrades."""

    def __init__(self, state, day: int, slots: int):
        self.state, self.day, self.slots = state, day, slots
        self._first: dict = {}

    # --- the fleet -----------------------------------------------------------------------

    def windowed(self) -> list:
        """Deployments whose windows include the plan's day, by deployment id."""
        weekday = self.day % 7
        return [d for _, d in sorted(self.state.deployments.items()) if weekday in d.windows]

    def exposures_of(self, deployment_id: str) -> list:
        """The open exposures of a deployment (arbitrary order)."""
        return list(self.state.by_deployment[deployment_id].values())

    def advisory(self, advisory_id: str):
        """An advisory by id."""
        return self.state.advisories[advisory_id]

    def advisories_for(self, package: str) -> list:
        """Every published advisory about `package`, in publication order."""
        return [self.state.advisories[a] for a in self.state.by_package.get(package, ())]

    def weight(self, exposure) -> int:
        """The exposure's weight on the plan's day (spec section 11)."""
        return self.state.weight(exposure, self.day)

    # --- the releases ----------------------------------------------------------------------

    def newer(self, package: str, version) -> list:
        """Released `(version tuple, text)` of `package` strictly newer than the version
        tuple `version`, oldest first."""
        releases = self.state.releases.get(package, [])
        return releases[bisect.bisect_right(releases, (version, _MAX_TEXT)):]

    def closers(self, exposure) -> list:
        """Released versions newer than the one running that lie outside every range of the
        exposure's advisory, oldest first: each would close the exposure."""
        ranges = self.state.advisories[exposure.advisory_id].parsed
        return [(v, t) for v, t in self.newer(exposure.package, vkey(exposure.version))
                if not inside(v, ranges)]

    def first_closer(self, exposure) -> Optional[str]:
        """The oldest released version newer than the one running that lies outside every
        range of the exposure's advisory (the text of it), or None: what the baseline picks.
        Memoised per plan: many deployments run the same versions."""
        key = (exposure.advisory_id, exposure.version)
        try:
            return self._first[key]
        except KeyError:
            pass
        ranges = self.state.advisories[exposure.advisory_id].parsed
        found = None
        for v, text in self.newer(exposure.package, vkey(exposure.version)):
            if not inside(v, ranges):
                found = text
                break
        self._first[key] = found
        return found

    def holds(self, package: str, version) -> list:
        """Ids of the advisories a deployment running `package` at the version tuple
        `version` would be exposed to."""
        return [a for a in self.state.by_package.get(package, ())
                if inside(version, self.state.advisories[a].parsed)]


def check_upgrades(state, day: int, slots: int, upgrades: list) -> Optional[str]:
    """Rule 3 of spec section 1: why `upgrades` may not be a plan for `day`, or None."""
    if len(upgrades) > slots:
        return "more upgrades than slots"
    seen = set()
    for upgrade in upgrades:
        deployment = state.deployments.get(upgrade.get("deployment_id"))
        package, version = upgrade.get("package"), upgrade.get("version")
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


def candidates(view: PlanView) -> list:
    """Every open exposure on a windowed deployment that some newer release would close,
    ranked by weight on the plan's day, highest first; ties by deployment id, advisory id.
    Each entry is `(weight, deployment_id, advisory_id, package, oldest closing version text)`."""
    ranked = []
    for deployment in view.windowed():
        for exposure in view.exposures_of(deployment.deployment_id):
            closer = view.first_closer(exposure)
            if closer is not None:
                ranked.append((-view.weight(exposure), deployment.deployment_id,
                               exposure.advisory_id, exposure.package, closer))
    ranked.sort()
    return ranked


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
    for _weight, deployment_id, _advisory_id, package, version in candidates(view):
        if len(kept) >= view.slots:
            break
        if (deployment_id, package) not in used:
            kept.append(upgrade(deployment_id, package, version))
            used.add((deployment_id, package))
    return kept


def days_until_next_window(deployment, day: int) -> int:
    """The smallest k in 1..7 with (day + k) % 7 in the deployment's windows."""
    return next(k for k in range(1, 8) if (day + k) % 7 in deployment.windows)


def v3(view: PlanView) -> list:
    """Group-closure policy: per (deployment, package) pick the released version that closes
    the most weight (oldest on a tie), rank groups by that weight scaled for how long until the
    deployment's next window, how close its exposures are to the fix-by cliff, and how likely
    exploitation is, then take them greedily. `finish` fills any slots left (rule 4)."""
    day = view.day
    ranked = []
    for deployment in view.windowed():
        groups: dict = {}
        for exposure in view.exposures_of(deployment.deployment_id):
            groups.setdefault(exposure.package, []).append(exposure)
        gap = days_until_next_window(deployment, day)
        window_factor = 1 + 0.3 * (gap - 1) / 6
        for package, exposures in groups.items():
            running = vkey(exposures[0].version)
            scored = [(view.weight(e), view.advisory(e.advisory_id), e) for e in exposures]
            best_version, best_weight = None, 0
            for version, text in view.newer(package, running):
                closed = sum(w for w, adv, _ in scored if not inside(version, adv.parsed))
                if closed > best_weight:
                    best_version, best_weight = text, closed
            if best_version is None:
                continue
            cliff = exploit = 0.0
            for _w, adv, exposure in scored:
                left = exposure.fix_by - day + 1
                if left <= 7:
                    cliff = max(cliff, 1.5 * (8 - max(0, left)) / 7)
                if adv.exploited_day is not None and adv.exploited_day <= day:
                    exploit = 1.0
                else:
                    exploit = max(exploit, min(1.0, adv.likelihood / 1000 * 5))
            priority = best_weight * window_factor * (1 + cliff + exploit)
            ranked.append((-priority, deployment.deployment_id, package, best_version))
    ranked.sort()
    return [upgrade(d, p, v) for _prio, d, p, v in ranked[:view.slots]]


# The active policy. `finish` still guards it (rules 3 and 4).
PLAN_POLICY: Callable[[PlanView], list] = v3


def choose_plan(state, day: int, slots: int, policy: Optional[Callable] = None) -> list:
    """The plan for `day`: the policy's choice made lawful by `finish`."""
    if not slots:
        return []
    view, policy = PlanView(state, day, slots), policy or PLAN_POLICY
    chosen = policy(view)
    return chosen if policy is baseline else finish(view, chosen)
