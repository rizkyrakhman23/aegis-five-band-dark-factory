"""Versions, ranges, names and ids (spec section 3): pure functions, no state."""
from __future__ import annotations

import functools
import re
from typing import Optional

VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")

Version = tuple  # (major, minor, patch)
# a range is (introduced or None, fixed or None) of parsed versions
Range = tuple

# severity floor -> days to fix (spec section 9)
FIX_BANDS = ((90, 7), (70, 30), (40, 90), (0, 180))


def parse_version(text) -> Optional[Version]:
    """The comparable form of a version string, or None when it is not a version."""
    if not isinstance(text, str):
        return None
    found = VERSION_RE.fullmatch(text)
    if not found:
        return None
    return (int(found.group(1)), int(found.group(2)), int(found.group(3)))


def valid_name(text) -> bool:
    """A package name (`^[a-z0-9][a-z0-9-]{0,63}$`)."""
    return isinstance(text, str) and NAME_RE.fullmatch(text) is not None


def valid_id(text) -> bool:
    """A team, deployment or advisory id."""
    return isinstance(text, str) and ID_RE.fullmatch(text) is not None


def inside(version: Version, ranges) -> bool:
    """Whether `version` lies inside any of the parsed `ranges`."""
    for introduced, fixed in ranges:
        if (introduced is None or version >= introduced) and (fixed is None or version < fixed):
            return True
    return False


def fix_days(severity: int) -> int:
    """Days from opening to the fix-by day for an advisory of `severity`."""
    for floor, days in FIX_BANDS:
        if severity >= floor:
            return days
    return FIX_BANDS[-1][1]


@functools.lru_cache(maxsize=65536)
def vkey(text: str) -> Version:
    """Parsed form of a version string already known to be valid (memoised)."""
    return parse_version(text)
