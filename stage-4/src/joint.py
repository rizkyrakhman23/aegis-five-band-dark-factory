"""The active plan policy, "joint": loss-priced slot groups, then one dependency bundle.

A policy only *proposes* upgrades; `policy.finish` keeps what rules 3 and 4 allow and completes
the plan, so nothing here can break either rule. Everything is deterministic: work is metered
in `PlanView` units, never by the clock.

1. `priced_greedy` prices each (deployment, package) by the loss an upgrade avoids until the
   deployment's next free patch day: the exact sum, day by day, of the weights (stage-1 §11, with
   the x5 overdue and x10 exploited steps landing on their days) of the open exposures it
   closes, net of the exposures the new version would open. Slots are then chosen greedily by
   marginal avoided loss. An upgrade of a `plain` package takes a slot of its own; for the other
   ecosystems a slot is a (package, version) that any number of deployments may join, so
   marginals are re-priced lazily as deployments are covered. Spare slots move packages to the
   newest release that opens no exposure.
2. `joint` then adds at most one *bundle*: the smallest set of one deployment's upgrades that
   rule 3 allows together and that closes an exposure no single upgrade can (a library plus the
   clients that pin it), the one with the most avoided loss per slot among those that fit.
"""
from __future__ import annotations

import heapq

from .planning import Planner, _Budget, slot_cost, upgrade
from .planview import PlanView, candidates
from .releases import package_index
from .versions import fix_days

BUNDLE_NODES = 500        # set-search nodes the bundle step may spend
BUNDLE_ROWS = 150          # exposures the bundle step may examine
EXPLOITED, OVERDUE = 10, 5


def _weight(criticality: int, severity: int, exploited_day, day: int, fix_by: int) -> int:
    """Stage-1 §11 weight of an open exposure on `day`."""
    value = criticality * severity
    if exploited_day is not None and exploited_day <= day:
        value *= EXPLOITED
    if day > fix_by:
        value *= OVERDUE
    return value


def _loss(criticality: int, severity: int, exploited_day, days: range, fix_by: int) -> int:
    """`sum(_weight(..., d, fix_by) for d in days)` without the loop: the weight only changes on
    the day the advisory is exploited and the day after `fix_by`."""
    first, end = days.start, days.stop
    count = end - first
    if count <= 0:
        return 0
    exploited = 0 if exploited_day is None else max(0, end - max(first, exploited_day))
    overdue = max(0, end - max(first, fix_by + 1))
    both = 0 if exploited_day is None else max(0, end - max(first, exploited_day, fix_by + 1))
    plain = count - exploited - overdue + both
    return criticality * severity * (plain + (exploited - both) * EXPLOITED
                                     + (overdue - both) * OVERDUE + both * EXPLOITED * OVERDUE)


def _unaccepted(state, exposure, days: range) -> range:
    """The days of `days` on which an acceptance does not cover the exposure (an exposure
    accepted on a day weighs nothing). Every acceptance began on or before the plan's day, so
    what an exposure is accepted for runs from the plan's day to its highest `until`."""
    if not state.acceptances:
        return days
    until = state.accepted_until(exposure.deployment_id, exposure.advisory_id, days.start)
    if until is None:
        return days
    return range(max(days.start, until + 1), max(days.stop, until + 1))


def _bits(mask: int) -> list:
    """The positions of the set bits of `mask`, ascending."""
    found = []
    while mask:
        low = mask & -mask
        found.append(low.bit_length() - 1)
        mask ^= low
    return found


class _Package:  # pylint: disable=too-few-public-methods
    """What the plan needs to know about one package: its index, the advisories on it with
    the releases each covers, the candidate targets and the newest release nothing covers."""

    __slots__ = ("pk", "index", "risks", "targets", "clean")

    def __init__(self, state, pk: tuple):
        self.pk = pk
        self.index = package_index(state, pk)
        index, full_inside, starts = self.index, 0, 0
        self.risks = []         # (advisory id, mask of releases inside, severity, exploited day)
        for advisory_id in state.by_package.get(pk, ()):
            advisory = state.advisories[advisory_id]
            inside = index.full & ~index.outside(advisory)
            full_inside |= inside
            closers = index.closers(advisory)
            starts |= closers & ~(closers << 1)       # first release of each closing run
            self.risks.append((advisory_id, inside, advisory.severity, advisory.exploited_day))
        live = index.live
        clean = live & ~full_inside
        self.clean = clean.bit_length() - 1 if clean else -1
        targets = starts & live
        if live:
            targets |= 1 << (live.bit_length() - 1)
        if clean:
            targets |= 1 << (clean.bit_length() - 1)
        self.targets = _bits(targets)


class _Group:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """One deployment's running package: the exposures a newer release could close, each with
    the loss it costs to leave it open until the next free patch day and the mask of releases
    that close it."""

    __slots__ = ("deployment_id", "pk", "first", "criticality", "horizon", "items", "exposed")

    def __init__(self, deployment_id: str, pk: tuple, first: int, criticality: int,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                 horizon: list):
        self.deployment_id, self.pk, self.first = deployment_id, pk, first
        self.criticality, self.horizon = criticality, horizon
        self.items, self.exposed = [], set()


def _gain(group: _Group, package: _Package, j: int, day: int) -> float:
    """The loss avoided by moving `group` to release `j`, net of the exposures it would open."""
    gain = 0.0
    for saved, mask in group.items:
        if mask >> j & 1:
            gain += saved
    if gain <= 0.0:
        return 0.0
    for advisory_id, inside, severity, exploited_day in package.risks:
        if inside >> j & 1 and advisory_id not in group.exposed:
            fix_by = day + fix_days(severity)
            gain -= _loss(group.criticality, severity, exploited_day, group.horizon, fix_by)
    return gain if gain > 0.0 else 0.0


def _prophylactic(view: PlanView, packages: dict, used, room: int,
                  spent_groups=frozenset()) -> list:
    """Slots no open exposure needs: move running packages to the newest release that opens no
    exposure, the most critical deployments first, so later advisories find them already
    fixed. A shared slot is worth the criticality of everyone who joins it."""
    state = view.state
    if room <= 0:
        return []
    options: dict = {}                       # (pk, target) -> [(criticality, deployment id)]
    singles = []
    for deployment in view.eligible():
        view.tick(1 + len(deployment.running))
        if view.late():
            break
        for pk, running in deployment.running.items():
            if (deployment.deployment_id, pk) in used:
                continue
            package = packages.get(pk)
            if package is None:
                package = packages[pk] = _Package(state, pk)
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


def priced_greedy(view: PlanView) -> list:  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    """Step 1: pick the slots that avoid the most loss (see the module docstring)."""
    state, day, slots = view.state, view.day, view.slots
    if not slots:
        return []
    packages: dict = {}
    groups: list = []
    by_pk: dict = {}
    for deployment in view.eligible():
        view.tick(1 + len(state.by_deployment[deployment.deployment_id]))
        if view.late():
            return []
        deployment_id, criticality = deployment.deployment_id, deployment.criticality
        horizon = range(day, day + view.gap(deployment))
        mine: dict = {}
        for exposure in state.by_deployment[deployment_id].values():
            pk = exposure.pk
            package = packages.get(pk)
            if package is None:
                package = packages[pk] = _Package(state, pk)
            advisory = state.advisories[exposure.advisory_id]
            index = package.index
            first = index.pos[exposure.key] + 1
            closers = index.closers(advisory) >> first << first
            group = mine.get(pk)
            if group is None:
                group = mine[pk] = _Group(deployment_id, pk, first, criticality, horizon)
            group.exposed.add(exposure.advisory_id)
            if not closers:
                continue
            saved = _loss(criticality, advisory.severity, advisory.exploited_day,
                          _unaccepted(state, exposure, horizon), exposure.fix_by)
            group.items.append((saved, closers))
        for group in mine.values():
            if group.items:
                groups.append(group)
                by_pk.setdefault(group.pk, []).append(group)
    if not groups:
        return _prophylactic(view, packages, {}, slots)

    heap, shared = [], {}
    for pk, members in sorted(by_pk.items()):
        package = packages[pk]
        if pk[0] == "plain":
            for group in members:
                best, target = 0.0, -1
                for j in package.targets:
                    if j >= group.first:
                        gain = _gain(group, package, j, day)
                        if gain > 0.0 and gain >= best:
                            best, target = gain, j
                if target >= 0:
                    heap.append((-best, 0, group.deployment_id, pk, target))
        else:
            for j in package.targets:
                table = []
                for number, group in enumerate(members):
                    if j >= group.first:
                        gain = _gain(group, package, j, day)
                        if gain > 0.0:
                            table.append((number, gain))
                if table:
                    shared[(pk, j)] = table
                    heap.append((-sum(g for _, g in table), 1, "", pk, j))
        view.tick(1 + len(members))
    heapq.heapify(heap)

    current: dict = {}                       # group -> (gain, target) it is assigned so far
    chosen_groups: list = []
    taken = 0
    while heap and taken < slots:
        view.tick()
        if view.late():
            break
        _negative, kind, deployment_id, pk, j = heapq.heappop(heap)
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
    chosen.sort(key=lambda u: (u["deployment_id"], u["ecosystem"], u["package"]))
    used = {(u["deployment_id"], (u["ecosystem"], u["package"])) for u in chosen}
    spent_groups = {(u["ecosystem"], u["package"], u["version"]) for u in chosen
                    if u["ecosystem"] != "plain"}
    room = slots - slot_cost(chosen)
    if room > 0 and not view.late():
        chosen.extend(_prophylactic(view, packages, used, room, spent_groups))
    return chosen


def _bundle_saved(view: PlanView, deployment_id: str, moves: dict) -> int:
    """The loss until the deployment's next free patch day that `moves` ({package: (key, text)})
    avoid, by closing the deployment's open exposures on the packages they move."""
    state, day = view.state, view.day
    deployment = state.deployments[deployment_id]
    horizon = range(day, day + view.gap(deployment))
    total = 0
    for exposure in state.by_deployment.get(deployment_id, {}).values():
        move = moves.get(exposure.pk)
        if move is None:
            continue
        index = package_index(state, exposure.pk)
        position = index.pos.get(move[0])
        advisory = state.advisories[exposure.advisory_id]
        if position is None or not index.outside(advisory) >> position & 1:
            continue
        total += _loss(deployment.criticality, advisory.severity, advisory.exploited_day,
                       _unaccepted(state, exposure, horizon), exposure.fix_by)
    return total


def joint(view: PlanView) -> list:  # pylint: disable=too-many-locals
    """The active policy: `priced_greedy`, then at most one dependency bundle (step 2)."""
    slots = view.slots
    if not slots:
        return []
    planner = Planner(view)
    planner.seed(priced_greedy(view))
    remaining = slots - planner.spent
    if remaining <= 0 or view.late():
        return planner.upgrades
    nodes_before = view.nodes
    best = None                              # (value per slot, slots, deployment, moves)
    for examined, row in enumerate(candidates(view, remaining, planner.used)):
        if examined >= BUNDLE_ROWS or view.nodes - nodes_before > BUNDLE_NODES \
                or view.search_late():
            break
        _weight_value, deployment_id, _advisory, pk, at, newer = row
        if (deployment_id, pk) in planner.used:
            continue
        dep = planner.dep(deployment_id)
        token = (dep.twin, pk, len(planner.groups), newer >> (at + 1))
        if token in planner.failed:
            continue
        try:
            moves = planner.search(dep, pk, at, newer)
        except _Budget:
            planner.failed[token] = True
            break
        if moves is None:
            planner.failed[token] = True
            continue
        cost = sum(1 for pk2, (key, _text) in moves.items()
                   if pk2[0] == "plain" or (pk2, key) not in planner.groups)
        if cost == 0 or cost > remaining:
            continue
        value = _bundle_saved(view, deployment_id, moves)
        if value > 0 and (best is None or value / cost > best[0]):
            best = (value / cost, cost, deployment_id, moves)
    if best is not None:
        for pk2, (key, text) in best[3].items():
            planner.commit(best[2], pk2, key, text)
    return planner.upgrades
