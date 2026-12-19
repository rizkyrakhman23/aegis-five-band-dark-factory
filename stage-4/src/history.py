"""Reading the past (stage-3 "Reading the past", stage-4 "Reading what was known"): the fleet as
it stood at the end of a day, and as the service knew that day at the end of a later one.

Nothing is replayed per request. The state keeps timelines while it is built (a deployment's
settings, its scans in moment order, each exposure's open and close day, each advisory's
revisions), so the end of any earlier day is a lookup. A day before the highest accepted one can
only change when a late scan arrives, which clears the cached snapshots.

`known` leaves out the requests accepted after the first one with a day above it. Only a scan
can be accepted after a request of a later day, so what differs is the scans accepted late: the
deployments that received one the service had not yet seen get their exposures worked out again
without it (`timeline.build` with a cutoff); every other deployment's exposures are the live
ones.
"""
from __future__ import annotations

import bisect
from typing import Optional

from . import domain, timeline
from .errors import validation
from .versions import fix_days

SNAPSHOTS = 48           # past views kept at once


def _number(text: str, what: str) -> int:
    if not (text.isascii() and text.isdigit()) or len(text) > 12:
        raise validation(f"{what} must be a day")
    return int(text)


def parse_as_of(state, text: str) -> int:
    """The `as_of` query value: a day from the earliest the service can show to the highest
    accepted day; anything else is `422 validation_failed`."""
    day = _number(text, "as_of")
    if day > state.max_day:
        raise validation("as_of is after the highest accepted day")
    if day < state.floor:
        raise validation(f"as_of is before day {state.floor}, which this service took over")
    return day


def parse_known(state, text: str, as_of: Optional[int]) -> int:
    """The `known` query value (checked after `as_of`): a day from `as_of` to the highest
    accepted day, and not before the day an older service's document ended."""
    if as_of is None:
        raise validation("known needs as_of")
    day = _number(text, "known")
    if day < as_of or day > state.max_day:
        raise validation("known must be from as_of to the highest accepted day")
    if day < state.scan_floor:
        raise validation(f"known is before day {state.scan_floor}, which this service took over")
    return day


class Snapshot:  # pylint: disable=too-few-public-methods
    """The exposures open at the end of `day`, as known at the end of `known` (None: now), in
    `(deployment id, advisory id)` order."""

    __slots__ = ("day", "known", "cutoff", "keys", "rows")

    def __init__(self, state, day: int, known: Optional[int], cutoff: Optional[int]):
        self.day, self.known, self.cutoff = day, known, cutoff
        redone = {}
        if cutoff is not None:
            late = {name for seq, scanned, name in state.late_scans
                    if seq >= cutoff and scanned <= known}
            redone = {name: timeline.build(state, state.deployments[name], cutoff)
                      for name in late}
        rows = []
        for name, deployment in state.deployments.items():
            for exposure in redone.get(name, deployment.history):
                if exposure.open_at(day):
                    rows.append((name, exposure.advisory_id, exposure))
        rows.sort(key=lambda row: (row[0], row[1]))
        self.keys = [(row[0], row[1]) for row in rows]
        self.rows = [row[2] for row in rows]

    def facts(self, state, exposure) -> tuple:
        """`(running map, fix_by, exploited, accepted until)` of an exposure at the end of the
        snapshot's day."""
        day = self.day
        advisory = state.advisories[exposure.advisory_id]
        running, _ = state.deployments[exposure.deployment_id].scan_at(day, self.cutoff)
        fix_by = exposure.opened_day + fix_days(advisory.severity_at(day))
        until = state.accepted_until(exposure.deployment_id, exposure.advisory_id, day) \
            if state.acceptances else None
        return running, fix_by, advisory.exploited_by(day, self.known), until

    def row(self, state, exposure) -> dict:
        """The exposure object as it stood."""
        running, fix_by, exploited, until = self.facts(state, exposure)
        return domain.exposure_row(state, exposure, running, self.day, fix_by, exploited, until)


def snapshot(state, day: int, known: Optional[int]) -> Snapshot:
    """The (cached) snapshot of `day` as known at the end of `known`."""
    cutoff = None if known is None else state.cutoff(known)
    if cutoff is None:
        known = None                       # nothing was left out: the same as no `known`
    shot = state.past.get((day, known))
    if shot is None:
        if len(state.past) >= SNAPSHOTS:
            state.past.pop(next(iter(state.past)))
        shot = state.past[(day, known)] = Snapshot(state, day, known, cutoff)
    return shot


def list_exposures(state, as_of: int, known: Optional[int], team_id: Optional[str],  # pylint: disable=too-many-arguments,too-many-positional-arguments
                   deployment_id: Optional[str], limit: int, after: Optional[tuple],
                   ecosystem: Optional[str]) -> dict:
    """`GET /exposures?as_of=`: as `domain.list_exposures`, for the end of day `as_of`."""
    if as_of >= state.max_day:
        return domain.list_exposures(state, team_id, deployment_id, limit, after, ecosystem)
    shot = snapshot(state, as_of, known)
    keys = shot.keys
    start = bisect.bisect_right(keys, after) if after else 0
    if deployment_id is not None:
        start = max(start, bisect.bisect_left(keys, (deployment_id, "")))
    rows, more = [], False
    for index in range(start, len(keys)):
        exposure = shot.rows[index]
        if deployment_id is not None and exposure.deployment_id != deployment_id:
            break
        if team_id is not None and state.deployments[exposure.deployment_id].team_id != team_id:
            continue
        if ecosystem is not None and exposure.pk[0] != ecosystem:
            continue
        if len(rows) == limit:
            more = True
            break
        rows.append(shot.row(state, exposure))
    return {"exposures": rows, "has_more": more}


def summary(state, as_of: int, known: Optional[int]) -> dict:
    """`GET /summary?as_of=`: counts and risk of the exposures open at the end of `as_of`,
    weighted with the criticality each deployment had and the exploits known that day."""
    if as_of >= state.max_day:
        return domain.summary(state)
    overdue = exploited = risk = 0
    shot = snapshot(state, as_of, known)
    for exposure in shot.rows:
        _running, fix_by, flagged, until = shot.facts(state, exposure)
        if flagged:
            exploited += 1
        if until is not None:
            continue                       # accepted: not overdue, and it weighs nothing
        value = state.deployments[exposure.deployment_id].settings_at(as_of)[0] * \
            state.advisories[exposure.advisory_id].severity_at(as_of)
        if flagged:
            value *= 10
        if as_of > fix_by:
            overdue += 1
            value *= 5
        risk += value
    return {"day": as_of, "open_exposures": len(shot.rows), "overdue": overdue,
            "exploited_open": exploited, "risk": risk}


def deployment_view(state, deployment, as_of: int) -> dict:
    """`GET /deployments/{id}?as_of=`: the deployment at the end of `as_of`."""
    if as_of >= state.max_day:
        return domain.deployment_view(deployment)
    criticality, windows = deployment.settings_at(as_of)
    running, scanned = deployment.scan_at(as_of)
    return {"deployment_id": deployment.deployment_id, "team_id": deployment.team_id,
            "criticality": criticality, "windows": list(windows),
            "packages": [{"ecosystem": pk[0], "package": pk[1], "version": running[pk][0]}
                         for pk in sorted(running)],
            "last_scan_day": scanned}
