"""The records the state is made of: deployments, advisories and exposures, with the timelines
that stage 3 ("Reading the past") and stage 4 (late scans, amendments) read back.

Time is *moments*: a request is at moment `(day, seq)`, where `seq` numbers the requests the
service accepted, so requests are ordered by day and, within a day, by acceptance. Only scans can
arrive for a moment that is not the newest; every other request has a day at least the highest
accepted one.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Deployment:
    """A deployment as the reset gave it, changed by `changes`, and what its scans say runs."""
    deployment_id: str
    team_id: str
    criticality: int
    windows: list
    running: dict = field(default_factory=dict)       # (ecosystem, package) -> (text, key)
    last_scan_day: Optional[int] = None
    freezes: list = field(default_factory=list)        # [(from, until)] in the order given
    # What the deployment was on each day: `settings` is append-only and in day order (a
    # change never carries a day below the highest accepted); the scans are kept in moment
    # order, a late scan being inserted where its moment belongs.
    settings: list = field(default_factory=list)       # [(day, criticality, windows)]
    scan_days: list = field(default_factory=list)      # day of each scan, non-decreasing
    scan_seqs: list = field(default_factory=list)      # acceptance number of each scan
    scan_runs: list = field(default_factory=list)      # the running map each scan reported
    history: list = field(default_factory=list)        # every Exposure of the deployment

    def settings_at(self, day: int) -> tuple:
        """`(criticality, windows)` at the end of `day`."""
        index = bisect.bisect_right(self.settings, day, key=lambda row: row[0]) - 1
        row = self.settings[index]
        return row[1], row[2]

    def scan_at(self, day: int, cutoff: Optional[int] = None) -> tuple:
        """`(running map, last scan day)` of the latest scan made on or before `day`, leaving
        out the scans accepted from number `cutoff` on."""
        index = bisect.bisect_right(self.scan_days, day) - 1
        if cutoff is not None:
            while index >= 0 and self.scan_seqs[index] >= cutoff:
                index -= 1
        if index < 0:
            return {}, None
        return self.scan_runs[index], self.scan_days[index]

    def frozen(self, day: int) -> bool:
        """Whether some freeze of the deployment covers `day`."""
        return any(start <= day <= until for start, until in self.freezes)

    def eligible(self, day: int) -> bool:
        """Whether a plan of `day` may upgrade this deployment: in its windows and not frozen."""
        return day % 7 in self.windows and not self.frozen(day)


@dataclass
class Advisory:
    """An advisory with its ranges in both wire and comparable form, as last amended."""
    advisory_id: str
    pk: tuple                                          # (ecosystem, package)
    ranges: list                                       # as last given (wire form)
    parsed: list                                       # [(introduced|None, fixed|None)]
    severity: int
    likelihood: int
    published_day: int
    exploited_day: Optional[int] = None
    flag_day: Optional[int] = None                     # the day of the request that flagged it
    amended_day: Optional[int] = None
    withdrawn: Optional[tuple] = None                  # (day, seq) of the withdrawal
    # [(day, seq, parsed ranges, severity)]: the publication, then each amendment
    revisions: list = field(default_factory=list)

    @property
    def withdrawn_day(self) -> Optional[int]:
        """The day of the withdrawal, or None."""
        return None if self.withdrawn is None else self.withdrawn[0]

    def severity_at(self, day: int) -> int:
        """The severity the advisory has at the end of `day`."""
        index = bisect.bisect_right(self.revisions, day, key=lambda row: row[0]) - 1
        return self.revisions[max(index, 0)][3]

    def exploited_by(self, day: int, known: Optional[int] = None) -> bool:
        """Whether the advisory's `exploited_day` is at most `day`; with `known`, only if the
        flag had been accepted by the end of that day."""
        return self.exploited_day is not None and self.exploited_day <= day and (
            known is None or self.flag_day <= known)


@dataclass
class Exposure:
    """One deployment exposed to one advisory, from the day it opened."""
    deployment_id: str
    advisory_id: str
    pk: tuple
    version: str                                       # as the latest scan wrote it
    key: tuple                                         # its comparable form
    opened_day: int
    fix_by: int                                        # with the advisory's severity now
    closed_day: Optional[int] = None                   # the day it stopped holding, if it has

    def open_at(self, day: int) -> bool:
        """Whether the exposure was open at the end of `day`."""
        return self.opened_day <= day and (self.closed_day is None or self.closed_day > day)
