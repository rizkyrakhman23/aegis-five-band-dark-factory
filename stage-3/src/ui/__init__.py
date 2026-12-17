"""The operations dashboard: one self-contained HTML document (CSS and JS inlined, no other
host, no extra request) assembled once from the three source files next to this module."""
from __future__ import annotations

import functools
import os

_HERE = os.path.dirname(os.path.abspath(__file__))


def _read(name: str) -> str:
    with open(os.path.join(_HERE, name), encoding="utf-8") as handle:
        return handle.read()


@functools.lru_cache(maxsize=1)
def page() -> bytes:
    """The `GET /dashboard` document."""
    html = _read("dashboard.html")
    return (html.replace("/*{{css}}*/", _read("dashboard.css"))
            .replace("/*{{js}}*/", _read("dashboard.js"))).encode("utf-8")
