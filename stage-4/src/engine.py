"""The service core: one lock, one in-memory state, one journal.

`Engine.mutate` is the single place where a state-changing request is decided, in the order of
spec section 4 after the checks the API layer has made: repeated key (section 12), stale time
(section 3), then the state the request needs. Every first response, refusals included, is
journaled before it is sent, which is also what makes retries survive a restart.
"""
from __future__ import annotations

import hashlib
import json
import threading
from typing import Callable, Optional

from . import domain
from .commands import ADVISORY_TARGET, COMMANDS, DEPLOYMENT_IN_BODY, DEPLOYMENT_TARGET, parse
from .errors import ApiError, conflict, validation
from .storage import Journal
from .validation import parse_reset

FORMAT, FORMAT_VERSION = "exposure-state", 4
# version 1: a stage-1 export (every package is `plain`); version 2: a stage-2 export (releases
# require nothing); both lack `floor`, the earliest day `as_of` may name; version 3: a stage-3
# export, which lacks `inherited`, the number of leading journal rows an older service wrote
# (a service that took no late scans: its time was strictly ordered)
ACCEPTED_VERSIONS = (1, 2, 3, 4)
EMPTY_RESET = {"teams": [], "deployments": [], "feed_token": None, "scanner_token": None,
               "ops_token": None}


class ImportRefused(Exception):
    """A document the service did not produce (or one that was damaged)."""


_CANONICAL = json.JSONEncoder(sort_keys=True, separators=(",", ":")).encode


def canonical(value) -> str:
    """Canonical JSON for fingerprints and checksums."""
    return _CANONICAL(value)


def strip_plain(value):
    """`value` without the `"ecosystem": "plain"` pairs a stage-1 service never wrote, the
    empty `"requires": []` a stage-2 service never wrote and the `null` `amended_day` and
    `withdrawn_day` a stage-3 service never wrote, at every depth: older documents and their
    replays compare equal through it."""
    if isinstance(value, dict):
        return {k: strip_plain(v) for k, v in value.items()
                if not (k == "ecosystem" and v == "plain")
                and not (k == "requires" and v == [])
                and not (k in ("amended_day", "withdrawn_day") and v is None)}
    if isinstance(value, list):
        return [strip_plain(v) for v in value]
    return value


def fingerprint(kind: str, target: Optional[str], body: dict) -> str:
    """What makes two requests 'the same' for a repeated key: endpoint and body."""
    return canonical([kind, target, body])


class Engine:  # pylint: disable=too-many-instance-attributes
    """State + journal behind a single lock."""

    def __init__(self, journal: Journal, chooser: Optional[Callable] = None):
        self.journal, self.chooser = journal, chooser
        self.lock = threading.Lock()
        reset, rows, floor, inherited = journal.load()
        self.reset_body = reset if reset is not None else EMPTY_RESET
        self.state = domain.State(self.reset_body)
        self.state.floor = floor
        self.inherited = inherited
        self.idem: dict = {}
        self.rows: list = []
        self._replay(self.state, self.idem, rows, verify=False, inherited=inherited)
        self.rows = rows

    # --- replay -----------------------------------------------------------------------------

    @staticmethod
    def _replay(state: domain.State, idem: dict, rows: list, verify: bool,
                inherited: int = 0) -> None:
        """Re-apply journal rows to `state`; with `verify` every row must reproduce the
        response it recorded (up to what an older service does not write). What the service
        answered once is what a repeated key gets, so the idempotency table keeps the recorded
        response, not the replayed one. The first `inherited` rows are an older service's: its
        scans were never late, and no scan or `known` may name a day before where they end."""
        state.slack = 0 if inherited else domain.LATE
        for index, row in enumerate(rows, 1):
            if verify and (not isinstance(row, dict) or row.get("seq") != index):
                raise ImportRefused("journal out of order")
            try:
                kind, target, caller, key = row["kind"], row["target"], row["caller"], row["key"]
                status, recorded = row["status"], row["response"]
                allowed = COMMANDS[kind][0]
                body = parse(state, kind, target, row["request"])
                if verify:
                    if caller.split(":")[0] not in allowed or not isinstance(key, str) \
                            or not 1 <= len(key) <= 200 or (caller, key) in idem \
                            or strip_plain(body) != strip_plain(row["request"]):
                        raise ImportRefused("journal row is not valid")
                    if (kind in DEPLOYMENT_TARGET and target not in state.deployments) or \
                            (kind in ADVISORY_TARGET and target not in state.advisories) or \
                            (kind not in DEPLOYMENT_TARGET + ADVISORY_TARGET and target):
                        raise ImportRefused("journal row names an unknown id")
                    if kind in DEPLOYMENT_IN_BODY and (
                            body["deployment_id"] not in state.deployments or (
                                caller.startswith("team:") and caller != "team:" + state.
                                deployments[body["deployment_id"]].team_id)):
                        raise ImportRefused("journal row names an unknown deployment")
                upgrades = recorded["plan"]["upgrades"] if kind == "plan" and status == 201 \
                    else None
                got = Engine._decide(state, kind, target, body, upgrades, None)
            except (KeyError, TypeError, AttributeError) as error:
                if verify:
                    raise ImportRefused(f"journal row is malformed: {error!r}") from error
                raise
            except ApiError as error:
                if verify:
                    raise ImportRefused(f"journal row does not replay: {error.code}") from error
                raise
            if verify and (got[0], strip_plain(got[1])) != (status, strip_plain(recorded)):
                raise ImportRefused("a recorded response does not replay")
            idem[(caller, key)] = (fingerprint(kind, target, body), status, recorded)
            if index == inherited:
                state.slack, state.scan_floor = domain.LATE, state.max_day

    @staticmethod
    def _decide(state, kind, target, body, upgrades, chooser) -> tuple:
        """Stale time, then the command. Returns `(status, body)`; a refusal is a normal
        outcome here (it is what gets recorded)."""
        try:
            # a scan may lag the highest accepted day by `slack` days, no more
            oldest = state.max_day if kind != "scan" else max(state.max_day - state.slack,
                                                              state.scan_floor)
            if body["day"] < oldest:
                raise conflict("stale_time", f"day {body['day']} is before {oldest}")
            return domain.execute(state, kind, target, body, upgrades, chooser)
        except ApiError as error:
            if error.status != 409:
                raise
            return error.status, error.body()

    # --- requests ---------------------------------------------------------------------------

    def read(self, fn: Callable):
        """Run a read against the state; the answer is only released once everything it may
        show is durable."""
        with self.lock:
            result = fn(self.state)
            ticket = self.journal.issued
        self.journal.wait(ticket)
        return result

    def mutate(self, caller: str, key: str, kind: str, target: Optional[str], body: dict):
        """Decide a validated state-changing request. Returns `(status, body)`; raises
        `ApiError` only for `409 idempotency_key_reuse`."""
        fp = fingerprint(kind, target, body)
        with self.lock:
            seen = self.idem.get((caller, key))
            if seen is not None:
                if seen[0] != fp:
                    raise conflict("idempotency_key_reuse",
                                   "that Idempotency-Key was used for a different request")
                answer = seen[1], seen[2]
            else:
                answer = self._decide(self.state, kind, target, body, None, self.chooser)
                row = {"seq": len(self.rows) + 1, "caller": caller, "key": key, "kind": kind,
                       "target": target, "request": body, "status": answer[0],
                       "response": answer[1]}
                self.rows.append(row)
                self.idem[(caller, key)] = (fp, answer[0], answer[1])
                self.journal.append(row)
            ticket = self.journal.issued
        self.journal.wait(ticket)
        return answer

    # --- test endpoints -----------------------------------------------------------------------

    def reset(self, body: dict) -> None:
        """`POST /_test/reset`: the body is already validated."""
        with self.lock:
            self.journal.replace(body, [], 0, 0)
            self.reset_body, self.state = body, domain.State(body)
            self.idem, self.rows, self.inherited = {}, [], 0

    def export(self) -> dict:
        """`GET /_test/export`."""
        with self.lock:
            content = {"reset": self.reset_body, "journal": list(self.rows),
                       "floor": self.state.floor, "inherited": self.inherited}
            ticket = self.journal.issued
        self.journal.wait(ticket)
        return {"format": FORMAT, "version": FORMAT_VERSION, **content,
                "checksum": hashlib.sha256(canonical(content).encode()).hexdigest()}

    def import_document(self, document) -> None:
        """`POST /_test/import`. Raises `ApiError` 422 and changes nothing for any document
        this service did not produce."""
        try:
            reset, rows, floor, inherited = self._verified(document)
        except (ImportRefused, ApiError, KeyError, TypeError, ValueError, AttributeError,
                RecursionError) as error:
            raise validation(f"not an exposure state document: {error}") from error
        state, idem = domain.State(reset), {}
        try:
            self._replay(state, idem, rows, verify=True, inherited=inherited)
            if floor is None:     # an older service's document: its past cannot be read back
                floor = state.max_day
            state.floor = floor
        except (ImportRefused, ApiError, KeyError, TypeError, ValueError, AttributeError) \
                as error:
            raise validation(f"state document does not replay: {error}") from error
        with self.lock:
            self.journal.replace(reset, rows, floor, inherited)
            self.reset_body, self.state, self.idem, self.rows = reset, state, idem, rows
            self.inherited = inherited

    @staticmethod
    def _verified(document) -> tuple:
        if not isinstance(document, dict) or not {
                "format", "version", "reset", "journal", "checksum"} <= set(document):
            raise ImportRefused("wrong shape")
        version = document["version"]
        if document["format"] != FORMAT or version not in ACCEPTED_VERSIONS or \
                isinstance(version, bool):
            raise ImportRefused("wrong format")
        extra = {"floor"} if version >= 3 else set()
        if version >= 4:
            extra.add("inherited")
        if set(document) != {"format", "version", "reset", "journal", "checksum"} | extra:
            raise ImportRefused("wrong shape")
        if not isinstance(document["journal"], list):
            raise ImportRefused("wrong shape")
        content = {"reset": document["reset"], "journal": document["journal"]}
        floor, inherited = None, len(document["journal"])    # an older service's rows all
        for name in sorted(extra):
            value = document[name]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ImportRefused(f"bad {name}")
            content[name] = value
        if "floor" in extra:
            floor = content["floor"]
        if "inherited" in extra:
            inherited = content["inherited"]
            if inherited > len(document["journal"]):
                raise ImportRefused("bad inherited")
        if document["checksum"] != hashlib.sha256(canonical(content).encode()).hexdigest():
            raise ImportRefused("checksum mismatch")
        reset = document["reset"]
        if reset != EMPTY_RESET:
            reset = parse_reset(reset)
        return reset, document["journal"], floor, inherited
