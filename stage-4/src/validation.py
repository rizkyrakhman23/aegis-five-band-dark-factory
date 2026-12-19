"""Strict request-body schemas (spec section 4: malformed, missing, mistyped, out-of-range or
unknown fields are `422 validation_failed`, at every depth).

Each `parse_*` returns a clean copy of the body holding exactly the fields the endpoint names,
or raises `ApiError`. Nothing here reads or changes service state.
"""
from __future__ import annotations

from .errors import validation
from .versions import DEFAULT_ECOSYSTEM, ECOSYSTEMS, parse_version, valid_id, valid_name

MAX_RANGES = 10


def is_int(value) -> bool:
    """A JSON integer (a bool is not one)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _object(value, required: tuple, optional: tuple = (), what: str = "body") -> dict:
    if not isinstance(value, dict):
        raise validation(f"{what} must be a JSON object")
    unknown = set(value) - set(required) - set(optional)
    if unknown:
        raise validation(f"unknown field in {what}: {sorted(unknown)[0]}")
    missing = [name for name in required if name not in value]
    if missing:
        raise validation(f"missing field in {what}: {missing[0]}")
    return value


def _bounded(value, low: int, high, what: str) -> int:
    if not is_int(value) or value < low or (high is not None and value > high):
        raise validation(f"{what} must be an integer from {low}" +
                         (f" to {high}" if high is not None else " up"))
    return value


def _day(value) -> int:
    return _bounded(value, 0, None, "day")


def _name(value, what: str = "package") -> str:
    if not valid_name(value):
        raise validation(f"{what} is not a package name")
    return value


def _ecosystem(body: dict) -> str:
    """The ecosystem a body names; `plain` when it names none."""
    value = body.get("ecosystem", DEFAULT_ECOSYSTEM)
    if not isinstance(value, str) or value not in ECOSYSTEMS:
        raise validation("ecosystem must be plain, wren, heron or crane")
    return value


def _version(ecosystem: str, value, what: str = "version") -> str:
    if parse_version(ecosystem, value) is None:
        raise validation(f"{what} is not a {ecosystem} version")
    return value


def parse_yank(body) -> dict:
    """`POST /yanks`: the release fields without requirements."""
    body = _object(body, ("package", "version", "day"), ("ecosystem",))
    ecosystem = _ecosystem(body)
    return {"ecosystem": ecosystem, "package": _name(body["package"]),
            "version": _version(ecosystem, body["version"]), "day": _day(body["day"])}


def _range(value, ecosystem: str) -> dict:
    value = _object(value, ("introduced", "fixed"), what="range")
    introduced, fixed = value["introduced"], value["fixed"]
    for name, item in (("introduced", introduced), ("fixed", fixed)):
        if item is not None:
            _version(ecosystem, item, name)
    if introduced is not None and fixed is not None and \
            not parse_version(ecosystem, introduced) < parse_version(ecosystem, fixed):
        raise validation("introduced must be older than fixed")
    return {"introduced": introduced, "fixed": fixed}


MAX_REQUIRES = 10


def _requirements(value, ecosystem: str, own: str) -> list:
    """A release's `requires`: up to 10 distinct packages other than its own, each with a range
    in the release's ecosystem (a requirement carries no ecosystem of its own)."""
    if not isinstance(value, list) or len(value) > MAX_REQUIRES:
        raise validation("requires must be a list of at most 10 requirements")
    seen, clean = set(), []
    for entry in value:
        entry = _object(entry, ("package", "range"), what="requirement")
        name = _name(entry["package"], "required package")
        if name == own:
            raise validation("a release cannot require its own package")
        if name in seen:
            raise validation(f"package {name} is required twice")
        seen.add(name)
        clean.append({"package": name, "range": _range(entry["range"], ecosystem)})
    return clean


def parse_release(body) -> dict:
    """`POST /releases`."""
    body = _object(body, ("package", "version", "day"), ("ecosystem", "requires"))
    ecosystem = _ecosystem(body)
    package = _name(body["package"])
    return {"ecosystem": ecosystem, "package": package,
            "version": _version(ecosystem, body["version"]), "day": _day(body["day"]),
            "requires": _requirements(body.get("requires", []), ecosystem, package)}


def parse_advisory(body) -> dict:
    """`POST /advisories`."""
    body = _object(body, ("advisory_id", "package", "ranges", "severity", "likelihood", "day"),
                   ("ecosystem",))
    ecosystem = _ecosystem(body)
    if not valid_id(body["advisory_id"]):
        raise validation("advisory_id is not an id")
    ranges = body["ranges"]
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= MAX_RANGES:
        raise validation("ranges must hold 1 to 10 ranges")
    return {"advisory_id": body["advisory_id"], "ecosystem": ecosystem,
            "package": _name(body["package"]),
            "ranges": [_range(r, ecosystem) for r in ranges],
            "severity": _bounded(body["severity"], 0, 100, "severity"),
            "likelihood": _bounded(body["likelihood"], 0, 1000, "likelihood"),
            "day": _day(body["day"])}


def parse_day_only(body) -> dict:
    """`POST /advisories/{id}/withdrawal`."""
    return {"day": _day(_object(body, ("day",))["day"])}


def parse_exploited(body) -> dict:
    """`POST /advisories/{id}/exploited`: `since`, when given, is a day from 0 to the flag's."""
    body = _object(body, ("day",), ("since",))
    clean = {"day": _day(body["day"])}
    if "since" in body:
        clean["since"] = _bounded(body["since"], 0, clean["day"], "since")
    return clean


def parse_amendment(body, ecosystem: str) -> dict:
    """`POST /advisories/{id}/amendments`: `day` and at least one of `ranges` and `severity`,
    each as for a publication (the ranges in the advisory's `ecosystem`)."""
    body = _object(body, ("day",), ("ranges", "severity"))
    if "ranges" not in body and "severity" not in body:
        raise validation("an amendment needs ranges or severity")
    clean = {"day": _day(body["day"])}
    if "ranges" in body:
        ranges = body["ranges"]
        if not isinstance(ranges, list) or not 1 <= len(ranges) <= MAX_RANGES:
            raise validation("ranges must hold 1 to 10 ranges")
        clean["ranges"] = [_range(r, ecosystem) for r in ranges]
    if "severity" in body:
        clean["severity"] = _bounded(body["severity"], 0, 100, "severity")
    return clean


def parse_acceptance(body) -> dict:
    """`POST /acceptances`: `until` is a day, at least `day`."""
    body = _object(body, ("deployment_id", "advisory_id", "until", "day"))
    for name in ("deployment_id", "advisory_id"):
        if not valid_id(body[name]):
            raise validation(f"{name} is not an id")
    day = _day(body["day"])
    return {"deployment_id": body["deployment_id"], "advisory_id": body["advisory_id"],
            "until": _bounded(body["until"], day, None, "until"), "day": day}


def parse_scan(body) -> dict:
    """`POST /deployments/{id}/scans`."""
    body = _object(body, ("day", "packages"))
    if not isinstance(body["packages"], list):
        raise validation("packages must be a list")
    seen, packages = set(), []
    for entry in body["packages"]:
        entry = _object(entry, ("package", "version"), ("ecosystem",), what="package entry")
        ecosystem = _ecosystem(entry)
        package = _name(entry["package"])
        if (ecosystem, package) in seen:
            raise validation(f"package {package} is listed twice")
        seen.add((ecosystem, package))
        packages.append({"ecosystem": ecosystem, "package": package,
                         "version": _version(ecosystem, entry["version"])})
    return {"day": _day(body["day"]), "packages": packages}


def parse_freeze(body) -> dict:
    """`POST /freezes`: `from` is at least `day`, `until` at least `from`."""
    body = _object(body, ("deployment_id", "from", "until", "day"))
    if not valid_id(body["deployment_id"]):
        raise validation("deployment_id is not an id")
    day = _day(body["day"])
    start = _bounded(body["from"], day, None, "from")
    return {"deployment_id": body["deployment_id"], "from": start,
            "until": _bounded(body["until"], start, None, "until"), "day": day}


def _windows(value) -> list:
    if not isinstance(value, list) or not value or not all(
            is_int(w) and 0 <= w <= 6 for w in value) or len(set(value)) != len(value):
        raise validation("windows must be a non-empty list of distinct integers from 0 to 6")
    return list(value)


def _criticality(value) -> int:
    return _bounded(value, 1, 5, "criticality")


def parse_change(body) -> dict:
    """`POST /deployments/{id}/changes`."""
    body = _object(body, ("day",), ("criticality", "windows"))
    if "criticality" not in body and "windows" not in body:
        raise validation("a change needs criticality or windows")
    clean = {"day": _day(body["day"])}
    if "criticality" in body:
        clean["criticality"] = _criticality(body["criticality"])
    if "windows" in body:
        clean["windows"] = _windows(body["windows"])
    return clean


def parse_token(body) -> dict:
    """`POST /tokens`: a new `token` for exactly one of `role` (feed, scanner) or `team_id`."""
    body = _object(body, ("token", "day"), ("role", "team_id"))
    if ("role" in body) == ("team_id" in body):
        raise validation("name exactly one of role or team_id")
    token = body["token"]
    if not isinstance(token, str) or not token:
        raise validation("token must be a non-empty string")
    clean = {"token": token, "day": _day(body["day"])}
    if "role" in body:
        if body["role"] not in ("feed", "scanner"):
            raise validation("role must be feed or scanner")
        clean["role"] = body["role"]
    else:
        if not isinstance(body["team_id"], str):
            raise validation("team_id must be a string")
        clean["team_id"] = body["team_id"]
    return clean


def parse_plan(body) -> dict:
    """`POST /plans`."""
    body = _object(body, ("day", "slots"))
    return {"day": _day(body["day"]), "slots": _bounded(body["slots"], 0, 1000, "slots")}


def parse_reset(body) -> dict:
    """`POST /_test/reset`: the whole fleet, checked before anything is replaced."""
    body = _object(body, ("teams", "deployments", "feed_token", "scanner_token", "ops_token"))
    tokens = []
    for name in ("feed_token", "scanner_token", "ops_token"):
        if not isinstance(body[name], str) or not body[name]:
            raise validation(f"{name} must be a non-empty string")
        tokens.append(body[name])
    if not isinstance(body["teams"], list) or not isinstance(body["deployments"], list):
        raise validation("teams and deployments must be lists")
    teams = []
    for entry in body["teams"]:
        entry = _object(entry, ("team_id", "token"), what="team")
        if not valid_id(entry["team_id"]):
            raise validation("team_id is not an id")
        if not isinstance(entry["token"], str) or not entry["token"]:
            raise validation("team token must be a non-empty string")
        teams.append({"team_id": entry["team_id"], "token": entry["token"]})
        tokens.append(entry["token"])
    if len({t["team_id"] for t in teams}) != len(teams) or len(set(tokens)) != len(tokens):
        raise validation("team ids and tokens must be unique")
    team_ids = {t["team_id"] for t in teams}
    deployments = []
    for entry in body["deployments"]:
        entry = _object(entry, ("deployment_id", "team_id", "criticality", "windows"),
                        what="deployment")
        if not valid_id(entry["deployment_id"]):
            raise validation("deployment_id is not an id")
        if not isinstance(entry["team_id"], str) or entry["team_id"] not in team_ids:
            raise validation("deployment names a team that is not listed")
        deployments.append({"deployment_id": entry["deployment_id"], "team_id": entry["team_id"],
                            "criticality": _criticality(entry["criticality"]),
                            "windows": _windows(entry["windows"])})
    if len({d["deployment_id"] for d in deployments}) != len(deployments):
        raise validation("deployment ids must be unique")
    return {"teams": teams, "deployments": deployments, "feed_token": body["feed_token"],
            "scanner_token": body["scanner_token"], "ops_token": body["ops_token"]}
