"""Entry point: `python main.py` serves on `$PORT` (default 8080)."""
import gc
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.api import Api  # noqa: E402  pylint: disable=wrong-import-position
from src.engine import Engine  # noqa: E402  pylint: disable=wrong-import-position
from src.server import make_server  # noqa: E402  pylint: disable=wrong-import-position
from src.storage import Journal, journal_path  # noqa: E402  pylint: disable=wrong-import-position


def main() -> None:
    """Open the journal, rebuild the state from it, then accept requests."""
    engine = Engine(Journal(journal_path()))
    # The state is a large, long-lived, mostly acyclic heap: keep the collector's full sweeps
    # (tens of ms on a big fleet) out of request latency.
    gc.collect()
    gc.freeze()
    # No full sweep, ever: a sweep of this heap stalls a request for hundreds of ms, and what
    # the service allocates per request is freed by reference counting.
    gc.set_threshold(50_000, 100, 1_000_000)
    server = make_server(Api(engine), int(os.environ.get("PORT", "8080")))
    server.serve_forever()


if __name__ == "__main__":
    main()
