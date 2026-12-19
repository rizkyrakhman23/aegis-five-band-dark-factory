"""HTTP semantics, independent of the socket: routing, authentication, roles, path ids, body
validation and error mapping, in the order of spec section 4.

`Api.handle(method, target, headers, raw_body)` returns `(status, document or None)`.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

from . import domain, history, ui
from .commands import ADVISORY_TARGET, DEPLOYMENT_IN_BODY, DEPLOYMENT_TARGET, parse
from .engine import Engine
from .errors import ApiError, conflict, not_found, validation
from .validation import is_int, parse_reset
from .versions import ECOSYSTEMS, ID_RE

# route key -> (method, pattern segments); {} marks a path id
ROUTES = {
    ("GET", "/health"): "health",
    ("GET", "/_test/export"): "export",
    ("POST", "/_test/reset"): "reset",
    ("POST", "/_test/import"): "import",
    ("GET", "/dashboard"): "dashboard",
    ("GET", "/dashboard/data"): "dashboard_data",
    ("POST", "/releases"): "release",
    ("POST", "/yanks"): "yank",
    ("POST", "/freezes"): "freeze",
    ("POST", "/acceptances"): "acceptance",
    ("POST", "/advisories"): "advisory",
    ("POST", "/plans"): "plan",
    ("POST", "/tokens"): "token",
    ("GET", "/exposures"): "exposures",
    ("GET", "/summary"): "summary",
}
ID_ROUTES = (          # (method, prefix, suffix, name, roles allowed)
    ("POST", "advisories", "exploited", "exploited"),
    ("POST", "advisories", "amendments", "amendment"),
    ("POST", "advisories", "withdrawal", "withdrawal"),
    ("GET", "advisories", "", "get_advisory"),
    ("POST", "deployments", "scans", "scan"),
    ("POST", "deployments", "changes", "change"),
    ("GET", "deployments", "", "get_deployment"),
)
# endpoint -> callers that may use it (None: anyone)
ALLOWED = {
    "release": ("feed",), "yank": ("feed",), "advisory": ("feed",), "exploited": ("feed",),
    "amendment": ("feed",), "withdrawal": ("feed",),
    "freeze": ("ops", "team"), "acceptance": ("ops", "team"),
    "scan": ("scanner",), "change": ("ops",), "token": ("ops",), "plan": ("ops",),
    "get_advisory": ("ops",), "summary": ("ops",),
    "get_deployment": ("ops", "team"), "exposures": ("ops", "team"),
}
MAX_LIMIT, DEFAULT_LIMIT = 500, 100
DASHBOARD_ROWS = 50


def _refuse(_constant):
    raise ValueError("not JSON")


_DECODER = json.JSONDecoder(parse_constant=_refuse)       # NaN and Infinity are not JSON


def _json(raw: bytes):
    """Parse a request body; anything that is not JSON is `422`."""
    try:
        return _DECODER.decode(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise validation("body is not valid JSON") from None


class Page:  # pylint: disable=too-few-public-methods
    """A non-JSON answer (the dashboard): bytes and their media type."""

    def __init__(self, body: bytes, content_type: str):
        self.body, self.content_type = body, content_type


class Api:
    """The service's request handling over an `Engine`."""

    def __init__(self, engine: Engine):
        self.engine = engine

    # --- routing ---------------------------------------------------------------------------

    @staticmethod
    def route(method: str, path: str):
        """`(name, path id or None)`; raises 404/405 for what is not a route."""
        if path != "/" and path.endswith("/"):
            path = path.rstrip("/")
        names = [name for (verb, route), name in ROUTES.items() if route == path]
        if names:
            hit = ROUTES.get((method, path))
            if hit is None:
                raise ApiError(405, "method_not_allowed", f"{method} is not allowed here")
            return hit, None
        parts = path.split("/")
        if len(parts) in (3, 4) and parts[0] == "":
            known = False
            for verb, prefix, suffix, name in ID_ROUTES:
                if parts[1] == prefix and (parts[3] if len(parts) == 4 else "") == suffix:
                    known = True
                    if verb == method:
                        return name, parts[2]
            if known:
                raise ApiError(405, "method_not_allowed", f"{method} is not allowed here")
        raise not_found("no such endpoint")

    # --- entry ------------------------------------------------------------------------------

    def handle(self, method: str, target: str, headers, raw: bytes):
        """Answer one request."""
        engine = self.engine
        ticket = 0
        try:
            split = urlsplit(target)
            name, ident = self.route(method, split.path)
            if name in ("health", "export", "reset", "import"):
                return self._test_or_health(name, raw)
            if name == "dashboard":
                return 200, Page(ui.page(), "text/html; charset=utf-8")
            if name == "dashboard_data":
                return 200, self._dashboard_data(split.query, headers)
            # dict reads are atomic: the lookups before the mutation need not queue on the
            # engine lock (fewer lock hand-offs between the 50 threads of a burst)
            caller = engine.state.caller_of(self._token(headers))
            ticket = engine.journal.issued
            if caller is None:
                raise ApiError(401, "unauthenticated", "missing or unknown token")
            kind = "team" if caller.startswith("team:") else caller
            if kind not in ALLOWED[name]:
                raise ApiError(403, "forbidden", "this token may not make this call")
            result = self._dispatch(name, ident, caller, split.query, headers, raw)
            engine.journal.wait(ticket)
            return result
        except ApiError as error:
            if ticket:
                engine.journal.wait(ticket)
            return error.status, error.body()

    @staticmethod
    def _token(headers) -> str:
        value = headers.get("Authorization") or ""
        scheme, _, token = value.partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    # --- endpoints --------------------------------------------------------------------------

    def _test_or_health(self, name: str, raw: bytes):
        engine = self.engine
        if name == "health":
            return 200, {"status": "ok"}
        if name == "export":
            return 200, engine.export()
        document = _json(raw)
        if name == "reset":
            engine.reset(parse_reset(document))
        else:
            engine.import_document(document)
        return 204, None

    def _dispatch(self, name, ident, caller, query, headers, raw):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        engine = self.engine
        if name == "get_deployment":
            return 200, {"deployment": engine.read(
                lambda s: self._deployment(s, ident, caller, query))}
        if name == "get_advisory":
            return 200, {"advisory": engine.read(lambda s: self._advisory(s, ident))}
        if name == "summary":
            return 200, engine.read(lambda s: self._summary(s, query))
        if name == "exposures":
            return 200, self._exposures(caller, query)
        return self._mutation(name, ident, caller, headers, raw)

    @staticmethod
    def _as_of(state, params: dict):
        """The `as_of` day the query names, or None when it names none."""
        if "as_of" not in params:
            return None
        return history.parse_as_of(state, params["as_of"][0])

    @staticmethod
    def _known(state, params: dict, as_of):
        """The `known` day the query names (stage 4), or None when it names none."""
        if "known" not in params:
            return None
        return history.parse_known(state, params["known"][0], as_of)

    @staticmethod
    def _deployment(state, deployment_id, caller, query=""):
        deployment = state.deployments.get(deployment_id)
        if deployment is None or (caller.startswith("team:") and
                                  caller != f"team:{deployment.team_id}"):
            raise not_found("no such deployment")
        as_of = Api._as_of(state, parse_qs(query, keep_blank_values=True))
        if as_of is None:
            return domain.deployment_view(deployment)
        return history.deployment_view(state, deployment, as_of)

    @staticmethod
    def _summary(state, query):
        params = parse_qs(query, keep_blank_values=True)
        as_of = Api._as_of(state, params)
        known = Api._known(state, params, as_of)
        return domain.summary(state) if as_of is None else history.summary(state, as_of, known)

    @staticmethod
    def _advisory(state, advisory_id):
        advisory = state.advisories.get(advisory_id)
        if advisory is None:
            raise not_found("no such advisory")
        return domain.advisory_view(advisory)

    def _dashboard_data(self, query: str, headers) -> dict:
        """What the dashboard shows: the summary and the first exposures of an ecosystem, read
        together, for the ops token only. Every outcome is a `200` (the page reads `ok`), so a
        wrong token is an on-page message and not a failed request in the browser's console."""
        engine = self.engine
        caller = engine.state.caller_of(self._token(headers))
        if caller is None:
            return {"ok": False, "reason": "unknown"}
        if caller != "ops":
            return {"ok": False, "reason": "forbidden"}
        params = parse_qs(query, keep_blank_values=True)
        ecosystem = params.get("ecosystem", [""])[0]
        if ecosystem and ecosystem not in ECOSYSTEMS:
            return {"ok": False, "reason": "ecosystem"}

        def read(state):
            as_of = self._as_of(state, params)
            if as_of is None:
                return domain.summary(state), domain.list_exposures(
                    state, None, None, DASHBOARD_ROWS, None, ecosystem or None)["exposures"]
            return history.summary(state, as_of, None), history.list_exposures(
                state, as_of, None, None, None, DASHBOARD_ROWS, None, ecosystem or None)["exposures"]
        try:
            summary, rows = engine.read(read)
        except ApiError:
            return {"ok": False, "reason": "as_of"}
        return {"ok": True, "summary": summary, "exposures": rows}

    def _exposures(self, caller: str, query: str):
        params = parse_qs(query, keep_blank_values=True)
        team_id = caller[5:] if caller.startswith("team:") else None
        deployment_id = params["deployment_id"][0] if "deployment_id" in params else None
        if deployment_id is not None:
            self.engine.read(lambda s: self._deployment(s, deployment_id, caller))
        limit = DEFAULT_LIMIT
        if "limit" in params:
            text = params["limit"][0]
            if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= MAX_LIMIT:
                raise validation("limit must be an integer from 1 to 500")
            limit = int(text)
        ecosystem = None
        if "ecosystem" in params:
            ecosystem = params["ecosystem"][0]
            if ecosystem not in ECOSYSTEMS:
                raise validation("ecosystem must be plain, wren, heron or crane")
        after = None
        if "after" in params:
            parts = params["after"][0].split("/")
            if len(parts) != 2 or not all(ID_RE.fullmatch(p) for p in parts):
                raise validation("after must be <deployment_id>/<advisory_id>")
            after = (parts[0], parts[1])

        def read(state):
            as_of = self._as_of(state, params)
            known = self._known(state, params, as_of)
            if as_of is None:
                return domain.list_exposures(state, team_id, deployment_id, limit, after,
                                             ecosystem)
            return history.list_exposures(state, as_of, known, team_id, deployment_id, limit,
                                          after, ecosystem)
        return self.engine.read(read)

    def _mutation(self, name, ident, caller, headers, raw):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        engine = self.engine
        if name in DEPLOYMENT_TARGET or name in ADVISORY_TARGET:
            known = engine.state.deployments if name in DEPLOYMENT_TARGET \
                else engine.state.advisories
            if ident not in known:
                raise not_found("no such id")
        body = parse(engine.state, name, ident, _json(raw) if raw.strip() else None)
        if name == "token" and "team_id" in body:
            if body["team_id"] not in engine.state.team_ids:
                raise not_found("no such team")
        if name in DEPLOYMENT_IN_BODY:
            deployment = engine.state.deployments.get(body["deployment_id"])
            if deployment is None or (caller.startswith("team:") and
                                      caller != f"team:{deployment.team_id}"):
                raise not_found("no such deployment")
        key = headers.get("Idempotency-Key")
        if key is None or not 1 <= len(key) <= 200:
            raise validation("Idempotency-Key header must be 1 to 200 characters")
        return engine.mutate(caller, key, name, ident, body)
