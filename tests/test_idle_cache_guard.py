"""Tests for the Claude Code hook that stops one prompt into an expired, tall cache.

Run:  /usr/bin/python3 tests/test_idle_cache_guard.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

HOOK = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "claude", ".claude", "hooks", "idle-cache-guard.py",
)
SESSION = "11111111-2222-4333-8444-555555555555"
NOW = 1_800_000_000.0


def load_hook():
    spec = importlib.util.spec_from_file_location("idle_cache_guard", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def assistant(epoch, context, model="claude-opus-5-5", sidechain=False):
    return {
        "type": "assistant", "timestamp": iso(epoch), "isSidechain": sidechain,
        "message": {"model": model, "role": "assistant", "usage": {
            "input_tokens": 2,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": context - 1002,
            "output_tokens": 300,
        }},
    }


def other(kind, epoch):
    return {"type": kind, "timestamp": iso(epoch), "message": {"role": "user", "content": "x"}}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.transcript = os.path.join(self.tmp.name, SESSION + ".jsonl")

    def write(self, *records, raw_tail=""):
        with open(self.transcript, "w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
            f.write(raw_tail)

    def payload(self, prompt="carry on", **extra):
        data = {
            "session_id": SESSION, "transcript_path": self.transcript,
            "cwd": self.tmp.name, "hook_event_name": "UserPromptSubmit", "prompt": prompt,
        }
        data.update(extra)
        return data

    def decide(self, prompt="carry on", now=NOW, headless=False, env=None):
        hook = load_hook()
        return hook.decide(self.payload(prompt), now, self.state, headless=lambda: headless,
                           env=env or {})


class LastUsage(Fixture):
    def test_takes_the_last_main_assistant_record(self):
        self.write(assistant(NOW - 9000, 50_000), assistant(NOW - 4000, 300_000),
                   other("user", NOW - 3990), other("system", NOW - 3980))
        ctx, ts, model = load_hook().last_usage(self.transcript)
        self.assertEqual(ctx, 300_000)
        self.assertAlmostEqual(ts, NOW - 4000, places=0)
        self.assertEqual(model, "claude-opus-5-5")

    def test_skips_sidechain_and_synthetic_records(self):
        synthetic = assistant(NOW - 100, 0, model="<synthetic>")
        synthetic["message"]["usage"] = {"input_tokens": 0, "output_tokens": 0}
        self.write(assistant(NOW - 4000, 300_000),
                   assistant(NOW - 200, 20_000, sidechain=True), synthetic)
        ctx, ts, _ = load_hook().last_usage(self.transcript)
        self.assertEqual(ctx, 300_000)
        self.assertAlmostEqual(ts, NOW - 4000, places=0)

    def test_reads_past_a_huge_record_at_the_end(self):
        big = other("user", NOW - 3000)
        big["message"]["content"] = "y" * 3_000_000
        self.write(assistant(NOW - 4000, 300_000), big)
        ctx, _, _ = load_hook().last_usage(self.transcript)
        self.assertEqual(ctx, 300_000)

    def test_tolerates_a_torn_last_line(self):
        self.write(assistant(NOW - 4000, 300_000), raw_tail='{"type": "assis')
        ctx, _, _ = load_hook().last_usage(self.transcript)
        self.assertEqual(ctx, 300_000)

    def test_none_after_a_compaction(self):
        # /compact writes a boundary and a summary, but no assistant usage.
        self.write(assistant(NOW - 10 * 3600, 400_000),
                   {"type": "system", "subtype": "compact_boundary", "timestamp": iso(NOW - 120)},
                   dict(other("user", NOW - 120), isCompactSummary=True))
        self.assertIsNone(load_hook().last_usage(self.transcript))

    def test_uses_the_reply_after_a_compaction(self):
        self.write(assistant(NOW - 10 * 3600, 400_000),
                   {"type": "system", "subtype": "compact_boundary", "timestamp": iso(NOW - 4000)},
                   assistant(NOW - 3900, 150_000))
        self.assertEqual(load_hook().last_usage(self.transcript)[0], 150_000)

    def test_skips_a_record_with_a_bad_timestamp(self):
        bad = assistant(NOW - 100, 200_000)
        bad["timestamp"] = "yesterday"
        missing = assistant(NOW - 90, 210_000)
        del missing["timestamp"]
        self.write(assistant(NOW - 4000, 300_000), bad, missing)
        ctx, ts, _ = load_hook().last_usage(self.transcript)
        self.assertEqual(ctx, 300_000)

    def test_none_when_no_usage(self):
        self.write(other("user", NOW - 10))
        self.assertIsNone(load_hook().last_usage(self.transcript))


class Price(unittest.TestCase):
    def test_one_hour_write_prices(self):
        price = load_hook().write_cost
        self.assertAlmostEqual(price("claude-opus-5-5", 1_000_000), 8.0)
        self.assertAlmostEqual(price("claude-opus-5-5[1m]", 300_000), 2.4)
        self.assertAlmostEqual(price("claude-sonnet-5-5", 1_000_000), 4.0)
        self.assertAlmostEqual(price("claude-fable-5-2", 1_000_000), 16.0)

    def test_old_opus_models_cost_more(self):
        price = load_hook().write_cost
        self.assertAlmostEqual(price("claude-opus-4-1-20250805", 1_000_000), 30.0)
        self.assertAlmostEqual(price("claude-opus-4-20250514", 1_000_000), 30.0)
        self.assertAlmostEqual(price("claude-opus-4-0", 1_000_000), 30.0)
        self.assertAlmostEqual(price("claude-opus-4-8", 1_000_000), 10.0)
        self.assertAlmostEqual(price("claude-opus-4-5-20251101", 1_000_000), 10.0)

    def test_haiku_is_priced_by_prompt_length(self):
        price = load_hook().write_cost
        self.assertAlmostEqual(price("claude-haiku-5-5", 100_000), 0.02)
        self.assertAlmostEqual(price("claude-haiku-5-5", 200_000), 0.2)

    def test_unknown_model_has_no_price(self):
        self.assertIsNone(load_hook().write_cost("gpt-9", 300_000))


class Decide(Fixture):
    def test_blocks_idle_and_tall(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        reason = self.decide()
        self.assertIsNotNone(reason)
        self.assertIn("300K", reason)
        self.assertIn("$2.40", reason)
        self.assertIn("claude-opus-5-5", reason)
        self.assertIn("same prompt again", reason)
        # A handoff written by this session is not cheaper: it re-reads the same context.
        self.assertIn("costs the same", reason)
        self.assertIn("/clear", reason)
        self.assertNotIn("Cheaper", reason)

    def test_passes_idle_but_small(self):
        self.write(assistant(NOW - 2 * 3600, 80_000))
        self.assertIsNone(self.decide())

    def test_passes_fresh_and_tall(self):
        self.write(assistant(NOW - 30 * 60, 300_000))
        self.assertIsNone(self.decide())

    def test_resend_within_grace_passes_once(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNotNone(self.decide(now=NOW))
        self.assertIsNone(self.decide(now=NOW + 120))
        # The pass is used up: a later idle prompt is guarded again.
        self.assertIsNotNone(self.decide(now=NOW + 125))

    def test_resend_after_grace_is_blocked_again(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNotNone(self.decide(now=NOW))
        self.assertIsNotNone(self.decide(now=NOW + 11 * 60))

    def test_grace_is_per_session(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNotNone(self.decide(now=NOW))
        hook = load_hook()
        data = self.payload()
        data["session_id"] = "99999999-2222-4333-8444-555555555555"
        self.assertIsNotNone(hook.decide(data, NOW + 60, self.state,
                                         headless=lambda: False, env={}))

    def test_slash_commands_pass(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        for prompt in ("/compact", "/clear", "  /compact keep the plan", "/model sonnet"):
            self.assertIsNone(self.decide(prompt=prompt), prompt)

    def test_after_compact_the_next_prompt_passes(self):
        self.write(assistant(NOW - 10 * 3600, 400_000),
                   {"type": "system", "subtype": "compact_boundary", "timestamp": iso(NOW - 120)},
                   dict(other("user", NOW - 120), isCompactSummary=True))
        self.assertIsNone(self.decide())

    def test_pasted_paths_and_html_are_guarded(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        for prompt in ("/Users/me/proj/foo.py is broken, fix it", "/", "/ what now",
                       "<div>hi</div> why does this render wrong", "<b>bold</b>"):
            shutil.rmtree(self.state, ignore_errors=True)  # each is a first send, not a resend
            self.assertIsNotNone(self.decide(prompt=prompt), prompt)

    def test_commands_and_harness_turns_pass(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        for prompt in ("/plugin:skill some args", "/code-review high origin/main...HEAD",
                       "<task-notification>\n<task-id>1</task-id>", "<command-name>/x</command-name>"):
            self.assertIsNone(self.decide(prompt=prompt), prompt)

    def test_block_message_points_at_cheap_handoff(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIn("/cheap-handoff", self.decide())

    def handoff_decide(self, handoff, prompt="/cheap-handoff"):
        hook = load_hook()
        return hook.decide(self.payload(prompt), NOW, self.state, headless=lambda: False,
                           env={}, handoff=handoff)

    def test_cheap_handoff_is_run_by_the_hook_and_never_reaches_the_model(self):
        # Fresh and small: the command is handled whatever the cache state.
        self.write(assistant(NOW - 60, 20_000))
        calls = []

        def handoff(transcript, cwd):
            calls.append((transcript, cwd))
            return {"path": "/p/.handoff/HANDOFF-x.md", "input_tokens": 41_000, "cost": 0.012}

        reason = self.handoff_decide(handoff, prompt="  /cheap-handoff ")
        self.assertEqual(calls, [(self.transcript, self.tmp.name)])
        self.assertIn("/p/.handoff/HANDOFF-x.md", reason)
        self.assertIn("41K", reason)
        self.assertIn("$0.012", reason)
        self.assertIn("/clear", reason)

    def test_failed_cheap_handoff_still_blocks(self):
        self.write(assistant(NOW - 60, 20_000))

        def handoff(transcript, cwd):
            raise RuntimeError("claude exited 1")

        reason = self.handoff_decide(handoff)
        self.assertIn("failed", reason)
        self.assertIn("claude exited 1", reason)

    def test_other_slash_commands_do_not_run_the_handoff(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNone(self.handoff_decide(lambda *a: self.fail("ran"),
                                              prompt="/cheap-handoffs"))

    def test_headless_runs_pass(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNone(self.decide(headless=True))

    def test_thresholds_from_env(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNone(self.decide(env={"IDLE_CACHE_GUARD_IDLE_MIN": "180"}))
        self.assertIsNone(self.decide(env={"IDLE_CACHE_GUARD_MIN_TOKENS": "400000"}))
        self.assertIsNone(self.decide(env={"IDLE_CACHE_GUARD": "off"}))

    def test_bad_env_values_fall_back_to_defaults(self):
        self.write(assistant(NOW - 2 * 3600, 300_000))
        self.assertIsNotNone(self.decide(env={"IDLE_CACHE_GUARD_IDLE_MIN": "soon"}))

    def test_unknown_model_still_blocks_without_a_price(self):
        self.write(assistant(NOW - 2 * 3600, 300_000, model="some-new-model"))
        reason = self.decide()
        self.assertIsNotNone(reason)
        self.assertIn("300K", reason)
        self.assertNotIn("$", reason)


class EndToEnd(Fixture):
    """Run the hook as Claude Code does: JSON on stdin, read stdout and exit code."""

    def run_hook(self, stdin):
        env = dict(os.environ, IDLE_CACHE_GUARD_STATE_DIR=self.state)
        return subprocess.run([sys.executable, HOOK], input=stdin, capture_output=True,
                              text=True, env=env, timeout=10)

    def test_block_output_format(self):
        self.write(assistant(time.time() - 2 * 3600, 300_000))
        r = self.run_hook(json.dumps(self.payload()))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn("300K", out["reason"])

    def test_pass_prints_nothing(self):
        self.write(assistant(time.time() - 60, 300_000))
        r = self.run_hook(json.dumps(self.payload()))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_fails_open(self):
        cases = {
            "broken json": "{not json",
            "empty": "",
            "list": "[1, 2]",
            "missing transcript": json.dumps(self.payload() | {"transcript_path": "/nonexistent/x.jsonl"}),
            "no transcript field": json.dumps({"session_id": SESSION, "prompt": "hi"}),
            "bad session id": json.dumps(self.payload() | {"session_id": "../../etc"}),
        }
        self.write(assistant(time.time() - 2 * 3600, 300_000))
        for name, stdin in cases.items():
            r = self.run_hook(stdin)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), name)

    def test_is_fast_on_a_big_transcript(self):
        with open(self.transcript, "w") as f:
            line = json.dumps(other("user", time.time() - 9000)) + "\n"
            f.write(line * 200_000)  # ~25 MB
            f.write(json.dumps(assistant(time.time() - 2 * 3600, 300_000)) + "\n")
        start = time.monotonic()
        r = self.run_hook(json.dumps(self.payload()))
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(json.loads(r.stdout)["decision"], "block")


if __name__ == "__main__":
    unittest.main()
