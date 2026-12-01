from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from dsr.config import Paths, is_must_fix, load_config, read_secret

COMMITTED_CONFIG = {
    "model": "deepseek/deepseek-v4.1-flash-1017",
    "max_rounds": 2,
    "neighbors": 0,
    "budget_tokens": 120000,
    "enabled": True,
    "deny": {"shaiu/ausie": ["agent/template/**", "**/test-fixtures/**"]},
}


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.config_dir = root / "config"
        self.config_dir.mkdir()
        self.settings = root / "settings.json"
        self.paths = Paths(
            config_dir=self.config_dir,
            state_dir=root / "state",
            shepherdr_tasks=root / "tasks",
            shepherdr_settings=self.settings,
        )

    def write(self, name, text):
        (self.config_dir / name).write_text(text)

    def test_defaults_and_local_overlay(self):
        self.write("config.json", json.dumps(COMMITTED_CONFIG))
        self.write("config.local", json.dumps({"app_id": 123, "enabled": False}))
        cfg = load_config(self.paths)
        self.assertEqual(cfg.app_id, 123)
        self.assertIs(cfg.enabled, False)
        self.assertEqual(cfg.max_rounds, 2)
        self.assertEqual(cfg.model, "deepseek/deepseek-v4.1-flash-1017")
        self.assertEqual(cfg.deny["shaiu/ausie"], ["agent/template/**", "**/test-fixtures/**"])

    def test_no_local_file_leaves_app_id_unset(self):
        self.write("config.json", json.dumps(COMMITTED_CONFIG))
        cfg = load_config(self.paths)
        self.assertIsNone(cfg.app_id)
        self.assertIs(cfg.enabled, True)

    def test_allowed_repos_ignores_comments(self):
        self.write("config.json", json.dumps(COMMITTED_CONFIG))
        self.write("allowed-repos", "# hdr\nshaiu/ausie\n\n  shaiu/nanoclaw  # x\n")
        self.assertEqual(load_config(self.paths).allowed, ["shaiu/ausie", "shaiu/nanoclaw"])

    def test_must_fix_from_shepherdr(self):
        self.write("config.json", json.dumps(COMMITTED_CONFIG))
        self.settings.write_text(json.dumps({"everywhere": {"tasks": {"must_fix": "blocker"}}}))
        self.assertEqual(load_config(self.paths).must_fix, "blocker")

    def test_must_fix_missing_file_defaults_to_major(self):
        self.write("config.json", json.dumps(COMMITTED_CONFIG))
        self.assertEqual(load_config(self.paths).must_fix, "major")

    def test_must_fix_invalid_value_defaults_to_major(self):
        self.write("config.json", json.dumps(COMMITTED_CONFIG))
        self.settings.write_text(json.dumps({"everywhere": {"tasks": {"must_fix": "bogus"}}}))
        self.assertEqual(load_config(self.paths).must_fix, "major")

    def test_is_must_fix(self):
        self.assertTrue(is_must_fix("major", "major"))
        self.assertTrue(is_must_fix("blocker", "major"))
        self.assertFalse(is_must_fix("minor", "major"))
        self.assertTrue(is_must_fix("minor", "minor"))

    def test_paths_from_env(self):
        env = {
            "DSR_CONFIG_DIR": "/c",
            "DSR_STATE_DIR": "/s",
            "DSR_SHEPHERDR_TASKS": "/t",
            "DSR_SHEPHERDR_SETTINGS": "/set.json",
        }
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            p = Paths.from_env()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(
            (p.config_dir, p.state_dir, p.shepherdr_tasks, p.shepherdr_settings),
            (Path("/c"), Path("/s"), Path("/t"), Path("/set.json")),
        )

    def test_paths_default_under_home(self):
        keys = ["DSR_CONFIG_DIR", "DSR_STATE_DIR", "DSR_SHEPHERDR_TASKS", "DSR_SHEPHERDR_SETTINGS"]
        old = {k: os.environ.pop(k, None) for k in keys}
        try:
            p = Paths.from_env()
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v
        home = Path.home()
        self.assertEqual(p.config_dir, home / ".config/deepseek-review")
        self.assertEqual(p.state_dir, home / ".local/state/deepseek-review")
        self.assertEqual(p.shepherdr_tasks, home / ".local/share/shepherdr/tasks")
        self.assertEqual(p.shepherdr_settings, home / ".config/shepherdr/settings.json")


class ReadSecretTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old = os.environ.get("DSR_SECURITY")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("DSR_SECURITY", None)
        else:
            os.environ["DSR_SECURITY"] = self._old

    def stub(self, body):
        path = Path(self._tmp.name) / "security"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        os.environ["DSR_SECURITY"] = str(path)
        return path

    def test_read_secret_stub(self):
        self.stub("echo abc\n")
        self.assertEqual(read_secret("svc"), "abc")

    def test_read_secret_nonzero_exit_is_none(self):
        self.stub("exit 44\n")
        self.assertIsNone(read_secret("svc"))

    def test_read_secret_passes_service_and_real_account_not_env_user(self):
        log = Path(self._tmp.name) / "argv"
        self.stub('printf "%s\\n" "$@" > "{}"\necho s3cret\n'.format(log))
        import pwd
        old_user = os.environ.get("USER")
        os.environ["USER"] = "not-the-real-user"
        try:
            self.assertEqual(read_secret("svc-x"), "s3cret")
        finally:
            if old_user is None:
                os.environ.pop("USER", None)
            else:
                os.environ["USER"] = old_user
        argv = log.read_text().split("\n")
        self.assertEqual(argv[:6], ["find-generic-password", "-s", "svc-x", "-a", pwd.getpwuid(os.getuid()).pw_name, "-w"])
        self.assertNotIn("s3cret", log.read_text())

    def test_read_secret_missing_binary_is_none(self):
        os.environ["DSR_SECURITY"] = str(Path(self._tmp.name) / "nope")
        self.assertIsNone(read_secret("svc"))

    def test_read_secret_empty_output_is_none(self):
        self.stub("echo\n")
        self.assertIsNone(read_secret("svc"))


if __name__ == "__main__":
    unittest.main()
