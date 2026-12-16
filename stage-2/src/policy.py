"""The plan-making policy: which upgrades go on a day's plan (stage-1 §1, §10, §14 and the
stage-2 "Plans", "Yanked releases" and "Freezes" rules).

This module is the only place that decides *which* upgrades are chosen. It reads the fleet
through `PlanView` and returns upgrades as dicts
`{"deployment_id", "ecosystem", "package", "version"}`. `choose_plan` then enforces rules 3 and
4 on whatever a policy returns (`finish`), so a policy can be swapped in by replacing
`PLAN_POLICY` without touching the API or the storage.

Contract of a policy: `policy(view: PlanView) -> list[dict]`, pure and deterministic (a replay
never recomputes a plan, but the same fleet must yield the same plan), and fast: the whole
request has 1 s. Every policy must stay inside `view.late()`: past the plan budget it returns
what it has, and `finish` completes the plan with the cheap baseline ranking.

Slots: upgrades of one non-`plain` package to one version share a slot, whatever the number of
deployments; every `plain` upgrade takes a slot of its own (`slot_cost`).

Cost control (data ceiling: 300 deployments x 30 packages, 600 advisories, ~50k exposures):
closure questions go through `releases.PackageIndex` bit masks over precomputed version keys,
never a scan of every release, and the budget below caps the rest.
"""
from __future__ import annotations

import heapq
import time
from typing import Callable, Optional

from .releases import package_index
from .versions import ECOSYSTEMS, parse_version, vkey

PLAN_BUDGET = 0.10      # seconds the policy may spend before `finish` takes over
PLAN_HARD_STOP = 0.15   # seconds after which even the baseline scan settles for enough rows
LOOKAHEAD = 70          # days searched for a deployment's next free patch day


class PlanView:
    """A read-only view of the fleet for the plan of `day` with `slots` slots."""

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


def upgrade(deployment_id: str, pk: tuple, version: str) -> dict:
    """One planned upgrade as it appears in a plan."""
    return {"deployment_id": deployment_id, "ecosystem": pk[0], "package": pk[1],
            "version": version}


def slot_cost(upgrades) -> int:
    """The slots `upgrades` take: one per `plain` upgrade, one per (package, version) of the
    other ecosystems."""
    plain, shared = 0, set()
    for item in upgrades:
        if item["ecosystem"] == "plain":
            plain += 1
        else:
            shared.add((item["ecosystem"], item["package"], vkey(item["ecosystem"],
                                                                 item["version"])))
    return plain + len(shared)


def lawful(state, day: int, item) -> Optional[tuple]:
    """`(package, version key)` when `item` alone satisfies rule 3 (a released, unyanked,
    newer version of a package the deployment runs, on a day it may be upgraded), else None."""
    if not isinstance(item, dict):
        return None
    deployment = state.deployments.get(item.get("deployment_id"))
    ecosystem, name, text = item.get("ecosystem"), item.get("package"), item.get("version")
    if deployment is None or ecosystem not in ECOSYSTEMS or not deployment.eligible(day):
        return None
    pk = (ecosystem, name)
    running = deployment.running.get(pk)
    key = parse_version(ecosystem, text)
    if running is None or key is None or (pk, key) not in state.released \
            or key in state.yanked.get(pk, ()) or key <= running[1]:
        return None
    return pk, key


def check_upgrades(state, day: int, slots: int, upgrades: list) -> Optional[str]:
    """Rule 3: why `upgrades` may not be a plan for `day`, or None."""
    seen = set()
    for item in upgrades:
        found = lawful(state, day, item)
        if found is None:
            return "not a lawful upgrade"
        pair = (item["deployment_id"], found[0])
        if pair in seen:
            return "deployment and package upgraded twice"
        seen.add(pair)
    if slot_cost(upgrades) > slots:
        return "more slots than the plan has"
    return None


def candidates(view: PlanView, need: int = 0, used=frozenset()) -> list:
    """Every open exposure on an eligible deployment that some newer, unyanked release would
    close, as a heap ordered by weight on the plan's day (highest first), then deployment id,
    advisory id. Each entry is `(-weight, deployment_id, advisory_id, pk, running position,
    mask of newer closing releases)`. Past the plan's hard stop the scan ends early once its
    rows cover `need` distinct (deployment, package) pairs not in `used` (the order beyond that
    is approximate, the plan stays lawful)."""
    state, day = view.state, view.day
    advisories, rows, table, covered = state.advisories, [], {}, 0
    for deployment in view.eligible():
        if need and covered >= need and view.over():
            break
        deployment_id, criticality = deployment.deployment_id, deployment.criticality
        packages = set()
        for exposure in state.by_deployment[deployment_id].values():
            advisory_id = exposure.advisory_id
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


def baseline(view: PlanView) -> list:
    """The starting policy of stage-1 §14 as stage 2 words it."""
    return finish(view, [])


def finish(view: PlanView, chosen: list) -> list:
    """Make `chosen` obey rules 3 and 4: drop what rule 3 forbids, then walk the exposures by
    weight, adding for each the oldest closing version that keeps the plan within its slots
    (upgrades to a version the plan already takes are free), until the list ends."""
    state, slots = view.state, view.slots
    kept, used, groups, spent = [], set(), set(), 0
    for item in chosen:
        found = lawful(state, view.day, item)
        if found is None:
            continue
        pair = (item["deployment_id"], found[0])
        cost = _cost(found, groups)
        if pair in used or spent + cost > slots:
            continue
        kept.append(upgrade(pair[0], found[0], state.released[found]))
        used.add(pair)
        spent += cost
        if found[0][0] != "plain":
            groups.add(found)
    free_only = False
    rows = candidates(view, slots - spent, used)
    while rows:
        if spent >= slots and not groups:
            break
        _weight, deployment_id, _advisory_id, pk, at, newer = heapq.heappop(rows)
        if (deployment_id, pk) in used or (free_only and pk[0] == "plain"):
            continue
        index = state.indexes[pk]
        while newer:
            low = newer & -newer
            j = at + low.bit_length()
            found = (pk, index.keys[j])
            cost = _cost(found, groups)
            if spent + cost <= slots:
                kept.append(upgrade(deployment_id, pk, index.texts[j]))
                used.add((deployment_id, pk))
                spent += cost
                if pk[0] != "plain":
                    groups.add(found)
                break
            newer ^= low
        if spent >= slots:
            free_only = True
    return kept


def _cost(found: tuple, groups: set) -> int:
    """Slots an upgrade to `found` (package, version key) adds to a plan holding `groups`."""
    return 0 if found[0][0] != "plain" and found in groups else 1


# --- V5: greedy slot groups priced by the loss they avoid -----------------------------------
# Tunables, kept as module constants so the policy is reproducible.
EXPLOIT_Q = 0.5          # P(not yet exploited advisory gets exploited) = min(1, likelihood/1000*Q)
EXTRA_DAYS = 5           # days counted beyond the gap to the deployment's next free day
LATE_STEP = 4            # extra weight factor (x5 in total) once an exposure is past fix-by
PROPHYLAXIS = True       # spend slots left after closing exposures on moving packages to newest


def _exploit_factor(advisory, day: int) -> float:
    """The x10 factor of an advisory's weight on `day`, as an expectation if not yet exploited."""
    if advisory.exploited_day is not None:
        return 10.0 if advisory.exploited_day <= day else 1.0
    return 1.0 + 9.0 * min(1.0, advisory.likelihood / 1000.0 * EXPLOIT_Q)


class _Package:  # pylint: disable=too-few-public-methods
    """What the plan needs to know about one package: its index, the advisories on it with
    the releases each covers, the candidate targets and the newest release nothing covers."""

    __slots__ = ("pk", "index", "risks", "targets", "clean")

    def __init__(self, state, pk: tuple, day: int):
        self.pk = pk
        self.index = package_index(state, pk)
        index, full_inside, starts = self.index, 0, 0
        self.risks = []                  # (advisory id, mask of releases inside, weight unit)
        for advisory_id in state.by_package.get(pk, ()):
            advisory = state.advisories[advisory_id]
            inside = index.full & ~index.outside(advisory)
            full_inside |= inside
            closers = index.closers(advisory)
            starts |= closers & ~(closers << 1)       # first release of each closing run
            self.risks.append((advisory_id, inside,
                               advisory.severity * _exploit_factor(advisory, day)))
        live = index.live
        clean = live & ~full_inside
        self.clean = clean.bit_length() - 1 if clean else -1
        targets = starts & live
        if live:
            targets |= 1 << (live.bit_length() - 1)
        if clean:
            targets |= 1 << (clean.bit_length() - 1)
        self.targets = _bits(targets)


def _bits(mask: int) -> list:
    """The positions of the set bits of `mask`, ascending."""
    found = []
    while mask:
        low = mask & -mask
        found.append(low.bit_length() - 1)
        mask ^= low
    return found


class _Group:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """One deployment's running package: the exposures a newer release could close, each with
    its delay cost and the mask of releases that close it."""

    __slots__ = ("deployment_id", "pk", "first", "items", "exposed", "weight", "days")

    def __init__(self, deployment_id: str, pk: tuple, first: int, weight: int, days: int):
        self.deployment_id, self.pk, self.first = deployment_id, pk, first
        self.items, self.exposed = [], set()
        self.weight, self.days = weight, days     # criticality, horizon in days


def _gain(group: _Group, package: _Package, j: int) -> float:
    """The loss avoided by moving `group` to release `j`, net of the exposures it would open."""
    gain = 0.0
    for cost, mask in group.items:
        if mask >> j & 1:
            gain += cost
    if gain <= 0.0:
        return 0.0
    for advisory_id, inside, unit in package.risks:
        if inside >> j & 1 and advisory_id not in group.exposed:
            gain -= group.weight * group.days * unit
    return gain if gain > 0.0 else 0.0


def v5(view: PlanView) -> list:  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    """Pick the slots that avoid the most loss. A (deployment, package) is priced by the loss
    accrued until the deployment's next free patch day (plus EXTRA_DAYS) if it is not upgraded
    today: weight x days, with a x5 step after an exposure's fix-by day and the expected x10 of
    exploitation. An upgrade of a `plain` package costs a slot of its own; for the other
    ecosystems a slot is a (package, version) that any number of deployments may join, so slots
    are chosen greedily by marginal avoided loss (exact lazy greedy: the marginal only falls as
    deployments get covered). Spare slots then move packages to the newest release that opens
    no exposure."""
    state, day, slots = view.state, view.day, view.slots
    packages: dict = {}
    groups: list = []
    by_pk: dict = {}
    for deployment in view.eligible():
        if view.late():
            return []
        deployment_id, criticality = deployment.deployment_id, deployment.criticality
        days = view.gap(deployment) + EXTRA_DAYS
        horizon, mine = day + days, {}
        for exposure in state.by_deployment[deployment_id].values():
            pk = exposure.pk
            package = packages.get(pk)
            if package is None:
                package = packages[pk] = _Package(state, pk, day)
            advisory = state.advisories[exposure.advisory_id]
            index = package.index
            first = index.pos[exposure.key] + 1
            closers = index.closers(advisory) >> first << first
            group = mine.get(pk)
            if group is None:
                group = mine[pk] = _Group(deployment_id, pk, first, criticality, days)
            group.exposed.add(exposure.advisory_id)
            if not closers:
                continue
            late_from = exposure.fix_by + 1
            late_days = horizon - (late_from if late_from > day else day)
            cost = criticality * advisory.severity * _exploit_factor(advisory, day) * (
                days + LATE_STEP * late_days if late_days > 0 else days)
            group.items.append((cost, closers))
        for group in mine.values():
            if group.items:
                groups.append(group)
                by_pk.setdefault(group.pk, []).append(group)
    if not groups:
        return _prophylactic(view, packages, {}, slots) if PROPHYLAXIS else []

    heap, shared = [], {}
    for pk, members in sorted(by_pk.items()):
        package = packages[pk]
        if pk[0] == "plain":
            for group in members:
                best, target = 0.0, -1
                for j in package.targets:
                    if j >= group.first:
                        gain = _gain(group, package, j)
                        if gain > 0.0 and gain >= best:
                            best, target = gain, j
                if target >= 0:
                    heap.append((-best, 0, group.deployment_id, pk, target))
        else:
            for j in package.targets:
                table = []
                for number, group in enumerate(members):
                    if j >= group.first:
                        gain = _gain(group, package, j)
                        if gain > 0.0:
                            table.append((number, gain))
                if table:
                    shared[(pk, j)] = table
                    heap.append((-sum(g for _, g in table), 1, "", pk, j))
    heapq.heapify(heap)

    current: dict = {}                       # group -> (gain, target) it is assigned so far
    chosen_groups: list = []
    taken = 0
    while heap and taken < slots:
        if view.late():
            break
        negative, kind, deployment_id, pk, j = heapq.heappop(heap)
        if kind == 0:                        # a plain upgrade: its value never changes
            chosen_groups.append((pk, j, deployment_id))
            taken += 1
            continue
        members = by_pk[pk]
        table = shared[(pk, j)]
        marginal = sum(max(0.0, gain - current.get(members[number], (0.0, 0))[0])
                       for number, gain in table)
        if marginal <= 0.0:
            continue
        if heap and -marginal > heap[0][0]:  # no longer the best: price it again later
            heapq.heappush(heap, (-marginal, kind, deployment_id, pk, j))
            continue
        for number, gain in table:
            group = members[number]
            if gain > current.get(group, (0.0, 0))[0]:
                current[group] = (gain, j)
        chosen_groups.append((pk, j, ""))
        taken += 1

    chosen = []
    for pk, j, deployment_id in chosen_groups:
        if deployment_id:
            chosen.append(upgrade(deployment_id, pk, packages[pk].index.texts[j]))
    for group, (_gain_value, j) in current.items():
        chosen.append(upgrade(group.deployment_id, group.pk, packages[group.pk].index.texts[j]))
    if PROPHYLAXIS and taken < slots and not view.late():
        used = {(u["deployment_id"], (u["ecosystem"], u["package"])) for u in chosen}
        spent_groups = {(u["ecosystem"], u["package"], u["version"]) for u in chosen
                        if u["ecosystem"] != "plain"}
        chosen += _prophylactic(view, packages, used, slots - slot_cost(chosen),
                                spent_groups)
    chosen.sort(key=lambda u: (u["deployment_id"], u["ecosystem"], u["package"]))
    return chosen


def _prophylactic(view: PlanView, packages: dict, used, room: int, spent_groups=frozenset()) -> list:
    """Slots no open exposure needs: move running packages to the newest release that opens no
    exposure, the most critical deployments first, so later advisories find them already
    fixed. A shared slot is worth the criticality of everyone who joins it."""
    state = view.state
    if room <= 0:
        return []
    options: dict = {}                       # (pk, target) -> [(criticality, deployment id)]
    singles = []
    for deployment in view.eligible():
        if view.late():
            break
        for pk, running in deployment.running.items():
            if (deployment.deployment_id, pk) in used:
                continue
            package = packages.get(pk)
            if package is None:
                package = packages[pk] = _Package(state, pk, view.day)
            target = package.clean
            if target < 0 or package.index.keys[target] <= running[1]:
                continue
            if pk[0] == "plain":
                singles.append((-deployment.criticality, deployment.deployment_id, pk, target))
            else:
                options.setdefault((pk, target), []).append(
                    (deployment.criticality, deployment.deployment_id))
    pool = [(-sum(c for c, _ in members), "", pk, target)
            for (pk, target), members in options.items()]
    pool += singles
    pool.sort()
    result = []
    for _value, deployment_id, pk, target in pool:
        text = packages[pk].index.texts[target]
        if deployment_id:
            if room <= 0:
                continue
            room -= 1
            result.append(upgrade(deployment_id, pk, text))
            continue
        if (pk[0], pk[1], text) not in spent_groups:   # a version the plan already takes is free
            if room <= 0:
                continue
            room -= 1
        for _c, member in options[(pk, target)]:
            result.append(upgrade(member, pk, text))
    return result


# The active policy. `finish` still guards it (rules 3 and 4).
PLAN_POLICY: Callable[[PlanView], list] = v5


def choose_plan(state, day: int, slots: int, policy: Optional[Callable] = None) -> list:
    """The plan for `day`: the policy's choice made lawful by `finish`."""
    if not slots:
        return []
    view, policy = PlanView(state, day, slots), policy or PLAN_POLICY
    chosen = policy(view)
    return chosen if policy is baseline else finish(view, chosen)
