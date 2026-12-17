"""The mutating commands: which callers may issue each, how its body is validated."""
from __future__ import annotations

from . import validation as v

# kind -> (callers allowed, body parser); a team caller is written "team"
COMMANDS = {
    "release": (("feed",), v.parse_release),
    "yank": (("feed",), v.parse_yank),
    "advisory": (("feed",), v.parse_advisory),
    "exploited": (("feed",), v.parse_day_only),
    "scan": (("scanner",), v.parse_scan),
    "change": (("ops",), v.parse_change),
    "freeze": (("team", "ops"), v.parse_freeze),
    "token": (("ops",), v.parse_token),
    "plan": (("ops",), v.parse_plan),
}
# kinds whose request names a deployment / an advisory in its path
DEPLOYMENT_TARGET = ("scan", "change")
ADVISORY_TARGET = ("exploited",)
# kinds whose body names a deployment (unknown, or another team's, is 404)
DEPLOYMENT_IN_BODY = ("freeze",)
