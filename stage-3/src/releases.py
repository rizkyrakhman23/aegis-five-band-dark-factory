"""Per-package release index: which released versions lie outside an advisory's ranges.

A plan has to ask, for thousands of (running version, advisory) pairs, "which newer release
would close this?". Scanning every release for every pair is what made dense fleets slow. Here
each package keeps its sorted releases once, and each advisory gets one bit mask over them
(bit i set = release i lies outside every range of the advisory), built from the range bounds by
bisection on the precomputed comparable version keys. "Newer releases that close the exposure"
is then `mask >> (running index + 1)`, and the oldest of them is its lowest set bit. Yanked
releases are masked out of `closing` (a plan never moves to one). The index is derived data: it
is rebuilt when the package gains a release or one is yanked, and never stored in the journal.
"""
from __future__ import annotations

import bisect


class PackageIndex:
    """The releases of one package, sorted, with lazily built per-advisory masks."""

    __slots__ = ("count", "keys", "texts", "pos", "live", "full", "masks", "closing")

    def __init__(self, releases, yanked=frozenset()):
        self.count = len(releases)
        self.keys = [key for key, _ in releases]
        self.texts = [text for _, text in releases]
        self.pos = {key: index for index, key in enumerate(self.keys)}
        self.full = (1 << self.count) - 1
        self.live = 0                              # bit i set = release i is not yanked
        for index, key in enumerate(self.keys):
            if key not in yanked:
                self.live |= 1 << index
        self.masks: dict = {}
        self.closing: dict = {}

    def outside(self, advisory) -> int:
        """Bit i set when release i lies outside every range of `advisory`."""
        mask = self.masks.get(advisory.advisory_id)
        if mask is None:
            inside = 0
            for introduced, fixed in advisory.parsed:
                low = 0 if introduced is None else bisect.bisect_left(self.keys, introduced)
                high = self.count if fixed is None else bisect.bisect_left(self.keys, fixed)
                if high > low:
                    inside |= ((1 << (high - low)) - 1) << low
            mask = self.masks[advisory.advisory_id] = self.full & ~inside
        return mask

    def closers(self, advisory) -> int:
        """Bit i set when release i is not yanked and lies outside every range of `advisory`."""
        mask = self.closing.get(advisory.advisory_id)
        if mask is None:
            mask = self.closing[advisory.advisory_id] = self.outside(advisory) & self.live
        return mask


def package_index(state, pk: tuple) -> PackageIndex:
    """The (cached) index of package `pk`; releases only grow and a yank drops the index, so a
    changed count is the only other staleness."""
    releases = state.releases.get(pk, ())
    index = state.indexes.get(pk)
    if index is None or index.count != len(releases):
        index = state.indexes[pk] = PackageIndex(releases, state.yanked.get(pk, ()))
    return index
