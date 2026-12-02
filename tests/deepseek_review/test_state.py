from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from dsr.state import State, log_event, tick_lock


class StateTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name) / "state"
        self.path = self.dir / "state.json"

    def test_rounds_counts_review_records_of_that_pr(self):
        s = State(self.path)
        s.record("a/b", 1, "s1", kind="review")
        s.record("a/b", 1, "s2", kind="review")
        s.record("a/b", 1, "s3", kind="round_cap")
        s.record("a/b", 1, "s4", attempts=1)
        s.record("a/b", 2, "s5", kind="review")
        self.assertEqual(s.rounds("a/b", 1), 2)
        self.assertEqual(s.rounds("a/b", 2), 1)
        self.assertEqual(s.rounds("a/b", 3), 0)

    def test_state_roundtrip_and_corrupt(self):
        s = State(self.path)
        self.assertFalse(s.seen("a/b", 1, "sha1"))
        s.record("a/b", 1, "sha1", review_id=5, cost=0.5)
        self.assertTrue(s.seen("a/b", 1, "sha1"))
        self.assertFalse(s.seen("a/b", 1, "sha2"))
        self.assertFalse(s.seen("a/b", 2, "sha1"))
        s2 = State(self.path)                     # reload from disk
        self.assertTrue(s2.seen("a/b", 1, "sha1"))
        self.assertEqual(s2.get("a/b", 1, "sha1")["review_id"], 5)
        # corrupt file: loads empty, is moved aside, is logged
        self.path.write_text("{not json")
        s3 = State(self.path)
        self.assertFalse(s3.seen("a/b", 1, "sha1"))
        self.assertFalse(self.path.exists())
        aside = list(self.dir.glob("state.json.corrupt-*"))
        self.assertEqual(len(aside), 1)
        self.assertEqual(aside[0].read_text(), "{not json")
        lines = [json.loads(l) for l in (self.dir / "log.jsonl").read_text().splitlines()]
        self.assertTrue(any(l.get("event") == "state_corrupt" for l in lines))
        s3.record("a/b", 1, "sha9", x=1)          # still usable afterwards
        self.assertTrue(State(self.path).seen("a/b", 1, "sha9"))

    def test_wrong_shape_is_corrupt(self):
        self.dir.mkdir(parents=True)
        self.path.write_text('{"prs": []}')
        State(self.path)
        self.assertEqual(len(list(self.dir.glob("state.json.corrupt-*"))), 1)

    def test_file_mode_0600_and_atomic_no_leftovers(self):
        s = State(self.path)
        s.record("a/b", 1, "s", x=1)
        s.bump_attempt("a/b", 1, "s")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["state.json"])

    def test_record_merges_and_ts_set_once(self):
        s = State(self.path)
        s.record("a/b", 1, "s", review_id=5)
        ts = s.get("a/b", 1, "s")["ts"]
        self.assertIsInstance(ts, int)
        s.record("a/b", 1, "s", check_run_id=9)
        rec = s.get("a/b", 1, "s")
        self.assertEqual((rec["review_id"], rec["check_run_id"], rec["ts"]), (5, 9, ts))
        self.assertIsNone(s.get("a/b", 1, "nope"))

    def test_get_returns_copy(self):
        s = State(self.path)
        s.record("a/b", 1, "s", review_id=5)
        s.get("a/b", 1, "s")["review_id"] = 99
        self.assertEqual(s.get("a/b", 1, "s")["review_id"], 5)

    def test_attempts_do_not_count_as_seen(self):
        s = State(self.path)
        self.assertEqual(s.attempts("a/b", 1, "s"), 0)
        self.assertEqual(s.bump_attempt("a/b", 1, "s"), 1)
        self.assertEqual(s.bump_attempt("a/b", 1, "s"), 2)
        self.assertEqual(s.attempts("a/b", 1, "s"), 2)
        self.assertFalse(s.seen("a/b", 1, "s"))
        self.assertEqual(State(self.path).attempts("a/b", 1, "s"), 2)
        s.record("a/b", 1, "s", review_id=1)
        self.assertTrue(s.seen("a/b", 1, "s"))
        self.assertEqual(s.attempts("a/b", 1, "s"), 2)   # merge keeps attempts

    def test_add_cost_sums_per_sha_and_is_bookkeeping(self):
        s = State(self.path)
        self.assertEqual(s.add_cost("a/b", 1, "s", 0.25), 0.25)
        self.assertEqual(s.add_cost("a/b", 1, "s", 0.5), 0.75)
        self.assertEqual(s.add_cost("a/b", 1, "s", None), 0.75)  # unknown cost adds nothing
        self.assertIsNone(s.add_cost("a/b", 2, "t", None))  # and creates no record
        self.assertIsNone(s.get("a/b", 2, "t"))
        self.assertEqual(State(self.path).get("a/b", 1, "s")["cost"], 0.75)
        self.assertFalse(s.seen("a/b", 1, "s"))  # a paid discard is not a verdict
        s.record("a/b", 1, "s", next_try_at=5)
        self.assertFalse(s.seen("a/b", 1, "s"))  # nor is a retry time
        self.assertAlmostEqual(s.month_cost(datetime.now()), 0.75)

    def test_month_cost_only_current_month(self):
        s = State(self.path)
        now = datetime(2026, 12, 15, 12, 0, 0)
        s.record("a/b", 1, "s1", cost=0.25, ts=int(datetime(2026, 12, 1, 0, 0, 1).timestamp()))
        s.record("a/b", 2, "s2", cost=0.5, ts=int(datetime(2026, 12, 14, 9).timestamp()))
        s.record("a/b", 3, "s3", cost=10.0, ts=int(datetime(2026, 11, 30, 23, 59).timestamp()))
        s.record("a/b", 4, "s4", cost=10.0, ts=int(datetime(2025, 12, 5).timestamp()))
        s.record("a/b", 5, "s5", cost=None)
        s.record("a/b", 6, "s6", review_id=1)
        self.assertAlmostEqual(s.month_cost(now), 0.75)

    def test_recent_newest_first(self):
        s = State(self.path)
        s.record("a/b", 1, "s1", ts=100)
        s.record("c/d", 2, "s2", ts=300)
        s.record("a/b", 1, "s3", ts=200)
        r = s.recent(2)
        self.assertEqual([(x["repo"], x["pr"], x["sha"]) for x in r],
                         [("c/d", 2, "s2"), ("a/b", 1, "s3")])
        self.assertEqual(len(s.recent(10)), 3)

    def test_log_event_appends_with_ts_and_never_raises(self):
        log_event(self.dir, {"event": "one", "n": 1})
        log_event(self.dir, {"event": "two"})
        lines = [json.loads(l) for l in (self.dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual([l["event"] for l in lines], ["one", "two"])
        self.assertTrue(all("ts" in l for l in lines))
        # state_dir is a regular file: mkdir/open fails, no exception
        bad = Path(self._td.name) / "afile"
        bad.write_text("x")
        log_event(bad, {"event": "x"})
        log_event(bad / "sub", {"event": "x"})
        # unserialisable value does not raise either
        log_event(self.dir, {"event": "weird", "v": object()})

    def test_tick_lock_exclusive(self):
        with tick_lock(self.dir) as a:
            self.assertTrue(a)
            with tick_lock(self.dir) as b:
                self.assertFalse(b)
        with tick_lock(self.dir) as c:
            self.assertTrue(c)


if __name__ == "__main__":
    unittest.main()
