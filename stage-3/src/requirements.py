"""Release requirements (stage-3 "Requirements" and "Top-level packages").

A release names, per required package of its own ecosystem, a range of versions (stage-1 §3).
Everything here works on comparable version keys, never on text, and reads the registry the
state keeps: `state.needs[(package, version key)] -> ((required package, introduced key,
fixed key), ...)`.

* `holds_in` is the range test of a requirement.
* `broken` is rule 3's new sentence: after a deployment's upgrades are carried out together,
  every requirement of an upgraded package and every requirement on an upgraded package holds.
* `reach` answers "which top-level packages bring this one in" for `via`.
"""
from __future__ import annotations

from typing import Optional

NO_NEEDS: tuple = ()


def holds_in(key: tuple, low: Optional[tuple], high: Optional[tuple]) -> bool:
    """Whether the version `key` is inside the requirement range `[low, high)`; a missing
    bound is open."""
    return (low is None or key >= low) and (high is None or key < high)


def broken(needs: dict, running: dict, moved) -> Optional[tuple]:
    """The first requirement left unmet once the deployment runs `running` (package -> version
    key, upgrades already applied) after upgrading the packages in `moved`, or None.

    Only a requirement that has something to do with an upgraded package counts: one *of* an
    upgraded package, or one *on* an upgraded package. A requirement on a package the
    deployment does not run never holds. Returns `(holder, required, introduced, fixed)`."""
    for package, key in running.items():
        wanted = needs.get((package, key))
        if not wanted:
            continue
        holder_moved = package in moved
        for required, low, high in wanted:
            if holder_moved or required in moved:
                have = running.get(required)
                if have is None or not holds_in(have, low, high):
                    return package, required, low, high
    return None


def broken_among(needs: dict, running: dict, moved, fresh, order: dict, holders: dict) -> Optional[tuple]:
    """`broken`, looking only where the upgrades in `fresh` can have broken something.

    `moved` holds every upgraded package, `fresh` those added to an upgrade set that was already
    valid (so nothing else can newly fail). `order` is the position of each package in `running`
    and `holders` is `reverse` of the deployment with the upgrades before `fresh` carried out (a
    holder's requirements are then in `holders`, whichever version it runs, unless it is in
    `fresh`, which is looked at anyway). The candidates
    are tested in `running` order, so the answer is the one `broken` gives."""
    found = set(fresh)
    for package in fresh:
        found.update(holders.get(package, ()))
    for package in sorted(found, key=lambda name: (order.get(name, 1 << 30), name)):
        key = running.get(package)
        if key is None:
            continue
        wanted = needs.get((package, key))
        if not wanted:
            continue
        holder_moved = package in moved
        for required, low, high in wanted:
            if holder_moved or required in moved:
                have = running.get(required)
                if have is None or not holds_in(have, low, high):
                    return package, required, low, high
    return None


def reverse(needs: dict, running: dict) -> dict:
    """`{required package: {holder: (introduced, fixed)}}` for the packages `running`
    (package -> version key) lists as requirements of one another."""
    found: dict = {}
    for package, key in running.items():
        for required, low, high in needs.get((package, key), NO_NEEDS):
            found.setdefault(required, {})[package] = (low, high)
    return found


# --- via ----------------------------------------------------------------------------------

def reach(needs: dict, running: dict) -> dict:
    """For each package of `running` (package -> `(text, key)`), the names of the top-level
    packages that bring it in, in package order.

    A package is top-level when no *other* running package requires it (the release of the
    version that runs lists it). A top-level package reaches itself and everything its
    requirements lead to among the running packages; packages that only require one another in
    a cycle are not top-level and are reached by nobody."""
    edges, required = {}, set()
    for package, (_text, key) in running.items():
        found = [dep for dep, _lo, _hi in needs.get((package, key), NO_NEEDS)
                 if dep in running and dep != package]
        edges[package] = found
        required.update(found)
    via: dict = {package: [] for package in running}
    for top in sorted(running):
        if top in required:
            continue
        seen, stack = set(), [top]
        while stack:
            package = stack.pop()
            if package in seen:
                continue
            seen.add(package)
            via[package].append(top[1])
            stack.extend(edges[package])
    return via


class ViaCache:
    """`reach` memoised on the identity of a running map. A deployment's running map is never
    changed in place (a scan installs a new one, kept by the deployment's history), so one map
    has one answer for ever; the cache holds the map so its identity cannot be reused."""

    LIMIT = 20000

    def __init__(self):
        self._by_id: dict = {}

    def of(self, needs: dict, running: dict) -> dict:
        """`reach(needs, running)`."""
        hit = self._by_id.get(id(running))
        if hit is not None:
            return hit[1]
        if len(self._by_id) >= self.LIMIT:
            self._by_id.clear()
        answer = reach(needs, running)
        self._by_id[id(running)] = (running, answer)
        return answer
