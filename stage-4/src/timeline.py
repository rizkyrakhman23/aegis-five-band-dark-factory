"""A deployment's exposures worked out moment by moment (stage-4 "Exposures over time").

The live state keeps its exposures up to date as requests arrive, which is enough while every
request is the newest. A late scan, or a read of what was known before one arrived, needs the
exposures of a deployment *as if its scans had come in moment order*: `build` replays the
moments that matter to one deployment (its scans, and the publication, amendments and
withdrawal of each advisory on a package it ever ran) and returns every exposure it had.
"""
from __future__ import annotations

from typing import Optional

from .models import Exposure
from .versions import fix_days, inside

SCAN, ADVISORY = 0, 1


def build(state, deployment, cutoff: Optional[int] = None) -> list:
    """Every exposure `deployment` has had (open ones have no `closed_day`), leaving out the
    scans accepted from number `cutoff` on. An exposure runs from the moment its rule holds
    until the moment it stops; its `opened_day` is the day of the first of them."""
    events, packages = [], set()
    for day, seq, run in zip(deployment.scan_days, deployment.scan_seqs, deployment.scan_runs):
        if cutoff is None or seq < cutoff:
            events.append((day, seq, SCAN, run, None))
            packages.update(run)
    if not events:
        return []
    for pk in packages:
        for advisory_id in state.ever.get(pk, ()):
            advisory = state.advisories[advisory_id]
            for day, seq, parsed, _severity in advisory.revisions:
                events.append((day, seq, ADVISORY, advisory_id, parsed))
            if advisory.withdrawn is not None:
                events.append((*advisory.withdrawn, ADVISORY, advisory_id, None))
    events.sort(key=lambda event: (event[0], event[1]))

    deployment_id = deployment.deployment_id
    running: dict = {}
    covers: dict = {}                    # pk -> {advisory id: parsed ranges} in force
    held: dict = {}                      # advisory id -> its open Exposure
    made: list = []

    def settle(advisory_id: str, version, parsed, day: int) -> None:
        """Open, keep or close the exposure to one advisory at a moment of `day`."""
        holds = version is not None and parsed is not None and inside(version[1], parsed)
        exposure = held.get(advisory_id)
        if holds and exposure is None:
            advisory = state.advisories[advisory_id]
            exposure = held[advisory_id] = Exposure(
                deployment_id, advisory_id, advisory.pk, version[0], version[1], day,
                day + fix_days(advisory.severity))
            made.append(exposure)
        elif holds:
            exposure.version, exposure.key = version
        elif exposure is not None:
            exposure.closed_day = day
            del held[advisory_id]

    for day, _seq, kind, subject, parsed in events:
        if kind == SCAN:
            running = subject
            current = {}
            for pk, version in running.items():
                for advisory_id, ranges in covers.get(pk, {}).items():
                    if inside(version[1], ranges):
                        current[advisory_id] = (version, ranges)
            for advisory_id in [a for a in held if a not in current]:
                settle(advisory_id, None, None, day)
            for advisory_id, (version, ranges) in current.items():
                settle(advisory_id, version, ranges, day)
        else:
            pk = state.advisories[subject].pk
            if parsed is None:
                covers.get(pk, {}).pop(subject, None)
            else:
                covers.setdefault(pk, {})[subject] = parsed
            settle(subject, running.get(pk), parsed, day)
    return made

