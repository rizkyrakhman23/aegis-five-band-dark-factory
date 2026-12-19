"""The mutating commands: which callers may issue each, how its body is validated."""
from __future__ import annotations

from . import validation as v

# kind -> (callers allowed, body parser); a team caller is written "team"
COMMANDS = {
    "release": (("feed",), v.parse_release),
    "yank": (("feed",), v.parse_yank),
    "advisory": (("feed",), v.parse_advisory),
    "exploited": (("feed",), v.parse_exploited),
    "amendment": (("feed",), v.parse_amendment),
    "withdrawal": (("feed",), v.parse_day_only),
    "scan": (("scanner",), v.parse_scan),
    "change": (("ops",), v.parse_change),
    "freeze": (("team", "ops"), v.parse_freeze),
    "acceptance": (("team", "ops"), v.parse_acceptance),
    "token": (("ops",), v.parse_token),
    "plan": (("ops",), v.parse_plan),
}
# kinds whose request names a deployment / an advisory in its path
DEPLOYMENT_TARGET = ("scan", "change")
ADVISORY_TARGET = ("exploited", "amendment", "withdrawal")
# kinds whose body names a deployment (unknown, or another team's, is 404)
DEPLOYMENT_IN_BODY = ("freeze", "acceptance")


def parse(state, kind: str, target, raw):
    """The clean body of a request of `kind` (an amendment's ranges are in the ecosystem of
    the advisory named in the path)."""
    parser = COMMANDS[kind][1]
    if kind == "amendment":
        return parser(raw, state.advisories[target].pk[0])
    return parser(raw)
