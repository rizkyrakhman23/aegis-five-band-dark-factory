"""Reading the past (stage-3 "Reading the past"): the fleet as it stood at the end of a day.

Nothing is replayed per request. The state keeps append-only timelines while it is built (a
deployment's settings and scans by day, each exposure's open/close day and the versions it was
seen at), so the end of any earlier day is a lookup. A requested day before the highest accepted
one can never change again (every later request carries a later-or-equal day), so its snapshot
is cached; the highest accepted day itself is answered from the live state.
"""
from __future__ import annotations

import bisect
from typing import Optional

from . import domain
from .errors import validation

SNAPSHOTS = 48           # past days kept at once


def parse_as_of(state, text: str) -> int:
    """The `as_of` query value: a day from the earliest the service can show to the highest
    accepted day; anything else is `422 validation_failed`."""
    if not (text.isascii() and text.isdigit()) or len(text) > 12:
        raise validation("as_of must be a day")
    day = int(text)
    if day > state.max_day:
        raise validation("as_of is after the highest accepted day")
    if day < state.floor:
        raise validation(f"as_of is before day {state.floor}, which this service took over")
    return day


class Snapshot:  # pylint: disable=too-few-public-methods
    """The exposures open at the end of one day, in `(deployment id, advisory id)` order."""

    __slots__ = ("day", "keys", "rows")

    def __init__(self, state, day: int):
        self.day = day
        rows = [(e.deployment_id, e.advisory_id, e) for e in state.all_instances
                if e.open_at(day)]
        rows.sort(key=lambda row: (row[0], row[1]))
        self.keys = [(row[0], row[1]) for row in rows]
        self.rows = [row[2] for row in rows]


def snapshot(state, day: int) -> Snapshot:
    """The (cached) snapshot of a day before the highest accepted one."""
    shot = state.past.get(day)
    if shot is None:
        if len(state.past) >= SNAPSHOTS:
            state.past.pop(next(iter(state.past)))
        shot = state.past[day] = Snapshot(state, day)
    return shot


def _row(state, exposure, day: int) -> dict:
    deployment = state.deployments[exposure.deployment_id]
    running, _ = deployment.scan_at(day)
    return domain.exposure_row(state, exposure, exposure.version_at(day)[0], running, day)


def list_exposures(state, as_of: int, team_id: Optional[str], deployment_id: Optional[str],  # pylint: disable=too-many-arguments,too-many-positional-arguments
                   limit: int, after: Optional[tuple], ecosystem: Optional[str]) -> dict:
    """`GET /exposures?as_of=`: as `domain.list_exposures`, for the end of day `as_of`."""
    if as_of >= state.max_day:
        return domain.list_exposures(state, team_id, deployment_id, limit, after, ecosystem)
    shot = snapshot(state, as_of)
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
        rows.append(_row(state, exposure, as_of))
    return {"exposures": rows, "has_more": more}


def summary(state, as_of: int) -> dict:
    """`GET /summary?as_of=`: counts and risk of the exposures open at the end of `as_of`,
    weighted with the criticality each deployment had and the exploits known that day."""
    if as_of >= state.max_day:
        return domain.summary(state)
    overdue = exploited = risk = 0
    shot = snapshot(state, as_of)
    for exposure in shot.rows:
        if as_of > exposure.fix_by:
            overdue += 1
        flagged = state.advisories[exposure.advisory_id].exploited_day
        if flagged is not None and flagged <= as_of:
            exploited += 1
        criticality = state.deployments[exposure.deployment_id].settings_at(as_of)[0]
        risk += state.weight(exposure, as_of, criticality)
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
