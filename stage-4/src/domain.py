"""Deterministic business rules: the state of the fleet and the commands that change it.

Nothing here knows about HTTP, SQLite or locks. A command is a validated request body; applying
it either returns the response `(status, body)` and mutates the state, or raises an `ApiError`
that leaves the state untouched. The same commands replay a journal (see `engine`).
"""
from __future__ import annotations

import bisect
from typing import Optional

from . import policy as policy_module
from . import timeline
from .errors import ApiError, conflict, not_found
from .models import Advisory, Deployment, Exposure
from .requirements import ViaCache
from .versions import ECOSYSTEMS, fix_days, inside, vkey

ROLES = ("feed", "scanner", "ops")
LATE = 14        # days below the highest accepted day a scan may be dated (stage 4)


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
        self.by_package: dict = {}        # pk -> [ids of the advisories in force] in publication order
        self.ever: dict = {}              # pk -> [ids of every advisory published], withdrawn too
        self.runners: dict = {}           # pk -> {deployment ids that run it}
        self.exposures: dict = {}         # (deployment id, advisory id) -> Exposure open now
        self.by_deployment: dict = {d: {} for d in self.deployments}
        self.order: list = []             # sorted (deployment id, advisory id) open now
        self.orders: dict = {eco: [] for eco in ECOSYSTEMS}   # the same, one list per ecosystem
        self.plans: dict = {}             # day -> plan body
        self.acceptances: dict = {}       # (deployment id, advisory id) -> [(from, until)]
        self.max_day = 0
        self.seq = 0                      # requests accepted: a request's place within its day
        self.mark_days: list = []         # each rise of the highest day: the day reached ...
        self.mark_seqs: list = []         # ... and the number of the request that reached it
        self.late_scans: list = []        # (seq, day, deployment id) of scans dated below max_day
        self.slack = LATE                 # days below the highest a scan may be dated
        self.scan_floor = 0               # no scan below it, no `known` below it (after an import)
        self.floor = 0                    # earliest day `as_of` may name (after a stage-2 import)
        self.needs: dict = {}             # (pk, version key) -> ((required pk, low, high), ...)
        self.listed: dict = {}            # pk -> {(low, high)} that some release requires of it
        self.listers: dict = {}           # pk -> {packages some release of which requires it}
        self.via_cache = ViaCache()
        self.telling: dict = {}           # planning cache: (pk, key) -> what ranges tell it apart
        self.past: dict = {}              # (as_of, known) -> cached snapshot (days before max_day)

    # --- lookups -------------------------------------------------------------------------

    def caller_of(self, token: str) -> Optional[str]:
        """The caller a live token acts as, or None."""
        return self.token_of.get(token)

    def accepted_until(self, deployment_id: str, advisory_id: str, day: int) -> Optional[int]:
        """The highest `until` among the acceptances covering `day`, or None."""
        found = self.acceptances.get((deployment_id, advisory_id))
        if found is None:
            return None
        best = None
        for start, until in found:
            if start <= day <= until and (best is None or until > best):
                best = until
        return best

    def cutoff(self, known: int) -> Optional[int]:
        """The number of the first request accepted with a day above `known`, or None when
        there is none: what was known on day `known` is the requests before it."""
        index = bisect.bisect_right(self.mark_days, known)
        return self.mark_seqs[index] if index < len(self.mark_days) else None

    def weight(self, exposure: Exposure, day: int, criticality: Optional[int] = None) -> int:
        """Spec section 11: an open exposure's weight on `day`, with the criticality the
        deployment has then (default: the one it has now). An accepted exposure weighs 0."""
        if self.acceptances and self.accepted_until(exposure.deployment_id,
                                                    exposure.advisory_id, day) is not None:
            return 0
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

    def _index(self, exposure: Exposure) -> None:
        """Make an exposure open now."""
        key = (exposure.deployment_id, exposure.advisory_id)
        self.exposures[key] = exposure
        self.by_deployment[exposure.deployment_id][exposure.advisory_id] = exposure
        bisect.insort(self.order, key)
        bisect.insort(self.orders[exposure.pk[0]], key)

    def _unindex(self, exposure: Exposure) -> None:
        """Make an exposure no longer open now (it stays in its deployment's history)."""
        key = (exposure.deployment_id, exposure.advisory_id)
        del self.exposures[key]
        del self.by_deployment[exposure.deployment_id][exposure.advisory_id]
        del self.order[bisect.bisect_left(self.order, key)]
        eco_order = self.orders[exposure.pk[0]]
        del eco_order[bisect.bisect_left(eco_order, key)]

    def _open(self, deployment_id: str, advisory: Advisory, version: str, day: int) -> None:
        exposure = Exposure(deployment_id, advisory.advisory_id, advisory.pk, version[0],
                            version[1], day, day + fix_days(advisory.severity))
        self.deployments[deployment_id].history.append(exposure)
        self._index(exposure)

    def _close(self, deployment_id: str, advisory_id: str, day: int) -> None:
        exposure = self.by_deployment[deployment_id][advisory_id]
        exposure.closed_day = day
        self._unindex(exposure)

    def rebuild(self, deployment: Deployment) -> None:
        """Work a deployment's exposures out again, moment by moment (after a late scan)."""
        fresh = timeline.build(self, deployment)
        for exposure in list(self.by_deployment[deployment.deployment_id].values()):
            self._unindex(exposure)
        deployment.history = fresh
        for exposure in fresh:
            if exposure.closed_day is None:
                self._index(exposure)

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
                held[advisory_id].version, held[advisory_id].key = version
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
    """The `advisory` object of spec section 7 (stage 4: as last amended)."""
    return {"advisory_id": advisory.advisory_id, "ecosystem": advisory.pk[0],
            "package": advisory.pk[1], "ranges": [dict(r) for r in advisory.ranges],
            "severity": advisory.severity, "likelihood": advisory.likelihood,
            "published_day": advisory.published_day, "exploited_day": advisory.exploited_day,
            "amended_day": advisory.amended_day, "withdrawn_day": advisory.withdrawn_day}


def exposure_row(state: State, exposure: Exposure, running: dict, day: int,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                 fix_by: int, exploited: bool, until: Optional[int]) -> dict:
    """The exposure object of spec section 9 (stage-3 `via`, stage-4 `accepted_until`) for the
    end of `day`, when the deployment ran `running`."""
    reached = state.via_cache.of(state.needs, running)[exposure.pk]
    return {"deployment_id": exposure.deployment_id, "advisory_id": exposure.advisory_id,
            "ecosystem": exposure.pk[0], "package": exposure.pk[1],
            "version": running[exposure.pk][0], "via": list(reached),
            "opened_day": exposure.opened_day, "fix_by": fix_by, "exploited": exploited,
            "overdue": until is None and day > fix_by, "accepted_until": until}


def exposure_view(state: State, exposure: Exposure) -> dict:
    """The exposure object as of the highest accepted day."""
    day = state.max_day
    until = state.accepted_until(exposure.deployment_id, exposure.advisory_id, day) \
        if state.acceptances else None
    return exposure_row(state, exposure, state.deployments[exposure.deployment_id].running, day,
                        exposure.fix_by,
                        state.advisories[exposure.advisory_id].exploited_day is not None, until)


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
        if day > exposure.fix_by and (not state.acceptances or state.accepted_until(
                exposure.deployment_id, exposure.advisory_id, day) is None):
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
                        body["severity"], body["likelihood"], body["day"],
                        revisions=[(body["day"], state.seq + 1, parsed, body["severity"])])
    state.advisories[advisory_id] = advisory
    state.by_package.setdefault(pk, []).append(advisory_id)
    state.ever.setdefault(pk, []).append(advisory_id)
    for deployment_id in sorted(state.runners.get(pk, ())):
        version = state.deployments[deployment_id].running[pk]
        if inside(version[1], parsed):
            state._open(deployment_id, advisory, version, body["day"])  # pylint: disable=protected-access
    return 201, {"advisory": advisory_view(advisory)}


def flag_exploited(state: State, advisory_id: str, body: dict):
    """`POST /advisories/{id}/exploited`: `since`, when given, is the day it was first exploited."""
    advisory = state.advisories[advisory_id]
    if advisory.withdrawn is not None:
        raise conflict("withdrawn", f"advisory {advisory_id} is withdrawn")
    if advisory.exploited_day is not None:
        raise conflict("already_exploited", f"advisory {advisory_id} is already exploited")
    since = body.get("since", body["day"])
    if since < advisory.published_day:
        raise conflict("before_publication", f"advisory {advisory_id} was published on day "
                                             f"{advisory.published_day}")
    advisory.exploited_day, advisory.flag_day = since, body["day"]
    return 200, {"advisory": advisory_view(advisory)}


def amend(state: State, advisory_id: str, body: dict):
    """`POST /advisories/{id}/amendments`: from now on the advisory has the new ranges and/or
    severity; exposures open or close accordingly."""
    advisory = state.advisories[advisory_id]
    if advisory.withdrawn is not None:
        raise conflict("withdrawn", f"advisory {advisory_id} is withdrawn")
    day, pk = body["day"], advisory.pk
    if "ranges" in body:
        advisory.ranges = [dict(r) for r in body["ranges"]]
        advisory.parsed = [(vkey(pk[0], r["introduced"]) if r["introduced"] is not None else None,
                            vkey(pk[0], r["fixed"]) if r["fixed"] is not None else None)
                           for r in body["ranges"]]
        index = state.indexes.get(pk)
        if index is not None:                         # derived data: masks of the old ranges
            index.masks.pop(advisory_id, None)
            index.closing.pop(advisory_id, None)
    if "severity" in body:
        advisory.severity = body["severity"]
    advisory.amended_day = day
    advisory.revisions.append((day, state.seq + 1, advisory.parsed, advisory.severity))
    for deployment_id in sorted(state.runners.get(pk, ())):
        version = state.deployments[deployment_id].running[pk]
        held = state.by_deployment[deployment_id].get(advisory_id)
        if inside(version[1], advisory.parsed):
            if held is None:
                state._open(deployment_id, advisory, version, day)  # pylint: disable=protected-access
            else:
                held.fix_by = held.opened_day + fix_days(advisory.severity)
        elif held is not None:
            state._close(deployment_id, advisory_id, day)  # pylint: disable=protected-access
    return 200, {"advisory": advisory_view(advisory)}


def withdraw(state: State, advisory_id: str, body: dict):
    """`POST /advisories/{id}/withdrawal`: from now on the advisory exposes nothing."""
    advisory = state.advisories[advisory_id]
    if advisory.withdrawn is not None:
        raise conflict("withdrawn", f"advisory {advisory_id} is withdrawn")
    day, pk = body["day"], advisory.pk
    advisory.withdrawn = (day, state.seq + 1)
    state.by_package[pk].remove(advisory_id)
    for deployment_id in sorted(state.runners.get(pk, ())):
        if advisory_id in state.by_deployment[deployment_id]:
            state._close(deployment_id, advisory_id, day)  # pylint: disable=protected-access
    return 200, {"advisory": advisory_view(advisory)}


def accept(state: State, body: dict):
    """`POST /acceptances`: the team accepts the risk of an open exposure until a day."""
    deployment_id, advisory_id = body["deployment_id"], body["advisory_id"]
    if advisory_id not in state.by_deployment[deployment_id]:
        raise conflict("not_exposed", f"{deployment_id} has no open exposure to {advisory_id}")
    state.acceptances.setdefault((deployment_id, advisory_id), []).append(
        (body["day"], body["until"]))
    return 201, {"acceptance": {"deployment_id": deployment_id, "advisory_id": advisory_id,
                                "from": body["day"], "until": body["until"]}}


def scan(state: State, deployment_id: str, body: dict):
    """`POST /deployments/{id}/scans`: the list replaces everything the deployment runs, from
    the scan's moment until the deployment's next scan."""
    new = {}
    for entry in body["packages"]:
        pk, text = (entry["ecosystem"], entry["package"]), entry["version"]
        key = vkey(pk[0], text)
        if (pk, key) not in state.released:
            raise conflict("unknown_release", f"{pk[1]} {text} has not been released")
        new[pk] = (text, key)
    deployment = state.deployments[deployment_id]
    day, seq = body["day"], state.seq + 1
    if day >= state.max_day:                      # the newest moment: the common case
        if deployment.scan_runs and deployment.scan_runs[-1] == new:
            new = deployment.scan_runs[-1]        # same map: one object keeps its via cached
        _run(state, deployment, new)
        deployment.last_scan_day = day
        deployment.scan_days.append(day)
        deployment.scan_seqs.append(seq)
        deployment.scan_runs.append(new)
        state.reconcile(deployment, day)
    else:                                         # a late scan: its moment is in the past
        at = bisect.bisect_right(deployment.scan_days, day)
        deployment.scan_days.insert(at, day)
        deployment.scan_seqs.insert(at, seq)
        deployment.scan_runs.insert(at, new)
        if deployment.scan_runs[-1] is not deployment.running:
            _run(state, deployment, deployment.scan_runs[-1])
        deployment.last_scan_day = deployment.scan_days[-1]
        state.late_scans.append((seq, day, deployment_id))
        state.past.clear()
        state.rebuild(deployment)
    return 200, {"deployment": deployment_view(deployment)}


def _run(state: State, deployment: Deployment, new: dict) -> None:
    """Make `new` what the deployment runs now."""
    for pk in deployment.running.keys() - new.keys():
        state.runners[pk].discard(deployment.deployment_id)
    for pk in new.keys() - deployment.running.keys():
        state.runners.setdefault(pk, set()).add(deployment.deployment_id)
    deployment.running = new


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
    elif kind == "amendment":
        result = amend(state, target, body)
    elif kind == "withdrawal":
        result = withdraw(state, target, body)
    elif kind == "scan":
        result = scan(state, target, body)
    elif kind == "change":
        result = change(state, target, body)
    elif kind == "yank":
        result = yank(state, body)
    elif kind == "freeze":
        result = freeze(state, body)
    elif kind == "acceptance":
        result = accept(state, body)
    elif kind == "token":
        result = new_token(state, body)
    elif kind == "plan":
        result = plan(state, body, upgrades, chooser)
    else:  # pragma: no cover - the router only produces the kinds above
        raise not_found(f"unknown command {kind}")
    state.seq += 1
    if body["day"] > state.max_day:
        state.max_day = body["day"]
        state.mark_days.append(body["day"])
        state.mark_seqs.append(state.seq)
    return result
