from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dsr.stores import ReadyTask, ready_tasks, still_ready


def task(tid, state="ready", ready_at=1000, pr=None):
    t = {"id": tid, "state": state, "ready_at": ready_at}
    if pr is not None:
        t["pr"] = pr
    return t


def pr(n=12, repo="shaiu/ausie"):
    return {"number": n, "repo": repo, "url": "https://x/y", "head_sha": "abc"}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)

    def write(self, name, tasks):
        (self.dir / (name + ".json")).write_text(json.dumps({"tasks": tasks}))

    def test_ready_tasks_messy(self):
        (self.dir / "broken.json").write_text('{"tasks": [{"id": 1, "sta')
        self.write("nonum", [task(1, pr={"repo": "x/y"})])
        self.write("s1", [task(7, ready_at=5, pr=pr())])
        self.write("s2", [task(8, ready_at=9, pr=pr())])
        got = ready_tasks(self.dir)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0], ReadyTask("s2", "8", "shaiu/ausie", 12, 9))

    def test_real_shape_int_ids_ms_timestamps_and_empty_pr_list(self):
        self.write("s", [
            task(1, pr=[], ready_at=1796165063552),          # pr is an empty list
            task(2, pr=None),                                  # no pr key
            task(3, pr=pr(5), ready_at=1796165063552),
            task(4, state="done", pr=pr(6)),
        ])
        got = ready_tasks(self.dir)
        self.assertEqual([(t.task_id, t.pr, t.ready_at) for t in got],
                         [("3", 5, 1796165063552)])

    def test_bad_types_skipped(self):
        self.write("s", [
            task(1, pr={"number": True, "repo": "a/b"}),
            task(2, pr={"number": "12", "repo": "a/b"}),
            task(3, pr={"number": 12, "repo": 5}),
            task(4, pr={"number": 12, "repo": ""}),
            task(5, pr=pr(), ready_at="1000"),
            task(6, pr=pr(), ready_at=1.5),
            task(7, pr=pr(), ready_at=True),
            {"state": "ready", "pr": pr(), "ready_at": 1},          # no id
            "not a dict",
        ])
        self.assertEqual(ready_tasks(self.dir), [])

    def test_wrong_top_level_shapes_skipped(self):
        (self.dir / "a.json").write_text("[1,2]")
        (self.dir / "b.json").write_text('{"tasks": "nope"}')
        (self.dir / "c.json").write_text("")
        self.write("ok", [task(1, pr=pr())])
        self.assertEqual([t.store for t in ready_tasks(self.dir)], ["ok"])

    def test_missing_dir_is_empty(self):
        self.assertEqual(ready_tasks(self.dir / "nope"), [])

    def test_still_ready(self):
        self.write("s", [task(7, ready_at=5, pr=pr())])
        t = ready_tasks(self.dir)[0]
        self.assertTrue(still_ready(self.dir, t))
        self.write("s", [task(7, ready_at=6, pr=pr())])
        self.assertFalse(still_ready(self.dir, t))
        self.write("s", [task(7, state="working", ready_at=5, pr=pr())])
        self.assertFalse(still_ready(self.dir, t))

    def test_still_ready_gone_or_unreadable_or_pr_changed(self):
        self.write("s", [task(7, ready_at=5, pr=pr())])
        t = ready_tasks(self.dir)[0]
        self.write("s", [task(8, ready_at=5, pr=pr())])
        self.assertFalse(still_ready(self.dir, t))
        (self.dir / "s.json").write_text('{"tasks": [')
        self.assertFalse(still_ready(self.dir, t))
        (self.dir / "s.json").unlink()
        self.assertFalse(still_ready(self.dir, t))
        self.write("s", [task(7, ready_at=5, pr=pr(13))])
        self.assertFalse(still_ready(self.dir, t))

    def test_still_ready_store_name_cannot_escape(self):
        self.write("s", [task(7, ready_at=5, pr=pr())])
        evil = ReadyTask("../s", "7", "shaiu/ausie", 12, 5)
        self.assertFalse(still_ready(self.dir, evil))


if __name__ == "__main__":
    unittest.main()
