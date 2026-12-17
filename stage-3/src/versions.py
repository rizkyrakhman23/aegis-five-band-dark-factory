"""Ecosystems, versions, ranges, names and ids (stage-1 section 3, stage-2 "Versions").

A package is `(ecosystem, name)`. Each ecosystem writes versions its own way, and every
version parses to a *comparable key*: a tuple that sorts exactly as the ecosystem orders its
versions and that is equal for two spellings of the same version. Everything downstream
(releases, ranges, yanks, slots, plans) compares keys, never text.

Pure functions, no state. Keys of different ecosystems are never compared with each other.
"""
from __future__ import annotations

import functools
import re
from typing import Optional

ECOSYSTEMS = ("plain", "wren", "heron", "crane")
DEFAULT_ECOSYSTEM = "plain"
MAX_VERSION_CHARS = 64

_N = r"(?:0|[1-9][0-9]{0,8})"                  # a number: at most 9 digits, no leading zero
_PLAIN = re.compile(rf"({_N})\.({_N})\.({_N})")
_WREN = re.compile(rf"({_N})\.({_N})\.({_N})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
                   r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
_HERON = re.compile(rf"(?:({_N})!)?({_N}(?:\.{_N}){{0,4}})(?:(a|b|rc)({_N})|\.(post|dev)({_N}))?")
_CRANE = re.compile(rf"(?:({_N}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?")
_NUMERIC = re.compile(r"[0-9]+")
_CRANE_RUNS = re.compile(r"([^0-9]*)([0-9]*)")
_LONG_DIGITS = re.compile(r"[0-9]{10}")
_SUFFIX_RANK = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}
_CRANE_WEIGHT = {"~": -1, ".": 300, "+": 301}
_CRANE_END = ((0,), 0)                          # what an exhausted part compares as

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")

Package = tuple     # (ecosystem, name)

# severity floor -> days to fix (stage-1 section 9)
FIX_BANDS = ((90, 7), (70, 30), (40, 90), (0, 180))


def _plain(text: str):
    found = _PLAIN.fullmatch(text)
    return None if found is None else tuple(int(n) for n in found.groups())


def _wren(text: str):
    found = _WREN.fullmatch(text)
    if found is None:
        return None
    core = tuple(int(n) for n in found.groups()[:3])
    if found[4] is None:
        return core, 1, ()
    identifiers = []
    for identifier in found[4].split("."):
        if _NUMERIC.fullmatch(identifier):
            if not re.fullmatch(_N, identifier):
                return None                      # a numeric identifier must be a number
            identifiers.append((1, int(identifier)))     # numeric is newer than alphanumeric
        else:
            identifiers.append((0, identifier))
    return core, 0, tuple(identifiers)


def _heron(text: str):
    found = _HERON.fullmatch(text)
    if found is None:
        return None
    epoch, release, pre, pre_n, other, other_n = found.groups()
    numbers = [int(n) for n in release.split(".")]
    while numbers and numbers[-1] == 0:          # the shorter release is followed by zeros
        numbers.pop()
    kind, n = (pre, pre_n) if pre else (other, other_n)
    return int(epoch or 0), tuple(numbers), _SUFFIX_RANK[kind], int(n or 0)


def _crane_part(text: str) -> tuple:
    runs = []
    for letters, digits in _CRANE_RUNS.findall(text):
        if letters or digits:
            runs.append((tuple(_CRANE_WEIGHT.get(c, ord(c)) for c in letters) + (0,),
                         int(digits or 0)))
    runs.append(_CRANE_END)
    return tuple(runs)


def _crane(text: str):
    found = _CRANE.fullmatch(text)
    if found is None or _LONG_DIGITS.search(text):
        return None
    epoch, upstream, revision = found.groups()
    return int(epoch or 0), _crane_part(upstream), _crane_part(revision or "0")


_PARSERS = {"plain": _plain, "wren": _wren, "heron": _heron, "crane": _crane}


@functools.lru_cache(maxsize=1 << 17)
def _key(ecosystem: str, text: str):
    return _PARSERS[ecosystem](text)


def parse_version(ecosystem: str, text) -> Optional[tuple]:
    """The comparable key of `text` as a version of `ecosystem`, or None when it is not one."""
    if ecosystem not in _PARSERS or not isinstance(text, str) or len(text) > MAX_VERSION_CHARS \
            or not text.isascii():
        return None
    return _key(ecosystem, text)


def vkey(ecosystem: str, text: str) -> tuple:
    """The key of a version text already known to be valid (memoised)."""
    return _key(ecosystem, text)


def valid_name(text) -> bool:
    """A package name (`^[a-z0-9][a-z0-9-]{0,63}$`)."""
    return isinstance(text, str) and NAME_RE.fullmatch(text) is not None


def valid_id(text) -> bool:
    """A team, deployment or advisory id."""
    return isinstance(text, str) and ID_RE.fullmatch(text) is not None


def inside(key: tuple, ranges) -> bool:
    """Whether the version `key` lies inside any of the parsed `ranges`."""
    for introduced, fixed in ranges:
        if (introduced is None or key >= introduced) and (fixed is None or key < fixed):
            return True
    return False


def fix_days(severity: int) -> int:
    """Days from opening to the fix-by day for an advisory of `severity`."""
    for floor, days in FIX_BANDS:
        if severity >= floor:
            return days
    return FIX_BANDS[-1][1]
