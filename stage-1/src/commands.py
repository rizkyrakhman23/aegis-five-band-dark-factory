"""The mutating commands: which caller may issue each, how its body is validated."""
from __future__ import annotations

from . import validation as v

# kind -> (caller allowed, body parser)
COMMANDS = {
    "release": ("feed", v.parse_release),
    "advisory": ("feed", v.parse_advisory),
    "exploited": ("feed", v.parse_day_only),
    "scan": ("scanner", v.parse_scan),
    "change": ("ops", v.parse_change),
    "token": ("ops", v.parse_token),
    "plan": ("ops", v.parse_plan),
}
# kinds whose request names a deployment / an advisory in its path
DEPLOYMENT_TARGET = ("scan", "change")
ADVISORY_TARGET = ("exploited",)
