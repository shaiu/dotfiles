from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from dsr.cli import main
from dsr.diff import parse_diff
from dsr.state import State, tick_lock
from dsr.tick import ensure_secrets, make_ctx, run_tick
from fakes import FakeGitHub, FakeOpenRouter, completion

KEY = "sk-or-TESTKEY-9f3a7c"
SHA = "a1" * 20
OTHER = "b2" * 20
REPO = "shaiu/eazy-moments"
USAGE = {"cost": 0.0012, "prompt_tokens": 100, "completion_tokens": 20}


def ts_diff(path, added=("const b = 2;", "const c = 3;")):
    body = "".join("+%s\n" % a for a in added)
    return (
        "diff --git a/%s b/%s\nindex 1111111..2222222 100644\n--- a/%s\n+++ b/%s\n"
        "@@ -1,2 +1,%d @@\n const a = 1;\n%s const d = 4;\n"
    ) % (path, path, path, path, 2 + len(added), body)


DIFF_A = ts_diff("src/a.ts")


def model_doc(findings=None):
    if findings is None:
        findings = [
            {"file": "src/a.ts", "line": 2, "severity": "major", "title": "Bad thing", "body": "Fix it."},
            {"file": "src/a.ts", "line": 3, "severity": "minor", "title": "Nit", "body": "meh"},
        ]
    return {"findings": findings, "summary": "s"}


_PEM = []


def make_pem():
    if not _PEM:
        d = tempfile.mkdtemp()
        subprocess.run(["/usr/bin/openssl", "genrsa", "-out", d + "/k.pem", "2048"], check=True, capture_output=True)
        _PEM.append(Path(d + "/k.pem").read_bytes())
    return _PEM[0]


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.cfgdir, self.statedir = root / "cfg", root / "state"
        self.tasks, self.settings = root / "tasks", root / "settings.json"
        for d in (self.cfgdir, self.tasks):
            d.mkdir()
        self.config = {
            "model": "deepseek/test", "max_rounds": 2, "neighbors": 0, "budget_tokens": 120000,
            "enabled": True, "deny": {"shaiu/ausie": ["agent/template/**"]},
        }
        self.write_config()
        (self.cfgdir / "config.local").write_text(json.dumps({"app_id": 7}))
        (self.cfgdir / "allowed-repos").write_text("shaiu/eazy-moments\nshaiu/ausie\nshaiu/nanoclaw\n")
        self.set_task_state("ready")
        # fake GitHub state
        self.checks, self.review_posts, self.check_posts = [], [], 0
        self.fail_checks, self.review_statuses = 0, []
        self.diff_text, self.diff_status = DIFF_A, 200
        self.head_shas, self.pr_state, self.pull_calls = [SHA], "open", 0
        self.commits = [SHA]
        self.reviews, self.review_store_on_error = [], False
        self.tree_modes, self.tree_truncated, self.tree_calls = {}, False, 0
        self.files = {"src/a.ts": b"const a = 1;\nconst d = 4;\n"}
        self.gh = FakeGitHub()
        self.gh.__enter__()
        self.addCleanup(self.gh.__exit__, None, None, None)
        self.orr = FakeOpenRouter()
        self.orr.__enter__()
        self.addCleanup(self.orr.__exit__, None, None, None)
        self.routes()
        self.write_security()
        env = {
            "DSR_CONFIG_DIR": str(self.cfgdir), "DSR_STATE_DIR": str(self.statedir),
            "DSR_SHEPHERDR_TASKS": str(self.tasks), "DSR_SHEPHERDR_SETTINGS": str(self.settings),
            "DSR_GITHUB_API": self.gh.url, "DSR_OPENROUTER_API": self.orr.url,
            "DSR_SECURITY": str(root / "security"),
        }
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.root = root
        self.clock = 1_700_000_000  # the tick's notion of "now" (Ctx.now), moved by tests

    # --- fixtures ------------------------------------------------------------

    def write_config(self):
        (self.cfgdir / "config.json").write_text(json.dumps(self.config))

    def set_task_state(self, state, repo=REPO, number=5, ready_at=1000):
        (self.tasks / "s1.json").write_text(json.dumps({"tasks": [
            {"id": 1, "state": state, "ready_at": ready_at, "pr": {"number": number, "repo": repo}}]}))

    def write_security(self, locked=False, app_b64=None):
        root = Path(self.tasks).parent
        (root / "key.txt").write_text(KEY + "\n")
        (root / "app.txt").write_text((app_b64 or base64.b64encode(make_pem()).decode()) + "\n")
        script = "#!/bin/sh\nexit 44\n" if locked else (
            '#!/bin/sh\ncase "$3" in\n openrouter-claude-oss) cat %s/key.txt;;\n'
            ' deepseek-review-app) cat %s/app.txt;;\n *) exit 44;;\nesac\n' % (root, root))
        (root / "security").write_text(script)
        os.chmod(str(root / "security"), 0o755)

    def routes(self):
        R = r"/repos/[^/]+/[^/]+"

        def get_pull(req):
            if "diff" in req["headers"].get("accept", ""):
                if self.diff_status != 200:
                    return self.diff_status, {"message": "x"}
                return 200, self.diff_text.encode(), {"Content-Type": "text/plain"}
            self.pull_calls += 1
            sha = self.head_shas[min(self.pull_calls - 1, len(self.head_shas) - 1)]
            return 200, {"state": self.pr_state, "head": {"sha": sha}}

        def get_checks(req):
            sha = req["path"].split("/")[5]
            return 200, {"check_runs": [c for c in self.checks if c["head_sha"] == sha]}

        def post_check(req):
            self.check_posts += 1
            if self.check_posts <= self.fail_checks:
                return 500, {"message": "boom"}
            b = req["body"]
            cid = 1000 + len(self.checks)
            self.checks.append({"id": cid, "head_sha": b["head_sha"], "external_id": b["external_id"],
                                "app": {"id": 7}, "output": b["output"], "name": b["name"]})
            return 201, {"id": cid}

        def post_review(req):
            self.review_posts.append(req["body"])
            status = self.review_statuses.pop(0) if self.review_statuses else 200
            if status < 300 or self.review_store_on_error:  # GitHub may keep a review it answered 5xx to
                self.reviews.append({"id": 900, "commit_id": req["body"]["commit_id"],
                                     "user": {"login": "dsr-test[bot]", "type": "Bot"}})
            return status, {"id": 900} if status < 300 else {"message": "bad"}

        def get_content(req):
            path = unquote(req["path"].split("/contents/", 1)[1])
            if path in self.files:
                return 200, self.files[path], {"Content-Type": "text/plain"}
            return 404, {"message": "nf"}

        def get_tree(req):
            # Every file a test serves or touches in its diff is a regular file, unless tree_modes says otherwise.
            self.tree_calls += 1
            paths = set(self.files) | {fd.path for fd in parse_diff(self.diff_text) if fd.status != "deleted"}
            modes = {p: "100644" for p in paths}
            modes.update(self.tree_modes)
            return 200, {"truncated": self.tree_truncated,
                         "tree": [{"path": p, "mode": m, "type": "commit" if m == "160000" else "blob"}
                                  for p, m in sorted(modes.items())]}

        self.gh.on("GET", r"/app", (200, {"slug": "dsr-test"}))
        self.gh.on("GET", R + r"/git/trees/[0-9a-f]+", get_tree)
        self.gh.on("GET", R + r"/pulls/\d+", get_pull)
        self.gh.on("GET", R + r"/pulls/\d+/reviews", lambda req: (200, list(self.reviews)))
        self.gh.on("GET", R + r"/pulls/\d+/commits", lambda req: (200, [{"sha": s} for s in self.commits]))
        self.gh.on("GET", R + r"/commits/[0-9a-f]+/check-runs", get_checks)
        self.gh.on("GET", R + r"/contents/.+", get_content)
        self.gh.on("POST", R + r"/check-runs", post_check)
        self.gh.on("POST", R + r"/pulls/\d+/reviews", post_review)

    def model(self, doc=None, n=1):
        for _ in range(n):
            self.orr.responses.append((200, completion(model_doc() if doc is None else doc, usage=USAGE)))

    # --- helpers ---------------------------------------------------------------

    def tick(self, limit=3):
        ctx = make_ctx()
        self.assertIsNotNone(ctx)
        ctx.now = lambda: self.clock
        return run_tick(ctx, limit)

    def posts(self):
        return [r["path"].rsplit("/", 1)[1] for r in self.gh.requests
                if r["method"] == "POST" and not r["path"].startswith("/app/")]

    def post_bodies(self, name):
        return [r["body"] for r in self.gh.requests
                if r["method"] == "POST" and r["path"].endswith("/" + name)]

    def state(self):
        return State(self.statedir / "state.json")

    def log_text(self):
        p = self.statedir / "log.jsonl"
        return p.read_text() if p.exists() else ""

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()


class ReviewFlow(Base):
    def test_reviewed_with_must_fix(self):
        self.model()
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["reviewed"])
        self.assertEqual((outs[0].must_fix, outs[0].minor), (1, 1))
        self.assertEqual(self.posts(), ["reviews", "check-runs"])
        review = self.post_bodies("reviews")[0]
        self.assertEqual(len(review["comments"]), 1)
        self.assertEqual(review["comments"][0]["line"], 2)
        self.assertEqual(review["event"], "COMMENT")
        self.assertEqual(review["commit_id"], SHA)
        check = self.post_bodies("check-runs")[0]
        self.assertEqual(check["external_id"], "review")
        self.assertEqual(check["conclusion"], "neutral")
        rec = self.state().get(REPO, 5, SHA)
        self.assertEqual(rec["review_id"], 900)
        self.assertEqual(rec["check_run_id"], 1000)
        self.assertEqual(rec["cost"], 0.0012)
        # secrets never reach the log
        log = self.log_text()
        self.assertIn('"reviewed"', log)
        self.assertNotIn(KEY, log)
        self.assertNotIn("PRIVATE KEY", log)
        self.assertNotIn("Fix it.", log)

    def test_key_sent_as_bearer_to_model_only(self):
        self.model()
        self.tick()
        self.assertEqual(self.orr.requests[0]["headers"]["authorization"], "Bearer " + KEY)
        for r in self.gh.requests:
            self.assertNotIn(KEY, json.dumps(r))

    def test_no_must_fix_no_review(self):
        self.model(model_doc([{"file": "src/a.ts", "line": 3, "severity": "minor", "title": "Nit", "body": "x"}]))
        outs = self.tick()
        self.assertEqual(outs[0].kind, "reviewed")
        self.assertEqual(self.posts(), ["check-runs"])
        self.assertNotIn("review_id", self.state().get(REPO, 5, SHA))

    def test_second_tick_same_sha_posts_nothing(self):
        self.model()
        self.tick()
        n_posts, n_model = len(self.posts()), len(self.orr.requests)
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["skipped_seen"])
        self.assertEqual((len(self.posts()), len(self.orr.requests)), (n_posts, n_model))

    def test_lost_state_still_skips_via_github_check(self):
        self.model()
        self.tick()
        (self.statedir / "state.json").unlink()
        n_posts, n_model = len(self.posts()), len(self.orr.requests)
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual((len(self.posts()), len(self.orr.requests)), (n_posts, n_model))

    def test_review_posted_check_failed_no_duplicate(self):
        self.fail_checks = 1
        self.model()
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["retry_later"])
        self.assertEqual(self.posts(), ["reviews", "check-runs"])
        rec = self.state().get(REPO, 5, SHA)
        self.assertEqual(rec["review_id"], 900)
        self.assertNotIn("check_run_id", rec)
        self.assertTrue(rec["check_title"])
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["skipped_seen"])
        self.assertEqual(len(self.orr.requests), 1)
        self.assertEqual(len(self.review_posts), 1)
        self.assertEqual(self.posts(), ["reviews", "check-runs", "check-runs"])
        self.assertEqual(len(self.checks), 1)
        self.assertEqual(self.checks[0]["external_id"], "review")
        self.assertEqual(self.checks[0]["output"]["title"], rec["check_title"])
        self.assertEqual(self.state().get(REPO, 5, SHA)["check_run_id"], 1000)
        # and a third tick does nothing more
        self.tick()
        self.assertEqual(len(self.posts()), 3)

    def test_ambiguous_review_post_does_not_repeat_the_review(self):
        self.review_statuses = [502]
        self.review_store_on_error = True
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["retry_later"])
        self.assertEqual(len(self.reviews), 1)
        self.assertNotIn("review_id", self.state().get(REPO, 5, SHA))
        self.clock += 601  # past the backoff of the failed attempt
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(len(self.orr.requests), 1)
        self.assertEqual(len(self.review_posts), 1)
        self.assertEqual(len(self.reviews), 1)
        self.assertEqual([c["external_id"] for c in self.checks], ["review"])
        rec = self.state().get(REPO, 5, SHA)
        self.assertEqual((rec["kind"], rec["review_id"], rec["check_run_id"]), ("review", 900, 1000))
        self.assertIn("summary was not recorded locally", self.checks[0]["output"]["summary"])
        self.assertIn("deepseek-review:kind=review", self.checks[0]["output"]["summary"])
        self.assertIn("review recovered", self.log_text())
        self.tick()  # and nothing more after that
        self.assertEqual((len(self.orr.requests), len(self.review_posts), len(self.checks)), (1, 1, 1))

    def test_state_write_failure_after_review_does_not_repeat_the_review(self):
        real = State.record

        def flaky(st, repo, pr, sha, **fields):
            if "review_id" in fields:
                raise OSError("disk full")
            return real(st, repo, pr, sha, **fields)

        self.model()
        with mock.patch.object(State, "record", flaky):
            self.assertEqual([o.kind for o in self.tick()], ["retry_later"])
        self.assertEqual(len(self.reviews), 1)
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(len(self.orr.requests), 1)
        self.assertEqual(len(self.review_posts), 1)
        self.assertEqual([c["external_id"] for c in self.checks], ["review"])

    def test_pending_check_not_reposted_if_github_already_has_it(self):
        self.model()
        self.tick()
        st = self.state()
        st._prs[REPO + "#5"][SHA].pop("check_run_id")
        st._save()
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(len(self.checks), 1)

    def test_owed_check_found_on_github_is_recorded_so_it_is_asked_once(self):
        self.model()
        self.tick()
        st = self.state()
        st._prs[REPO + "#5"][SHA].pop("check_run_id")
        st._save()
        runs = lambda: len(self.gh.requests_to("GET", r"/repos/[^/]+/[^/]+/commits/[0-9a-f]+/check-runs"))
        before = runs()
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(runs(), before + 1)
        self.assertEqual(self.state().get(REPO, 5, SHA)["check_run_id"], self.checks[0]["id"])
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(runs(), before + 1)  # no repeat of the API call
        self.assertEqual(len(self.checks), 1)

    def test_review_422_retries_with_everything_in_body(self):
        self.review_statuses = [422]
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])
        self.assertEqual(len(self.review_posts), 2)
        self.assertEqual(len(self.review_posts[0]["comments"]), 1)
        self.assertEqual(self.review_posts[1]["comments"], [])
        self.assertIn("Bad thing", self.review_posts[1]["body"])
        self.assertEqual(self.state().get(REPO, 5, SHA)["review_id"], 900)
        # the folded body says there is no inline thread, and says it once
        folded = self.review_posts[1]["body"]
        self.assertIn("1 must-fix finding, listed at the end of this review.", folded)
        self.assertNotIn("inline below", folded)
        self.assertNotIn("reply inline", folded)
        self.assertEqual(folded.count("so these have no inline thread"), 1)
        self.assertIn("inline below", self.review_posts[0]["body"])

    def test_non_open_pr_discarded(self):
        self.pr_state = "closed"
        self.assertEqual([o.kind for o in self.tick()], ["discarded_stale"])
        self.assertEqual(self.orr.requests, [])
        self.assertEqual(self.posts(), [])


class StaleGuard(Base):
    def test_stale_head_discarded(self):
        self.head_shas = [SHA, OTHER]
        self.model()
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["discarded_stale"])
        self.assertEqual(self.posts(), [])
        self.assertFalse(self.state().seen(REPO, 5, SHA))  # nothing recorded
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 1)  # head moved: the attempt stays (new SHA next)

    def test_task_left_ready_discarded(self):
        def handler(req):
            self.set_task_state("in_progress")
            return 200, completion(model_doc(), usage=USAGE)
        self.orr.responses.append(handler)
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["discarded_stale"])
        self.assertEqual(self.posts(), [])
        self.assertFalse(self.state().seen(REPO, 5, SHA))  # the refund record is bookkeeping only
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 0)  # the discard refunded its attempt
        self.assertEqual(self.state().get(REPO, 5, SHA)["discard_ready_at"], 1000)

    def test_discarded_calls_are_still_spend(self):
        self.head_shas = [SHA, OTHER]
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["discarded_stale"])
        self.assertEqual(self.state().get(REPO, 5, SHA)["cost"], 0.0012)
        self.assertFalse(self.state().seen(REPO, 5, SHA))
        self.assertAlmostEqual(self.state().month_cost(datetime.now()), 0.0012)
        code, out, _ = self.run_main(["status"])
        self.assertIn("this month: $0.0012", out)

    def test_task_left_ready_discard_is_still_spend(self):
        self.leave_ready_during_model(1000)
        self.assertEqual([o.kind for o in self.tick()], ["discarded_stale"])
        self.assertEqual(self.state().get(REPO, 5, SHA)["cost"], 0.0012)
        self.assertAlmostEqual(self.state().month_cost(datetime.now()), 0.0012)

    def test_discard_then_review_on_the_same_sha_sums_the_cost(self):
        self.head_shas = [SHA, OTHER]
        self.model(n=2)
        self.assertEqual([o.kind for o in self.tick()], ["discarded_stale"])
        self.head_shas = [SHA]
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])
        self.assertAlmostEqual(self.state().get(REPO, 5, SHA)["cost"], 0.0024)
        self.assertAlmostEqual(self.state().month_cost(datetime.now()), 0.0024)

    def test_retry_after_invalid_output_records_both_calls(self):
        self.orr.responses.append((200, completion("not json", usage=USAGE)))
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])
        rec = self.state().get(REPO, 5, SHA)
        self.assertAlmostEqual(rec["cost"], 0.0024)
        self.assertEqual((rec["tokens_in"], rec["tokens_out"]), (200, 40))

    def test_a_failed_attempt_that_was_paid_is_recorded(self):
        for _ in range(2):  # invalid output twice: two paid calls, then the error
            self.orr.responses.append((200, completion("not json", usage=USAGE)))
        self.assertEqual([o.kind for o in self.tick()], ["retry_later"])
        self.assertAlmostEqual(self.state().get(REPO, 5, SHA)["cost"], 0.0024)
        self.assertFalse(self.state().seen(REPO, 5, SHA))

    def leave_ready_during_model(self, ready_at):
        """Queue a model reply that flips the task out of ready, as Shepherdr would."""
        self.set_task_state("ready", ready_at=ready_at)

        def handler(req):
            self.set_task_state("in_progress", ready_at=ready_at)
            return 200, completion(model_doc(), usage=USAGE)
        self.orr.responses.append(handler)

    def test_discards_with_distinct_ready_at_never_become_a_failed_verdict(self):
        for i in range(3):
            self.leave_ready_during_model(1000 + i)
            self.assertEqual([o.kind for o in self.tick()], ["discarded_stale"])
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 0)
        self.set_task_state("ready", ready_at=2000)
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])
        self.assertEqual(len(self.orr.requests), 4)
        self.assertNotIn("skip:failed", [c["external_id"] for c in self.checks])

    def test_repeated_discards_with_identical_ready_at_are_bounded(self):
        for _ in range(4):  # one refund per ready_at, so the first is free and 3 more use attempts
            self.leave_ready_during_model(1000)
            self.assertEqual([o.kind for o in self.tick()], ["discarded_stale"])
        self.assertEqual(len(self.orr.requests), 4)
        self.set_task_state("ready", ready_at=1000)  # the same Ready again: no more refunds
        self.assertEqual([o.kind for o in self.tick()], ["failed"])
        self.assertEqual(len(self.orr.requests), 4)
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:failed")


class Skips(Base):
    def test_round_cap(self):
        self.commits = ["c1" * 20, "c2" * 20, SHA]
        for c in self.commits[:2]:
            self.checks.append({"id": 1, "head_sha": c, "external_id": "review", "app": {"id": 7}, "output": {}})
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["round_cap"])
        self.assertEqual(self.orr.requests, [])
        self.assertEqual(self.posts(), ["check-runs"])
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:round_cap")

    def test_round_cap_survives_force_push(self):
        # The reviewed SHAs are gone from the PR (rebase), but GitHub still holds our two reviews.
        self.commits = [SHA]
        for c in ("c1" * 20, "c2" * 20):
            self.reviews.append({"id": 1, "commit_id": c, "user": {"login": "dsr-test[bot]", "type": "Bot"}})
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["round_cap"])
        self.assertEqual(self.orr.requests, [])

    def test_round_cap_counts_local_review_records(self):
        # Neither a check run nor a review is visible on GitHub, but state remembers two reviewed SHAs.
        st = self.state()
        st.record(REPO, 5, "c1" * 20, kind="review")
        st.record(REPO, 5, "c2" * 20, kind="review")
        self.assertEqual([o.kind for o in self.tick()], ["round_cap"])
        self.assertEqual(self.orr.requests, [])

    def test_skip_checks_do_not_count_as_rounds(self):
        self.commits = ["c1" * 20, "c2" * 20, SHA]
        for c in self.commits[:2]:
            self.checks.append({"id": 1, "head_sha": c, "external_id": "skip:too_large", "app": {"id": 7}, "output": {}})
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])

    def test_nothing_reviewable_no_model_call(self):
        self.diff_text = ts_diff("README.md")
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["nothing_reviewable"])
        self.assertEqual(self.orr.requests, [])
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:nothing_reviewable")

    def test_diff_406(self):
        self.diff_status = 406
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["too_large"])
        self.assertEqual(self.orr.requests, [])
        self.assertIn("too large", self.post_bodies("check-runs")[0]["output"]["title"].lower())

    def test_oversized_pack_never_sent(self):
        self.config["budget_tokens"] = 10
        self.write_config()
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["too_large"])
        self.assertEqual(self.orr.requests, [])
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:too_large")

    def test_repo_not_allowed_ignored(self):
        self.set_task_state("ready", repo="shaiu/other")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(self.orr.requests, [])

    def test_disabled_does_nothing(self):
        for value in (False, "false", "true", 1, None):
            self.config["enabled"] = value
            self.write_config()
            self.assertEqual(self.tick(), [], value)
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(self.orr.requests, [])

    def test_not_configured(self):
        (self.cfgdir / "config.local").unlink()
        self.assertEqual(self.tick(), [])
        self.assertIn("not_configured", self.log_text())
        self.assertEqual(self.gh.requests, [])


class Failures(Base):
    def test_model_failures_three_attempts(self):
        for expect in ("retry_later", "retry_later"):
            self.assertEqual([o.kind for o in self.tick()], [expect])
            self.assertEqual(self.posts(), [])
            self.clock += 4000  # past either backoff
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 2)
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["failed"])
        self.assertEqual(self.posts(), ["check-runs"])
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:failed")
        # a failed SHA is not retried
        n = len(self.orr.requests)
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(len(self.orr.requests), n)

    def test_backoff_keeps_a_short_outage_from_using_every_attempt(self):
        t0 = self.clock
        self.assertEqual([o.kind for o in self.tick()], ["retry_later"])  # model down
        self.assertEqual(len(self.orr.requests), 1)
        self.assertEqual(self.state().get(REPO, 5, SHA)["next_try_at"], t0 + 600)
        self.assertFalse(self.state().seen(REPO, 5, SHA))  # still only bookkeeping
        n_gh = len(self.gh.requests)
        for dt in (120, 240, 599):  # the ticks that follow, every two minutes
            self.clock = t0 + dt
            outs = self.tick()
            self.assertEqual([(o.kind, o.detail) for o in outs], [("retry_later", "backoff")])
        self.assertEqual(len(self.orr.requests), 1)  # no model call
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 1)  # no attempt used
        self.assertEqual(self.posts(), [])
        paths = [r["path"] for r in self.gh.requests[n_gh:]]
        self.assertFalse([p for p in paths if p.endswith("/reviews") or "/git/trees/" in p])
        self.assertFalse([p for p in paths if "/pulls/" in p and p.endswith(".diff")])
        self.clock = t0 + 601
        self.model()  # the model is back
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])
        self.assertEqual(len(self.orr.requests), 2)

    def test_three_failures_spaced_past_the_backoff_end_in_a_failed_check(self):
        t0 = self.clock
        kinds = []
        for dt in (0, 601, 601 + 3601):
            self.clock = t0 + dt
            kinds.append(self.tick()[0].kind)
        self.assertEqual(kinds, ["retry_later", "retry_later", "failed"])
        self.assertEqual(len(self.orr.requests), 3)
        self.assertEqual(self.state().get(REPO, 5, SHA)["attempts"], 3)
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:failed")
        self.assertEqual(len(self.post_bodies("check-runs")), 1)

    def test_second_backoff_is_longer(self):
        t0 = self.clock
        self.tick()
        self.clock = t0 + 601
        self.tick()
        self.assertEqual(self.state().get(REPO, 5, SHA)["next_try_at"], t0 + 601 + 3600)
        self.clock = t0 + 601 + 3599
        self.assertEqual([(o.kind, o.detail) for o in self.tick()], [("retry_later", "backoff")])
        self.assertEqual(len(self.orr.requests), 2)

    def test_review_post_failure_also_backs_off(self):
        self.review_statuses = [500]
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["retry_later"])
        self.assertEqual(self.state().get(REPO, 5, SHA)["next_try_at"], self.clock + 600)

    def test_a_pr_in_backoff_does_not_use_a_slot_of_the_tick_limit(self):
        (self.tasks / "s1.json").write_text(json.dumps({"tasks": [
            {"id": 1, "state": "ready", "ready_at": 1000, "pr": {"number": 5, "repo": REPO}},
            {"id": 2, "state": "ready", "ready_at": 2000, "pr": {"number": 6, "repo": REPO}}]}))
        self.state().record(REPO, 5, SHA, attempts=1, next_try_at=self.clock + 600)
        self.model()
        outs = self.tick(limit=1)
        self.assertEqual([(o.pr, o.kind) for o in outs], [(5, "retry_later"), (6, "reviewed")])

    def test_dry_run_ignores_the_backoff(self):
        self.state().record(REPO, 5, SHA, attempts=1, next_try_at=2 ** 40)
        self.model()
        code, out, _ = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["outcome"], "dry_run")
        self.assertEqual(len(self.orr.requests), 1)
        self.assertEqual(self.state().get(REPO, 5, SHA), {"attempts": 1, "next_try_at": 2 ** 40, "ts": mock.ANY})

    def test_dry_run_failure_writes_no_backoff(self):
        self.run_main(["review", REPO, "5", "--dry-run"])  # the model is down
        self.assertFalse((self.statedir / "state.json").exists())

    def test_non_api_failure_after_model_is_bounded(self):
        self.model(n=3)
        with mock.patch("dsr.tick.place", side_effect=RuntimeError("boom")):
            kinds = [self.tick()[0].kind for _ in range(4)]
        self.assertEqual(kinds, ["retry_later", "retry_later", "retry_later", "failed"])
        self.assertEqual(len(self.orr.requests), 3)
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 4)
        self.assertEqual(self.posts(), ["check-runs"])
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:failed")
        self.assertEqual([o.kind for o in self.tick()], ["skipped_seen"])
        self.assertEqual(len(self.orr.requests), 3)

    def test_ctx_repr_hides_secrets(self):
        ctx = make_ctx()
        self.assertTrue(ensure_secrets(ctx))
        self.assertEqual(ctx.openrouter_key, KEY)
        text = repr(ctx)
        self.assertNotIn(KEY, text)
        self.assertNotIn("sk-or-TESTKEY", text)

    def test_review_post_failure_counts_attempt(self):
        self.review_statuses = [500]
        self.model()
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["retry_later"])
        self.assertEqual(self.state().attempts(REPO, 5, SHA), 1)
        self.assertNotIn("review_id", self.state().get(REPO, 5, SHA))

    def test_keychain_locked_skips_tick(self):
        self.write_security(locked=True)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(self.orr.requests, [])
        self.assertIn("keychain_unavailable", self.log_text())
        self.assertFalse((self.statedir / "state.json").exists())

    def test_bad_base64_pem_is_unavailable(self):
        self.write_security(app_b64="!!!not base64!!!")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.requests, [])
        self.assertIn("keychain_unavailable", self.log_text())

    def test_one_bad_pr_does_not_stop_others(self):
        (self.tasks / "s1.json").write_text(json.dumps({"tasks": [
            {"id": 1, "state": "ready", "ready_at": 1000, "pr": {"number": 5, "repo": REPO}},
            {"id": 2, "state": "ready", "ready_at": 2000, "pr": {"number": 6, "repo": REPO}}]}))
        self.gh.on("GET", r"/repos/[^/]+/[^/]+/pulls/5", (500, {"message": "boom"}))
        self.model()
        outs = self.tick()
        self.assertEqual([(o.pr, o.kind) for o in outs], [(5, "retry_later"), (6, "reviewed")])
        self.assertIn("pr_error", self.log_text())

    def test_bad_deny_globs_are_a_config_error(self):
        for pat in ("agent/{a,b}", "agent/[tT]emplate", "x}", "x]", "", "/", "//", "  "):
            self.config["deny"] = {"shaiu/ausie": [pat]}
            self.write_config()
            self.assertIsNone(make_ctx(), pat)
        self.assertIn("config_error", self.log_text())
        self.assertIn("ValueError", self.log_text())

    def test_limits_that_would_fail_later_are_a_config_error(self):
        for key, bad in (("neighbors", 1), ("neighbors", -1), ("max_rounds", 0), ("max_rounds", -2),
                         ("budget_tokens", 0), ("budget_tokens", -5)):
            with self.subTest(key=key, value=bad):
                self.config = dict(self.config, **{key: bad})
                self.write_config()
                self.assertIsNone(make_ctx())
                code, _, err = self.run_main(["tick"])
                self.assertNotEqual(code, 0)
                self.assertNotIn("Traceback", err)
                self.assertEqual(self.gh.requests, [])
                self.assertEqual(self.orr.requests, [])
        self.assertIn("config_error", self.log_text())
        self.assertIn("ValueError", self.log_text())

    def test_valid_limits_still_pass(self):
        self.config = dict(self.config, neighbors=0, max_rounds=1, budget_tokens=1)
        self.write_config()
        self.assertIsNotNone(make_ctx())

    def test_unknown_exception_logs_class_only(self):
        with mock.patch("dsr.tick.review_pr", side_effect=RuntimeError("LEAKY-secret-text")):
            outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["retry_later"])
        log = self.log_text()
        self.assertIn("RuntimeError", log)
        self.assertNotIn("LEAKY", log)


class Cli(Base):
    def test_dry_run_posts_nothing(self):
        self.model()
        code, out, _ = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(len(doc["findings"]), 2)
        self.assertEqual(doc["withheld"], [])
        self.assertEqual(doc["cost"], 0.0012)
        self.assertEqual(self.posts(), [])
        self.assertFalse((self.statedir / "state.json").exists())

    def test_dry_run_failure_prints_a_reason_on_stderr(self):
        code, out, err = self.run_main(["review", REPO, "5", "--dry-run"])  # model queue empty: 500
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("retry_later", err)
        self.assertIn("%s#5" % REPO, err)
        self.assertEqual(self.posts(), [])
        self.pr_state = "closed"
        code, out, err = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertEqual(out, "")
        self.assertIn("discarded_stale", err)

    def test_dry_run_json_outcomes_not_repeated_on_stderr(self):
        self.model()
        code, out, err = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertEqual((code, err), (0, ""))
        self.diff_text = ts_diff("README.md")
        code, out, err = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertEqual(json.loads(out)["outcome"], "nothing_reviewable")
        self.assertEqual(err, "")

    def test_dry_run_ignores_prior_review(self):
        self.model()
        self.tick()
        self.model()
        code, out, _ = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertEqual(json.loads(out)["outcome"], "dry_run")
        self.assertEqual(len(self.orr.requests), 2)

    def test_review_posts_like_a_tick(self):
        self.model()
        code, out, _ = self.run_main(["review", REPO, "5"])
        self.assertEqual(code, 0)
        self.assertIn("reviewed", out)
        self.assertEqual(self.posts(), ["reviews", "check-runs"])
        self.assertTrue(self.state().seen(REPO, 5, SHA))

    def test_review_refused_while_tick_running(self):
        self.model()
        with tick_lock(self.statedir) as got:
            self.assertTrue(got)
            code, out, err = self.run_main(["review", REPO, "5"])
        self.assertEqual(code, 1)
        self.assertIn("a tick is running, try again", out + err)
        self.assertEqual(self.gh.requests, [])

    def test_review_refuses_repo_not_allowed(self):
        code, out, err = self.run_main(["review", "shaiu/other", "5", "--dry-run"])
        self.assertNotEqual(code, 0)
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(self.orr.requests, [])

    def test_review_keychain_locked(self):
        self.write_security(locked=True)
        code, _, _ = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertNotEqual(code, 0)
        self.assertEqual(self.gh.requests, [])

    def test_review_disabled(self):
        self.config["enabled"] = "false"
        self.write_config()
        code, _, _ = self.run_main(["review", REPO, "5", "--dry-run"])
        self.assertNotEqual(code, 0)
        self.assertEqual(self.gh.requests, [])

    def test_bad_usage(self):
        self.assertEqual(self.run_main([])[0], 2)
        self.assertEqual(self.run_main(["review", REPO])[0], 2)
        self.assertEqual(self.run_main(["review", REPO, "x"])[0], 2)
        self.assertEqual(self.run_main(["bogus"])[0], 2)

    def test_config_error_does_not_crash(self):
        for content in ("{not json", None):
            if content is None:
                (self.cfgdir / "config.json").unlink()
            else:
                (self.cfgdir / "config.json").write_text(content)
            for argv in (["tick"], ["review", REPO, "5", "--dry-run"]):
                code, out, err = self.run_main(argv)
                self.assertNotEqual(code, 0)
                self.assertNotIn("Traceback", out + err)
        log = self.log_text()
        self.assertIn("config_error", log)
        self.assertIn("JSONDecodeError", log)
        self.assertEqual(self.gh.requests, [])

    def test_tick_command(self):
        self.model()
        code, out, _ = self.run_main(["tick"])
        self.assertEqual(code, 0)
        self.assertIn("reviewed", out)
        self.assertNotIn(KEY, out)

    def test_tick_command_disabled_exits_zero(self):
        self.config["enabled"] = False
        self.write_config()
        self.assertEqual(self.run_main(["tick"])[0], 0)

    def test_status(self):
        self.model()
        self.tick()
        code, out, _ = self.run_main(["status"])
        self.assertEqual(code, 0)
        self.assertIn(REPO + "#5", out)
        self.assertIn(SHA[:7], out)
        self.assertIn("0.0012", out)
        self.assertNotIn(KEY, out)

    def test_status_empty(self):
        code, out, _ = self.run_main(["status"])
        self.assertEqual(code, 0)
        self.assertIn("month", out.lower())


class FileKind(Base):
    """The file kind comes from the head tree, because a diff header cannot show a pure rename of a symlink."""

    def test_pure_rename_of_a_symlink_is_withheld_and_never_fetched(self):
        self.diff_text = ("diff --git a/src/a.ts b/src/b.ts\nsimilarity index 100%\n"
                          "rename from src/a.ts\nrename to src/b.ts\n")
        self.files = {"src/b.ts": b"DENIED-TARGET-TEXT\n"}
        self.tree_modes = {"src/b.ts": "120000"}
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["nothing_reviewable"])
        self.assertEqual(self.orr.requests, [])
        self.assertEqual([r for r in self.gh.requests if "/contents/" in r["path"]], [])

    def test_symlinked_root_claude_md_is_not_sent(self):
        self.files = {"src/a.ts": b"const a = 1;\nconst d = 4;\n", "CLAUDE.md": b"RULES-FROM-SYMLINK-TARGET\n"}
        self.tree_modes = {"CLAUDE.md": "120000"}
        self.model()
        self.assertEqual([o.kind for o in self.tick()], ["reviewed"])
        self.assertNotIn("RULES-FROM-SYMLINK-TARGET", json.dumps(self.orr.requests[0]["body"]))
        self.assertEqual([r for r in self.gh.requests if r["path"].endswith("/contents/CLAUDE.md")], [])

    def test_regular_root_claude_md_is_still_sent(self):
        self.files = {"src/a.ts": b"const a = 1;\nconst d = 4;\n", "CLAUDE.md": b"RULES-OK\n"}
        self.model()
        self.tick()
        self.assertIn("RULES-OK", json.dumps(self.orr.requests[0]["body"]))

    def test_truncated_tree_fails_closed(self):
        self.tree_truncated = True
        self.files = {"src/a.ts": b"x\n", "CLAUDE.md": b"RULES\n"}
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["nothing_reviewable"])
        self.assertEqual(self.orr.requests, [])
        self.assertEqual([r for r in self.gh.requests if "/contents/" in r["path"]], [])
        self.assertEqual(self.post_bodies("check-runs")[0]["external_id"], "skip:nothing_reviewable")

    def test_tree_fetched_once_per_review(self):
        self.model()
        self.tick()
        self.assertEqual(self.tree_calls, 1)


class Egress(Base):
    def test_ausie_template_never_sent(self):
        self.set_task_state("ready", repo="shaiu/ausie")
        self.diff_text = (ts_diff("agent/template/ausie/a.ts", ("TEMPLATE_DIFF_LINE",))
                          + ts_diff("src/b.ts", ("const b = 2;",)))
        self.files = {"agent/template/ausie/a.ts": b"TEMPLATE_FILE_CONTENT\n", "src/b.ts": b"const b = 1;\n"}
        self.model(model_doc([{"file": "src/b.ts", "line": 2, "severity": "major", "title": "T", "body": "B"}]))
        outs = self.tick()
        self.assertEqual([o.kind for o in outs], ["reviewed"])
        sent = json.dumps(self.orr.requests[0]["body"])
        self.assertNotIn("TEMPLATE_DIFF_LINE", sent)
        self.assertNotIn("TEMPLATE_FILE_CONTENT", sent)
        fetched = [r["path"] for r in self.gh.requests if "/contents/" in r["path"]]
        self.assertFalse([p for p in fetched if "agent" in p], fetched)
        # the withheld path is reported on the check, not in the model-facing blocks
        summary = self.post_bodies("check-runs")[0]["output"]["summary"]
        self.assertIn("agent/template/ausie/a.ts", summary)


if __name__ == "__main__":
    unittest.main()
