"""Deterministic business rules: the state of the fleet and the commands that change it.

Nothing here knows about HTTP, SQLite or locks. A command is a validated request body; applying
it either returns the response `(status, body)` and mutates the state, or raises an `ApiError`
that leaves the state untouched. The same commands replay a journal (see `engine`).
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Optional

from . import policy as policy_module
from .errors import ApiError, conflict, not_found
from .requirements import ViaCache
from .versions import ECOSYSTEMS, fix_days, inside, vkey

ROLES = ("feed", "scanner", "ops")


@dataclass
class Deployment:
    """A deployment as the reset gave it, changed by `changes`, and what its scan says runs."""
    deployment_id: str
    team_id: str
    criticality: int
    windows: list
    running: dict = field(default_factory=dict)       # (ecosystem, package) -> (text, key)
    last_scan_day: Optional[int] = None
    freezes: list = field(default_factory=list)        # [(from, until)] in the order given
    # What the deployment was on each day (stage-3 "Reading the past"): both lists are
    # append-only and in day order, because a day lower than the highest accepted is refused.
    settings: list = field(default_factory=list)       # [(day, criticality, windows)]
    scan_days: list = field(default_factory=list)      # [day of each scan]
    scan_runs: list = field(default_factory=list)      # [running map that scan reported]

    def settings_at(self, day: int) -> tuple:
        """`(criticality, windows)` at the end of `day`."""
        index = bisect.bisect_right(self.settings, day, key=lambda row: row[0]) - 1
        row = self.settings[index]
        return row[1], row[2]

    def scan_at(self, day: int) -> tuple:
        """`(running map, last scan day)` of the latest scan made on or before `day`."""
        index = bisect.bisect_right(self.scan_days, day) - 1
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
    """A published advisory with its ranges in both wire and comparable form."""
    advisory_id: str
    pk: tuple                                          # (ecosystem, package)
    ranges: list                                       # as published (wire form)
    parsed: list                                       # [(introduced|None, fixed|None)]
    severity: int
    likelihood: int
    published_day: int
    exploited_day: Optional[int] = None


@dataclass
class Exposure:
    """One deployment exposed to one advisory, from the day it opened."""
    deployment_id: str
    advisory_id: str
    pk: tuple
    version: str                                       # as the latest scan wrote it
    key: tuple                                         # its comparable form
    opened_day: int
    fix_by: int
    closed_day: Optional[int] = None                   # the day it stopped holding, if it has
    versions: list = field(default_factory=list)       # [(day, text, key)] the scans reported

    def version_at(self, day: int) -> tuple:
        """`(text, key)` of the version the deployment ran at the end of `day`."""
        index = bisect.bisect_right(self.versions, day, key=lambda row: row[0]) - 1
        return self.versions[max(index, 0)][1:]

    def open_at(self, day: int) -> bool:
        """Whether the exposure was open at the end of `day`."""
        return self.opened_day <= day and (self.closed_day is None or self.closed_day > day)


class State:  # pylint: disable=too-many-instance-attributes
    """Everything the service knows, rebuilt from a reset body plus the journal."""

    def __init__(self, reset: dict):
        self.reset = reset
        self.team_ids = {t["team_id"] for t in reset["teams"]}
        self.token_of = {t["token"]: f"team:{t['team_id']}" for t in reset["teams"]}
        for role in ROLES:
            if reset[f"{role}_token"] is not None:      # None only before the first reset
                self.token_of[reset[f"{role}_token"]] = role
        self.current = {caller: token for token, caller in self.token_of.items()}
        self.ever_held = set(self.token_of)
        self.deployments = {
            d["deployment_id"]: Deployment(d["deployment_id"], d["team_id"], d["criticality"],
                                           list(d["windows"]),
                                           settings=[(-1, d["criticality"], list(d["windows"]))])
            for d in reset["deployments"]}
        self.releases: dict = {}          # pk -> sorted [(version key, version text)]
        self.released: dict = {}          # (pk, version key) -> text as released
        self.yanked: dict = {}            # pk -> {version keys yanked}
        self.indexes: dict = {}           # pk -> releases.PackageIndex (derived, cached)
        self.advisories: dict = {}
        self.by_package: dict = {}        # pk -> [advisory ids] in publication order
        self.runners: dict = {}           # pk -> {deployment ids that run it}
        self.exposures: dict = {}         # (deployment id, advisory id) -> Exposure
        self.by_deployment: dict = {d: {} for d in self.deployments}
        self.order: list = []             # sorted (deployment id, advisory id)
        self.orders: dict = {eco: [] for eco in ECOSYSTEMS}   # the same, one list per ecosystem
        self.plans: dict = {}             # day -> plan body
        self.max_day = 0
        self.floor = 0                    # earliest day `as_of` may name (after a stage-2 import)
        self.needs: dict = {}             # (pk, version key) -> ((required pk, low, high), ...)
        self.listed: dict = {}            # pk -> {(low, high)} that some release requires of it
        self.listers: dict = {}           # pk -> {packages some release of which requires it}
        self.via_cache = ViaCache()
        self.telling: dict = {}           # planning cache: (pk, key) -> what ranges tell it apart
        self.instances: dict = {}         # (deployment id, advisory id) -> [Exposure] in time order
        self.keys_ever: list = []         # sorted keys that ever had an exposure
        self.keys_ever_eco: dict = {eco: [] for eco in ECOSYSTEMS}
        self.all_instances: list = []     # every Exposure ever opened
        self.past: dict = {}              # as_of day -> cached snapshot (days before max_day)

    # --- lookups -------------------------------------------------------------------------

    def caller_of(self, token: str) -> Optional[str]:
        """The caller a live token acts as, or None."""
        return self.token_of.get(token)

    def weight(self, exposure: Exposure, day: int, criticality: Optional[int] = None) -> int:
        """Spec section 11: an open exposure's weight on `day`, with the criticality the
        deployment has then (default: the one it has now)."""
        advisory = self.advisories[exposure.advisory_id]
        if criticality is None:
            criticality = self.deployments[exposure.deployment_id].criticality
        value = criticality * advisory.severity
        if advisory.exploited_day is not None and advisory.exploited_day <= day:
            value *= 10
        if day > exposure.fix_by:
            value *= 5
        return value

    # --- exposure bookkeeping ----------------------------------------------------------

    def _open(self, deployment_id: str, advisory: Advisory, version: str, day: int) -> None:
        exposure = Exposure(deployment_id, advisory.advisory_id, advisory.pk, version[0],
                            version[1], day, day + fix_days(advisory.severity),
                            versions=[(day, version[0], version[1])])
        key = (deployment_id, advisory.advisory_id)
        self.exposures[key] = exposure
        self.by_deployment[deployment_id][advisory.advisory_id] = exposure
        bisect.insort(self.order, key)
        bisect.insort(self.orders[advisory.pk[0]], key)
        self.all_instances.append(exposure)
        history = self.instances.get(key)
        if history is None:
            self.instances[key] = [exposure]
            bisect.insort(self.keys_ever, key)
            bisect.insort(self.keys_ever_eco[advisory.pk[0]], key)
        else:
            history.append(exposure)

    def _close(self, deployment_id: str, advisory_id: str, day: int) -> None:
        key = (deployment_id, advisory_id)
        exposure = self.exposures.pop(key)
        exposure.closed_day = day
        del self.by_deployment[deployment_id][advisory_id]
        del self.order[bisect.bisect_left(self.order, key)]
        eco_order = self.orders[exposure.pk[0]]
        del eco_order[bisect.bisect_left(eco_order, key)]

    def holding(self, running: dict) -> dict:
        """{advisory id: (version text, key)} that a set of running packages is exposed to."""
        found = {}
        for pk, version in running.items():
            ids = self.by_package.get(pk)
            if not ids:
                continue
            for advisory_id in ids:
                if inside(version[1], self.advisories[advisory_id].parsed):
                    found[advisory_id] = version
        return found

    def reconcile(self, deployment: Deployment, day: int) -> None:
        """Open and close the exposures of a deployment after what it runs changed."""
        holding = self.holding(deployment.running)
        held = self.by_deployment[deployment.deployment_id]
        for advisory_id in [a for a in held if a not in holding]:
            self._close(deployment.deployment_id, advisory_id, day)
        for advisory_id, version in holding.items():
            if advisory_id in held:
                exposure = held[advisory_id]
                if exposure.version != version[0]:
                    exposure.versions.append((day, version[0], version[1]))
                exposure.version, exposure.key = version
            else:
                self._open(deployment.deployment_id, self.advisories[advisory_id], version, day)


# --- views --------------------------------------------------------------------------------

def deployment_view(deployment: Deployment) -> dict:
    """The `deployment` object of spec section 8."""
    return {"deployment_id": deployment.deployment_id, "team_id": deployment.team_id,
            "criticality": deployment.criticality, "windows": list(deployment.windows),
            "packages": [{"ecosystem": pk[0], "package": pk[1], "version": deployment.running[pk][0]}
                         for pk in sorted(deployment.running)],
            "last_scan_day": deployment.last_scan_day}


def advisory_view(advisory: Advisory) -> dict:
    """The `advisory` object of spec section 7."""
    return {"advisory_id": advisory.advisory_id, "ecosystem": advisory.pk[0],
            "package": advisory.pk[1], "ranges": [dict(r) for r in advisory.ranges], "severity": advisory.severity,
            "likelihood": advisory.likelihood, "published_day": advisory.published_day,
            "exploited_day": advisory.exploited_day}


def exposure_row(state: State, exposure: Exposure, version: str, running: dict, day: int) -> dict:
    """The exposure object of spec section 9 (and stage-3 `via`) for the end of `day`, when the
    deployment ran `running` and the exposure's package at `version`."""
    advisory = state.advisories[exposure.advisory_id]
    reached = state.via_cache.of(state.needs, running)[exposure.pk]
    return {"deployment_id": exposure.deployment_id, "advisory_id": exposure.advisory_id,
            "ecosystem": exposure.pk[0], "package": exposure.pk[1], "version": version,
            "via": list(reached), "opened_day": exposure.opened_day, "fix_by": exposure.fix_by,
            "exploited": advisory.exploited_day is not None and advisory.exploited_day <= day,
            "overdue": day > exposure.fix_by}


def exposure_view(state: State, exposure: Exposure) -> dict:
    """The exposure object as of the highest accepted day."""
    return exposure_row(state, exposure, exposure.version,
                        state.deployments[exposure.deployment_id].running, state.max_day)


def list_exposures(state: State, team_id: Optional[str], deployment_id: Optional[str],
                   limit: int, after: Optional[tuple], ecosystem: Optional[str] = None) -> dict:
    """`GET /exposures`: a page in (deployment id, advisory id) order, scoped to a team and
    optionally to the packages of one ecosystem."""
    order = state.order if ecosystem is None else state.orders[ecosystem]
    start = bisect.bisect_right(order, after) if after else 0
    if deployment_id is not None:
        start = max(start, bisect.bisect_left(order, (deployment_id, "")))
    rows, more = [], False
    for index in range(start, len(order)):
        key = order[index]
        if deployment_id is not None and key[0] != deployment_id:
            break
        if team_id is not None and state.deployments[key[0]].team_id != team_id:
            continue
        if len(rows) == limit:
            more = True
            break
        rows.append(exposure_view(state, state.exposures[key]))
    return {"exposures": rows, "has_more": more}


def summary(state: State) -> dict:
    """`GET /summary`: the fleet as of the highest accepted day."""
    day = state.max_day
    overdue = exploited = risk = 0
    for exposure in state.exposures.values():
        if day > exposure.fix_by:
            overdue += 1
        if state.advisories[exposure.advisory_id].exploited_day is not None:
            exploited += 1
        risk += state.weight(exposure, day)
    return {"day": day, "open_exposures": len(state.exposures), "overdue": overdue,
            "exploited_open": exploited, "risk": risk}


# --- commands -------------------------------------------------------------------------------

def release(state: State, body: dict):
    """`POST /releases`. A version already released under another spelling is the same one."""
    pk, text = (body["ecosystem"], body["package"]), body["version"]
    key = vkey(pk[0], text)
    if (pk, key) in state.released:
        raise conflict("already_released", f"{pk[1]} {text} is already released")
    state.released[(pk, key)] = text
    bisect.insort(state.releases.setdefault(pk, []), (key, text))
    needs, listed = [], state.listed
    for entry in body["requires"]:
        low, high = entry["range"]["introduced"], entry["range"]["fixed"]
        low = None if low is None else vkey(pk[0], low)
        high = None if high is None else vkey(pk[0], high)
        needs.append(((pk[0], entry["package"]), low, high))
        listed.setdefault((pk[0], entry["package"]), set()).add((low, high))
        state.listers.setdefault((pk[0], entry["package"]), set()).add(pk)
    state.needs[(pk, key)] = tuple(needs)
    return 201, {"release": {"ecosystem": pk[0], "package": pk[1], "version": text,
                             "day": body["day"],
                             "requires": [{"package": r["package"],
                                           "range": dict(r["range"])}
                                          for r in body["requires"]]}}


def yank(state: State, body: dict):
    """`POST /yanks`: from now on no plan upgrades to that release."""
    pk = (body["ecosystem"], body["package"])
    key = vkey(pk[0], body["version"])
    text = state.released.get((pk, key))
    if text is None:
        raise conflict("unknown_release", f"{pk[1]} {body['version']} has not been released")
    if key in state.yanked.get(pk, ()):
        raise conflict("already_yanked", f"{pk[1]} {text} is already yanked")
    state.yanked.setdefault(pk, set()).add(key)
    state.indexes.pop(pk, None)                   # derived data: rebuilt without the release
    return 200, {"yank": {"ecosystem": pk[0], "package": pk[1], "version": text,
                          "day": body["day"]}}


def freeze(state: State, body: dict):
    """`POST /freezes`: the deployment gets no upgrade on any day from `from` to `until`."""
    state.deployments[body["deployment_id"]].freezes.append((body["from"], body["until"]))
    return 201, {"freeze": {"deployment_id": body["deployment_id"], "from": body["from"],
                            "until": body["until"], "day": body["day"]}}


def advise(state: State, body: dict):
    """`POST /advisories`: publish and open exposures of deployments that already run it."""
    advisory_id = body["advisory_id"]
    if advisory_id in state.advisories:
        raise conflict("already_exists", f"advisory {advisory_id} exists")
    pk = (body["ecosystem"], body["package"])
    parsed = [(vkey(pk[0], r["introduced"]) if r["introduced"] is not None else None,
               vkey(pk[0], r["fixed"]) if r["fixed"] is not None else None)
              for r in body["ranges"]]
    advisory = Advisory(advisory_id, pk, [dict(r) for r in body["ranges"]], parsed,
                        body["severity"], body["likelihood"], body["day"])
    state.advisories[advisory_id] = advisory
    state.by_package.setdefault(pk, []).append(advisory_id)
    for deployment_id in sorted(state.runners.get(pk, ())):
        version = state.deployments[deployment_id].running[pk]
        if inside(version[1], parsed):
            state._open(deployment_id, advisory, version, body["day"])  # pylint: disable=protected-access
    return 201, {"advisory": advisory_view(advisory)}


def flag_exploited(state: State, advisory_id: str, body: dict):
    """`POST /advisories/{id}/exploited`."""
    advisory = state.advisories[advisory_id]
    if advisory.exploited_day is not None:
        raise conflict("already_exploited", f"advisory {advisory_id} is already exploited")
    advisory.exploited_day = body["day"]
    return 200, {"advisory": advisory_view(advisory)}


def scan(state: State, deployment_id: str, body: dict):
    """`POST /deployments/{id}/scans`: the list replaces everything the deployment runs."""
    new = {}
    for entry in body["packages"]:
        pk, text = (entry["ecosystem"], entry["package"]), entry["version"]
        key = vkey(pk[0], text)
        if (pk, key) not in state.released:
            raise conflict("unknown_release", f"{pk[1]} {text} has not been released")
        new[pk] = (text, key)
    deployment = state.deployments[deployment_id]
    for pk in deployment.running.keys() - new.keys():
        state.runners[pk].discard(deployment_id)
    for pk in new.keys() - deployment.running.keys():
        state.runners.setdefault(pk, set()).add(deployment_id)
    if deployment.scan_runs and deployment.scan_runs[-1] == new:
        new = deployment.scan_runs[-1]            # same map: one object keeps its via cached
    deployment.running = new
    deployment.last_scan_day = body["day"]
    deployment.scan_days.append(body["day"])
    deployment.scan_runs.append(new)
    state.reconcile(deployment, body["day"])
    return 200, {"deployment": deployment_view(deployment)}


def change(state: State, deployment_id: str, body: dict):
    """`POST /deployments/{id}/changes`: new criticality and/or windows from `day` on."""
    deployment = state.deployments[deployment_id]
    if "criticality" in body:
        deployment.criticality = body["criticality"]
    if "windows" in body:
        deployment.windows = list(body["windows"])
    deployment.settings.append((body["day"], deployment.criticality, list(deployment.windows)))
    return 200, {"deployment": deployment_view(deployment)}


def new_token(state: State, body: dict):
    """`POST /tokens`: give a caller a new token; its old one stops acting."""
    token = body["token"]
    if token in state.ever_held:
        raise conflict("token_taken", "that token is or was held")
    caller = body["role"] if "role" in body else f"team:{body['team_id']}"
    state.token_of.pop(state.current.get(caller), None)
    state.token_of[token] = caller
    state.current[caller] = token
    state.ever_held.add(token)
    shown = {"role": body["role"]} if "role" in body else {"team_id": body["team_id"]}
    return 200, {"token": {**shown, "day": body["day"]}}


def plan(state: State, body: dict, upgrades: Optional[list] = None, chooser=None):
    """`POST /plans`. A replay passes the `upgrades` it recorded; a live request asks the
    policy (`chooser(view)`, default the baseline) and is held to rules 3 and 4."""
    day, slots = body["day"], body["slots"]
    if day in state.plans:
        raise conflict("already_planned", f"day {day} already has a plan")
    if upgrades is None:
        upgrades = policy_module.choose_plan(state, day, slots, chooser)
    else:                         # a replay: what was recorded (a stage-1 plan names no ecosystem)
        upgrades = [policy_module.upgrade(u["deployment_id"], (u.get("ecosystem", "plain"),
                                                              u["package"]), u["version"])
                    for u in upgrades]
        if policy_module.check_upgrades(state, day, slots, upgrades):
            raise ApiError(422, "validation_failed", "recorded plan breaks the rules")
    state.plans[day] = {"day": day, "slots": slots, "upgrades": upgrades}
    return 201, {"plan": {"day": day, "slots": slots, "upgrades": [dict(u) for u in upgrades]}}


def execute(state: State, kind: str, target: Optional[str], body: dict,
            upgrades: Optional[list] = None, chooser=None):
    """Apply one validated command. Raises `ApiError` (state untouched) or returns
    `(status, body)` after raising the highest accepted day."""
    if kind == "release":
        result = release(state, body)
    elif kind == "advisory":
        result = advise(state, body)
    elif kind == "exploited":
        result = flag_exploited(state, target, body)
    elif kind == "scan":
        result = scan(state, target, body)
    elif kind == "change":
        result = change(state, target, body)
    elif kind == "yank":
        result = yank(state, body)
    elif kind == "freeze":
        result = freeze(state, body)
    elif kind == "token":
        result = new_token(state, body)
    elif kind == "plan":
        result = plan(state, body, upgrades, chooser)
    else:  # pragma: no cover - the router only produces the kinds above
        raise not_found(f"unknown command {kind}")
    state.max_day = max(state.max_day, body["day"])
    return result
