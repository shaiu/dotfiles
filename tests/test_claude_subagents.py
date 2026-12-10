"""Tests for the Claude Code hook that labels a Herdr terminal with its running sub-agents.

Runs the hook as Claude Code would, against a fake HOME with a fake `hc` that logs its arguments.
Run:  /usr/bin/python3 tests/test_claude_subagents.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
HOOK = os.path.join(ROOT, "claude", ".claude", "hooks", "claude-subagents.py")
INSTALL = os.path.join(ROOT, "claude", "install-claude-subagents.sh")


class Hook(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.home, ".local", "bin"))
        self.log = os.path.join(self.home, "hc.log")
        hc = os.path.join(self.home, ".local", "bin", "hc")
        with open(hc, "w") as f:
            f.write(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.log}"\n')
        os.chmod(hc, 0o755)

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.home])

    def run_hook(self, payload, terminal="t7"):
        env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "HC_SCOPE": "scope1"}
        if terminal:
            env["HC_TERMINAL_ID"] = terminal
        p = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), env=env,
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")   # SessionStart output would land in Claude's context

    def calls(self):
        if not os.path.exists(self.log):
            return []
        return open(self.log).read().splitlines()

    def start(self, aid, kind):
        self.run_hook({"hook_event_name": "SubagentStart", "agent_id": aid, "agent_type": kind})

    def stop(self, aid):
        self.run_hook({"hook_event_name": "SubagentStop", "agent_id": aid, "agent_type": "x"})

    def test_start_and_stop_track_the_list(self):
        self.start("a1", "Explore")
        self.start("a2", "web-fetch")
        self.stop("a1")
        self.stop("a2")
        self.assertEqual(self.calls(), [
            "label t7 claude.subagents=Explore",
            "label t7 claude.subagents=Explore,web-fetch",
            "label t7 claude.subagents=web-fetch",
            "label t7 claude.subagents=",
        ])

    def test_unknown_stop_changes_nothing(self):
        self.stop("never-started")
        self.assertEqual(self.calls(), [])

    def test_session_start_resets_on_startup_and_resume_only(self):
        self.start("a1", "Explore")
        self.run_hook({"hook_event_name": "SessionStart", "source": "compact"})
        self.assertEqual(self.calls()[-1], "label t7 claude.subagents=Explore")
        self.run_hook({"hook_event_name": "SessionStart", "source": "resume"})
        self.assertEqual(self.calls()[-1], "label t7 claude.subagents=")

    def test_session_end_clears(self):
        self.start("a1", "Plan")
        self.run_hook({"hook_event_name": "SessionEnd", "reason": "exit"})
        self.assertEqual(self.calls()[-1], "label t7 claude.subagents=")

    def test_outside_herdr_does_nothing(self):
        self.run_hook({"hook_event_name": "SubagentStart", "agent_id": "a1", "agent_type": "Explore"}, terminal=None)
        self.assertEqual(self.calls(), [])

    def test_agent_type_is_sanitised(self):
        self.start("a1", "evil,type=x y")
        self.assertEqual(self.calls(), ["label t7 claude.subagents=eviltypexy"])

    def test_terminals_are_separate(self):
        self.start("a1", "Explore")
        self.run_hook({"hook_event_name": "SubagentStart", "agent_id": "b1", "agent_type": "Plan"}, terminal="t8")
        self.assertEqual(self.calls(), ["label t7 claude.subagents=Explore", "label t8 claude.subagents=Plan"])

    def test_parallel_starts_lose_nothing(self):
        threads = [threading.Thread(target=self.start, args=(f"a{i}", "Explore")) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.calls()[-1], "label t7 claude.subagents=" + ",".join(["Explore"] * 8))

    def test_bad_input_is_ignored(self):
        env = {"HOME": self.home, "PATH": "/usr/bin:/bin", "HC_TERMINAL_ID": "t7"}
        p = subprocess.run([sys.executable, HOOK], input="not json", env=env, capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout, self.calls()), (0, "", []))


class Install(unittest.TestCase):
    def test_registers_each_event_once(self):
        home = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", "settings.json"), "w") as f:
                json.dump({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "other"}]}]}, "x": 1}, f)
            for _ in range(2):
                subprocess.run(["bash", INSTALL], env={"HOME": home, "PATH": "/usr/bin:/bin"}, check=True, capture_output=True)
            s = json.load(open(os.path.join(home, ".claude", "settings.json")))
            self.assertEqual(s["x"], 1)
            for event in ("SubagentStart", "SubagentStop", "SessionStart", "SessionEnd"):
                mine = [h for g in s["hooks"][event] for h in g["hooks"] if "claude-subagents.py" in h["command"]]
                self.assertEqual(len(mine), 1, event)
            self.assertEqual(len(s["hooks"]["SessionStart"]), 2)   # the other hook stays
            self.assertTrue(os.access(os.path.join(home, ".claude", "hooks", "claude-subagents.py"), os.X_OK))
        finally:
            subprocess.run(["rm", "-rf", home])


if __name__ == "__main__":
    unittest.main()
