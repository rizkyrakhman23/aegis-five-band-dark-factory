"""The rules a plan must obey (stage-1 §1 rules 3 and 4 as stage 2 and stage 3 word them), and
the machinery that builds a plan which obeys them.

Rule 3 allows an upgrade of a deployment only on a day it may be upgraded (windows, freezes), for
a package it runs, to a released, unyanked version newer than the one it runs, at most one per
deployment and package, within `slots` slots (upgrades of one non-`plain` package to one
version share a slot), and, stage 3, so that after the deployment's upgrades of the day are
carried out *together* every requirement of an upgraded package and every requirement on an
upgraded package holds.

Rule 4 (stage 3): a plan takes fewer than `slots` slots only when no set of upgrades of one
deployment, which rule 3 allows to be added to the plan together, would close an open exposure.

`DepPlan` is one deployment's side of a plan, `Planner` completes a plan to a fixed point of
those two rules: single upgrades first (the starting policy's walk), then, when that adds
nothing, the smallest set of one deployment's upgrades that closes an exposure.
"""
from __future__ import annotations

import heapq
from typing import Optional

from .releases import package_index
from .requirements import broken, broken_among, holds_in, reverse
from .versions import ECOSYSTEMS, parse_version, vkey

SET_SIZE = 7             # most upgrades of one deployment a set may hold
SET_NODES = 2000         # search nodes one set search may expand before it gives up
ADDED, RULE3, SLOTS = 1, 2, 3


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
    """`(package, version key)` when `item` alone satisfies rule 3 apart from requirements (a
    released, unyanked, newer version of a package the deployment runs, on a day it may be
    upgraded), else None."""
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
    seen, by_deployment = set(), {}
    for item in upgrades:
        found = lawful(state, day, item)
        if found is None:
            return "not a lawful upgrade"
        pair = (item["deployment_id"], found[0])
        if pair in seen:
            return "deployment and package upgraded twice"
        seen.add(pair)
        by_deployment.setdefault(item["deployment_id"], {})[found[0]] = found[1]
    if slot_cost(upgrades) > slots:
        return "more slots than the plan has"
    for deployment_id, moves in by_deployment.items():
        running = {pk: v[1] for pk, v in state.deployments[deployment_id].running.items()}
        running.update(moves)
        if broken(state.needs, running, moves) is not None:
            return "a requirement of or on an upgraded package does not hold"
    return None


class DepPlan:
    """One deployment's upgrades in the plan being built, and what rule 3 lets join them."""

    __slots__ = ("state", "deployment_id", "base", "keys", "plan", "texts", "rev", "memo", "base_sig",
                 "twin", "order")

    def __init__(self, state, deployment):
        self.state, self.deployment_id = state, deployment.deployment_id
        self.base = {pk: v[1] for pk, v in deployment.running.items()}
        self.keys = dict(self.base)          # what it runs once the plan's upgrades are done
        self.plan: dict = {}                 # package -> version key
        self.texts: dict = {}                # package -> version text as released
        self.rev = reverse(state.needs, self.base)
        self.order = {pk: at for at, pk in enumerate(self.base)}   # the order `broken` looks in
        self.memo: dict = {}                 # (package, key) -> rule 3 verdict, until the next add
        self.base_sig = frozenset(self.base.items())
        # What a set search depends on besides the plan's shared slots: deployments with the same
        # twin (same packages and versions, same upgrades so far) get the same answer.
        self.twin = (self.base_sig, frozenset())

    def can_move(self, pk: tuple, key: tuple) -> bool:
        """Whether adding the upgrade of `pk` to `key` to the plan keeps every requirement of
        and on an upgraded package holding. (Requirements between packages the plan leaves
        alone are not rule 3's business.) The plan is valid before, so only the requirements
        that touch `pk` can newly fail."""
        verdict = self.memo.get((pk, key))
        if verdict is not None:
            return verdict
        verdict = True
        needs, keys = self.state.needs, self.keys
        for required, low, high in needs.get((pk, key), ()):
            have = keys.get(required)
            if have is None or not holds_in(have, low, high):
                verdict = False
                break
        if verdict:
            for low, high in self.rev.get(pk, {}).values():
                if not holds_in(key, low, high):
                    verdict = False
                    break
        self.memo[(pk, key)] = verdict
        return verdict

    def commit(self, pk: tuple, key: tuple, text: str) -> None:
        """Put the upgrade into the plan."""
        needs, rev = self.state.needs, self.rev
        for required, _lo, _hi in needs.get((pk, self.keys[pk]), ()):
            rev[required].pop(pk, None)
        for required, low, high in needs.get((pk, key), ()):
            rev.setdefault(required, {})[pk] = (low, high)
        self.plan[pk], self.texts[pk], self.keys[pk] = key, text, key
        self.memo.clear()
        self.twin = (self.base_sig, frozenset(self.plan.items()))


class _Budget(Exception):
    """A set search ran out of nodes or time."""


class Planner:  # pylint: disable=too-many-instance-attributes
    """A plan under construction for one day: its upgrades, the slots they take, and the
    per-deployment `DepPlan`s that tell rule 3 what may still join."""

    def __init__(self, view):
        self.view, self.state, self.slots = view, view.state, view.slots
        self.deps: dict = {}
        self.upgrades: list = []
        self.used: set = set()               # (deployment id, package)
        self.groups: set = set()             # (package, version key) of non-plain upgrades
        self.spent = 0
        self.slot_rows: list = []            # rows left out for lack of slots
        self.failed: dict = {}               # set searches that found nothing, by plan state
        self.dead: set = set()               # (frame, class of a start) that no set grows from
        self.gave_up = False
        self.indexes: dict = {}              # package -> its release index (for the set search)
        self.classes: dict = {}              # (package, position) -> what tells a version apart
        self.touch: dict = {}                # (package, position, closers) -> `touched`

    # --- the plan ---------------------------------------------------------------------------

    def dep(self, deployment_id: str) -> DepPlan:
        """The (lazily built) `DepPlan` of a deployment."""
        found = self.deps.get(deployment_id)
        if found is None:
            found = self.deps[deployment_id] = DepPlan(self.state,
                                                       self.state.deployments[deployment_id])
        return found

    def price(self, pk: tuple, key: tuple) -> int:
        """Slots the upgrade of `pk` to `key` adds to the plan."""
        return 0 if pk[0] != "plain" and (pk, key) in self.groups else 1

    def commit(self, deployment_id: str, pk: tuple, key: tuple, text: str) -> None:
        """Add an upgrade (already allowed) to the plan."""
        self.spent += self.price(pk, key)
        if pk[0] != "plain":
            self.groups.add((pk, key))
        self.dep(deployment_id).commit(pk, key, text)
        self.upgrades.append(upgrade(deployment_id, pk, text))
        self.used.add((deployment_id, pk))

    def seed(self, chosen: list) -> None:
        """Take what a policy proposed, keeping what rule 3 allows. A deployment's proposals are
        taken together when they are valid together (a set a policy found), else one by
        one."""
        by_deployment: dict = {}
        for item in chosen:
            found = lawful(self.state, self.view.day, item)
            if found is not None and (item["deployment_id"], found[0]) not in self.used:
                by_deployment.setdefault(item["deployment_id"], {}).setdefault(found[0], found[1])
        for deployment_id, moves in by_deployment.items():
            self._seed_deployment(deployment_id, moves)

    def _seed_deployment(self, deployment_id: str, moves: dict) -> None:
        dep, state = self.dep(deployment_id), self.state
        keys = dict(dep.keys)
        keys.update(moves)
        extra, groups = 0, set()
        for pk, key in moves.items():
            if pk[0] == "plain":
                extra += 1
            elif (pk, key) not in self.groups and (pk, key) not in groups:
                groups.add((pk, key))
                extra += 1
        if self.spent + extra <= self.slots and broken_among(
                state.needs, keys, set(dep.plan) | set(moves), moves, dep.order, dep.rev) is None:
            for pk, key in moves.items():
                self.commit(deployment_id, pk, key, state.released[(pk, key)])
            return
        for pk, key in moves.items():
            if dep.can_move(pk, key) and self.spent + self.price(pk, key) <= self.slots:
                self.commit(deployment_id, pk, key, state.released[(pk, key)])

    # --- singles: the starting policy's walk -----------------------------------------------

    def single(self, row) -> int:
        """Try to add the upgrade that closes the exposure of `row`: the oldest version that
        closes it, rule 3 allows and the slots afford. `ADDED`, else why not."""
        _weight, deployment_id, _advisory, pk, at, newer = row
        dep, index = self.dep(deployment_id), self.state.indexes[pk]
        memo, out_of_slots = dep.memo, False
        while newer:
            low = newer & -newer
            j = at + low.bit_length()
            key = index.keys[j]
            verdict = memo.get((pk, key))
            if verdict is None:
                verdict = dep.can_move(pk, key)
            if verdict:
                if self.spent + self.price(pk, key) <= self.slots:
                    self.commit(deployment_id, pk, key, index.texts[j])
                    return ADDED
                out_of_slots = True
            newer ^= low
        return SLOTS if out_of_slots else RULE3

    def touched(self, row) -> frozenset:
        """The packages of the row's deployment whose upgrade could change what rule 3 says
        about the versions that close the row's exposure: the packages those versions require,
        and every package some release of which requires the row's package. (The same for every
        deployment that runs the package at the same version, so it is worked out once.)"""
        _weight, _deployment_id, _advisory, pk, at, newer = row
        known = self.touch.get((pk, at, newer))
        if known is None:
            index, needs = self.state.indexes[pk], self.state.needs
            found = set(self.state.listers.get(pk, ()))
            mask = newer
            while mask:
                low = mask & -mask
                mask ^= low
                for required, _lo, _hi in needs.get((pk, index.keys[at + low.bit_length()]), ()):
                    found.add(required)
            known = self.touch[(pk, at, newer)] = frozenset(found)
        return known

    def walk(self, rows: list) -> None:
        """Walk `rows` (open exposures by rank) adding single upgrades, and walk again from the
        top after every addition: an upgrade added for one deployment can make an earlier
        exposure of it addable, and a slot taken can make another version free."""
        heap = [row for row in rows if (row[1], row[3]) not in self.used]
        heapq.heapify(heap)
        blocked: dict = {}                   # deployment id -> rows rule 3 refused for now
        starved: dict = {}                   # package -> rows the slots refused for now
        while heap:
            if self.spent >= self.slots and not self.groups:
                break
            row = heapq.heappop(heap)
            deployment_id, pk = row[1], row[3]
            if (deployment_id, pk) in self.used:
                continue
            if pk[0] == "plain" and self.spent >= self.slots:
                continue                     # a plain upgrade always takes a slot: none is left
            self.view.tick()
            outcome = self.single(row)
            if outcome == ADDED:
                waiting = blocked.get(deployment_id)
                if waiting:
                    keep = []
                    for held, touch in waiting:
                        if pk in touch:
                            heapq.heappush(heap, held)
                        else:
                            keep.append((held, touch))
                    blocked[deployment_id] = keep
                if pk[0] != "plain":
                    for held in starved.pop(pk, ()):
                        heapq.heappush(heap, held)
            elif outcome == RULE3:
                blocked.setdefault(deployment_id, []).append((row, self.touched(row)))
            else:
                starved.setdefault(pk, []).append(row)
        walked = {(row[1], row[2]) for row in rows}
        self.slot_rows = [row for row in self.slot_rows if (row[1], row[2]) not in walked] + [
            row for rows_ in starved.values() for row in rows_
            if (row[1], row[3]) not in self.used]

    # --- sets: rule 4's new reading -----------------------------------------------------------

    def complete(self, rows: list) -> None:
        """Make the plan a fixed point of rule 4: `rows` are the closable open exposures by
        rank. Add singles, then sets, until nothing closes."""
        ranked = sorted(rows)
        self.walk(ranked)
        while not self.view.search_late():
            if self.spent >= self.slots and not self.groups:
                return
            found = self._first_set(ranked)
            if found is None:
                return
            deployment_id, moves = found
            for pk, (key, text) in moves.items():
                self.commit(deployment_id, pk, key, text)
            # What the set can change: its deployment's rows (rule 3, free slots), and rows the slots
            # refused for a package the set moved (they may now join its shared slot).
            again = [row for row in ranked if row[1] == deployment_id] + [
                row for row in self.slot_rows if row[3] in moves]
            self.walk(again)

    def _first_set(self, ranked: list):
        """The first exposure on the list that a set of its deployment's upgrades, which rule 3
        allows to be added together, would close; that set with the fewest upgrades."""
        for row in ranked:
            deployment_id, pk = row[1], row[3]
            if (deployment_id, pk) in self.used:
                continue
            dep = self.dep(deployment_id)
            token = (dep.twin, pk, len(self.groups), row[5] >> (row[4] + 1))
            if token in self.failed:
                continue
            try:
                moves = self.search(dep, pk, row[4], row[5])
            except _Budget:
                moves = None
                self.gave_up = True
            if moves is None:
                self.failed[token] = True
                if self.view.search_late():
                    return None
                continue
            return deployment_id, moves
        return None

    def index_of(self, pk: tuple):
        """The release index of `pk` (kept for the plan)."""
        found = self.indexes.get(pk)
        if found is None:
            found = self.indexes[pk] = package_index(self.state, pk)
        return found

    def signature(self, pk: tuple, j: int):
        """What tells version `j` of `pk` apart from the others for a set search: the
        requirements of the release, whether the plan already shares a slot at it, and which of
        the known ranges it is in."""
        base = self.classes.get((pk, j))
        if base is None:
            state = self.state
            key = self.index_of(pk).keys[j]
            ranges = state.listed.get(pk, ())
            known = state.telling.get((pk, key))     # (package, key) -> (ranges known, holds)
            if known is None or known[0] != len(ranges):
                known = state.telling[(pk, key)] = (
                    len(ranges), tuple([holds_in(key, low, high) for low, high in ranges]))
            base = self.classes[(pk, j)] = (state.needs.get((pk, key)), known[1], (pk, key))
        return base[0], base[2] in self.groups, base[1]

    def search(self, dep: DepPlan, target: tuple, at: int, newer: int):
        """Upgrades `{package: (key, text)}` of `dep` moving `target` to a closing version
        (`newer` is the mask of the closing releases after position `at`) so that rule 3
        allows them together with the plan's upgrades of the deployment and the slots
        suffice; the smallest such set, or None.

        An unmet requirement can only be mended by moving the required package into the
        range or moving the requiring package to another version, each package at most once;
        the search branches on exactly those moves, deepening the allowed set size so the
        first set found has the fewest upgrades. Versions that no requirement tells apart are
        tried once."""
        state, needs, groups = self.state, self.state.needs, self.groups
        index_of, signature = self.index_of, self.signature

        # A start that led nowhere under this deployment's plan and these shared slots leads
        # nowhere again, however many slots the plan spends meanwhile: a search only ever gets
        # fewer slots to work with, and a shared slot (`groups`) is the one thing that can make
        # a set cheaper.
        frame = (dep.twin, target, len(self.groups))
        starts, mask, seen_class = [], newer, set()
        while mask:
            low = mask & -mask
            j = at + low.bit_length()
            mask ^= low
            sig = signature(target, j)
            if sig not in seen_class:
                seen_class.add(sig)
                if (frame, sig) not in self.dead:
                    starts.append((j, sig))
        if not starts:
            return None
        nodes = [0]
        base, planned = dep.base, dep.plan
        order, holders = dep.order, dep.rev
        keys = dict(dep.keys)                # the deployment after the plan and the search's moves
        moved = set(planned)
        chosen: dict = {}
        shared: dict = {}                    # (package, key) -> chosen members joining that slot
        cost = [0]                           # slots the chosen moves add to the plan

        def live_after(pk: tuple) -> list:
            """Positions of the live releases of `pk` newer than the deployment runs."""
            package = index_of(pk)
            at_pk = package.pos[base[pk]]
            live, found = package.live >> (at_pk + 1), []
            while live:
                low = live & -live
                found.append(at_pk + low.bit_length())
                live ^= low
            return found

        def push(pk: tuple, j: int) -> None:
            key = index_of(pk).keys[j]
            chosen[pk] = j
            keys[pk] = key
            moved.add(pk)
            if pk[0] == "plain":
                cost[0] += 1
            elif (pk, key) not in groups:
                shared[(pk, key)] = shared.get((pk, key), 0) + 1
                if shared[(pk, key)] == 1:
                    cost[0] += 1

        def pop(pk: tuple) -> None:
            key = keys[pk]
            del chosen[pk]
            keys[pk] = base[pk]
            moved.discard(pk)
            if pk[0] == "plain":
                cost[0] -= 1
            elif (pk, key) not in groups:
                shared[(pk, key)] -= 1
                if not shared[(pk, key)]:
                    cost[0] -= 1

        best: list = [min(SET_SIZE, len(base) - len(planned)) + 1, None]   # size, moves

        def dfs(seen: set):
            nodes[0] += 1
            if nodes[0] > SET_NODES or self.view.nodes + nodes[0] > self.view.search:
                raise _Budget
            sig = frozenset(chosen.items())
            if sig in seen:
                return
            seen.add(sig)
            if self.spent + cost[0] > self.slots:
                return
            fault = broken_among(needs, keys, moved, chosen, order, holders)
            if fault is None:
                if len(chosen) < best[0]:
                    best[0], best[1] = len(chosen), dict(chosen)
                return
            if len(chosen) + 1 >= best[0]:       # a repair adds at least one more upgrade
                return
            holder, required, low, high = fault
            options = []
            if required in base and required not in planned and required not in chosen:
                package = index_of(required)
                options += [(required, j) for j in live_after(required)
                            if holds_in(package.keys[j], low, high)]
            if holder in base and holder not in planned and holder not in chosen:
                options += [(holder, j) for j in live_after(holder)]
            tried = set()
            for pk, j in options:
                sig_here = (pk, signature(pk, j))
                if sig_here in tried:
                    continue
                tried.add(sig_here)
                push(pk, j)
                dfs(seen)
                pop(pk)
                if len(chosen) + 1 >= best[0]:
                    return

        seen: set = set()
        try:
            for j, _sig in starts:
                push(target, j)
                dfs(seen)
                pop(target)
                if best[0] == 1:
                    break
        finally:
            self.view.nodes += nodes[0]          # the plan's work meter (see `planview`)
            dfs = None                           # the closure names itself: cut the cycle so
                                                 # reference counting frees the search at once
        if best[1] is not None:
            return {pk: (index_of(pk).keys[jj], index_of(pk).texts[jj])
                    for pk, jj in best[1].items()}
        for _j, sig in starts:
            self.dead.add((frame, sig))
        return None
