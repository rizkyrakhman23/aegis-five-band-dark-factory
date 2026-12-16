"""Per-package release index: which released versions lie outside an advisory's ranges.

A plan has to ask, for thousands of (running version, advisory) pairs, "which newer release
would close this?". Scanning every release for every pair is what made dense fleets slow. Here
each package keeps its sorted releases once, and each advisory gets one bit mask over them
(bit i set = release i lies outside every range of the advisory), built from the range bounds by
bisection. "Newer releases that close the exposure" is then `mask >> (running index + 1)`, and
the oldest of them is its lowest set bit. The index is derived data: it is rebuilt when the
package gains a release and never stored in the journal.
"""
from __future__ import annotations

import bisect


class PackageIndex:
    """The releases of one package, sorted, with a lazily built outside-mask per advisory."""

    __slots__ = ("count", "keys", "texts", "pos", "masks")

    def __init__(self, releases):
        self.count = len(releases)
        self.keys = [key for key, _ in releases]
        self.texts = [text for _, text in releases]
        self.pos = {text: index for index, text in enumerate(self.texts)}
        self.masks: dict = {}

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
            mask = ((1 << self.count) - 1) & ~inside
            self.masks[advisory.advisory_id] = mask
        return mask


def package_index(state, package: str) -> PackageIndex:
    """The (cached) index of `package`; releases only ever grow, so a changed count is stale."""
    releases = state.releases.get(package, ())
    index = state.indexes.get(package)
    if index is None or index.count != len(releases):
        index = state.indexes[package] = PackageIndex(releases)
    return index
