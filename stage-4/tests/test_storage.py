"""The journal: round trip, torn tail, replacement, strict mode."""
import os
import shutil
import tempfile
import unittest

from src.storage import Journal, encode


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "j.log")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def row(self, n):
        return {"seq": n, "caller": "feed", "key": f"k{n}", "kind": "release", "target": None,
                "request": {"day": n}, "status": 201, "response": {"n": n}}

    def test_round_trip_and_replace(self):
        journal = Journal(self.path)
        journal.replace({"r": 1}, [])
        for n in (1, 2, 3):
            journal.append(self.row(n))
        journal.wait(journal.issued)               # what a response does before it is sent
        again = Journal(self.path)
        self.assertEqual(again.load(), ({"r": 1}, [self.row(1), self.row(2), self.row(3)], 0, 0))
        if os.name != "nt":      # Windows cannot replace a file another handle still holds
            again.replace({"r": 2}, [self.row(9)])
            self.assertEqual(Journal(self.path).load(), ({"r": 2}, [self.row(9)], 0, 0))

    def test_the_syncer_keeps_flushed_space_ahead_of_the_log(self):
        import time
        from src import storage
        journal = Journal(self.path)
        big = dict(self.row(0), response={"pad": "x" * 200_000})
        rows = []
        for n in range(1, 41):                     # ~8 MB: more than the first allocation
            row = dict(big, seq=n)
            rows.append(row)
            journal.append(row)
            journal.wait(journal.issued)
            time.sleep(0.03)                      # the syncer looks every SYNC_INTERVAL
        if not hasattr(os, "pwrite"):
            self.skipTest("the log grows only inline where there is no pwrite")
        deadline = time.monotonic() + 5
        while journal._allocated - journal._end < storage.CHUNK and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(journal._allocated - journal._end, storage.CHUNK)
        self.assertEqual(os.path.getsize(self.path), journal._allocated)
        self.assertEqual(Journal(self.path).load()[1], rows)       # nothing lost or overwritten

    def test_flush_pages_leaves_the_page_being_appended_to(self):
        from src import storage
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            os.write(fd, b"x" * 10000)
            self.assertEqual(storage._flush_pages(fd, 0, 10000), 8192)      # whole pages only
            self.assertEqual(storage._flush_pages(fd, 8192, 10000), 8192)   # nothing new: no-op
            self.assertEqual(storage._flush_pages(fd, 8192, 12288), 12288)
        finally:
            os.close(fd)

    def test_torn_tail_is_dropped_and_not_resurrected(self):
        journal = Journal(self.path)
        journal.replace({"r": 1}, [])
        journal.wait(journal.append(self.row(1)))
        end = journal._end                               # pylint: disable=protected-access
        torn = encode({"t": "row", "row": self.row(2)})
        with open(self.path, "r+b") as handle:           # half a record, then a whole one
            handle.seek(end)
            handle.write(torn[:-5])
            handle.seek(end + len(torn))
            handle.write(encode({"t": "row", "row": self.row(3)}))
        again = Journal(self.path)
        self.assertEqual(again.load()[1], [self.row(1)])
        again.wait(again.append(self.row(4)))
        self.assertEqual([r["seq"] for r in Journal(self.path).load()[1]], [1, 4])

    def test_strict_mode_waits_for_the_flush(self):
        journal = Journal(self.path, strict=True)
        ticket = journal.append(self.row(1))
        journal.wait(ticket)
        self.assertGreaterEqual(journal._synced, ticket)  # pylint: disable=protected-access


if __name__ == "__main__":
    unittest.main()
