from __future__ import annotations

import unittest

from dsr.diff import UNPARSEABLE, parse_diff
from dsr.pack import Pack, build_pack


def mod(path, body="x"):
    return (
        "diff --git a/%s b/%s\n--- a/%s\n+++ b/%s\n@@ -1,1 +1,1 @@\n-old\n+%s\n"
        % (path, path, path, path, body)
    )


def new(path, body="x"):
    return (
        "diff --git a/%s b/%s\nnew file mode 100644\nindex 0000000..1111111\n"
        "--- /dev/null\n+++ b/%s\n@@ -0,0 +1,1 @@\n+%s\n" % (path, path, path, body)
    )


def deleted(path):
    return (
        "diff --git a/%s b/%s\ndeleted file mode 100644\nindex 1111111..0000000\n"
        "--- a/%s\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-gone\n" % (path, path, path)
    )


def rename(old, newp):
    return (
        "diff --git a/%s b/%s\nsimilarity index 90%%\nrename from %s\nrename to %s\n"
        "--- a/%s\n+++ b/%s\n@@ -1,1 +1,1 @@\n-old\n+new\n" % (old, newp, old, newp, old, newp)
    )


BINARY = "diff --git a/img.py b/img.py\nindex 1111111..2222222 100644\nBinary files a/img.py and b/img.py differ\n"


class Recorder:
    def __init__(self, files):
        self.files = files
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return self.files.get(path)


def pack_for(diff, files=None, deny=(), budget=120_000, **kw):
    rec = Recorder(files or {})
    p = build_pack(parse_diff(diff), rec, list(deny), budget, **kw)
    return p, rec


class PackTest(unittest.TestCase):
    def test_withheld_hunks_removed(self):
        p, _ = pack_for(mod("a.ts") + mod("notes.md", "secret-note"))
        self.assertNotIn("notes.md", p.diff)
        self.assertNotIn("secret-note", p.diff)
        self.assertEqual(p.withheld, ["notes.md"])
        self.assertEqual([f.path for f in p.reviewable], ["a.ts"])
        self.assertIn("a.ts", p.diff)

    def test_full_text_skips(self):
        diff = (
            mod("ok.py") + deleted("gone.py") + mod("big.py") + mod("nul.py") + mod("bad.py")
        )
        files = {
            "ok.py": b"print(1)\n",
            "gone.py": b"x = 1\n",
            "big.py": b"a" * 200,
            "nul.py": b"a\0b",
            "bad.py": b"\xff\xfe\xfa",
        }
        p, rec = pack_for(diff, files, max_file_bytes=100)
        self.assertEqual(list(p.files), ["ok.py"])
        self.assertEqual(p.files["ok.py"], "print(1)\n")
        self.assertNotIn("gone.py", rec.calls)

    def test_missing_file_is_skipped(self):
        p, _ = pack_for(mod("a.py"), {})
        self.assertEqual(p.files, {})

    def test_rules_from_claude_md(self):
        p, rec = pack_for(mod("a.py"), {"CLAUDE.md": b"rule"})
        self.assertEqual(p.rules, "rule")
        self.assertIn("CLAUDE.md", rec.calls)

    def test_rules_absent_or_undecodable(self):
        p, _ = pack_for(mod("a.py"), {})
        self.assertIsNone(p.rules)
        p, _ = pack_for(mod("a.py"), {"CLAUDE.md": b"\xff\xfe"})
        self.assertIsNone(p.rules)

    def test_budget_drops_largest_first(self):
        diff = mod("small.py") + mod("large.py")
        files = {"small.py": b"s" * 400, "large.py": b"l" * 4000}
        base, _ = pack_for(diff)
        budget = len(base.diff) // 4 + 400 // 4 + 5
        p, _ = pack_for(diff, files, budget=budget)
        self.assertEqual(list(p.files), ["small.py"])
        self.assertFalse(p.too_large)

    def test_budget_drops_rules_before_too_large(self):
        diff = mod("a.py")
        base, _ = pack_for(diff)
        budget = len(base.diff) // 4 + 10
        p, _ = pack_for(diff, {"CLAUDE.md": b"r" * 4000}, budget=budget)
        self.assertIsNone(p.rules)
        self.assertFalse(p.too_large)

    def test_files_dropped_before_rules(self):
        diff = mod("a.py")
        base, _ = pack_for(diff)
        budget = len(base.diff) // 4 + 100
        p, _ = pack_for(diff, {"a.py": b"f" * 4000, "CLAUDE.md": b"r" * 40}, budget=budget)
        self.assertEqual(p.files, {})
        self.assertEqual(p.rules, "r" * 40)

    def test_too_large(self):
        p, _ = pack_for(mod("a.py", "y" * 4000), budget=100)
        self.assertTrue(p.too_large)

    def test_nothing_reviewable(self):
        p, _ = pack_for(mod("a.md") + mod("b.md"))
        self.assertEqual(p.reviewable, [])
        self.assertEqual(p.diff, "")
        self.assertEqual(p.withheld, ["a.md", "b.md"])
        self.assertFalse(p.too_large)

    def test_neighbors_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            pack_for(mod("a.py"), neighbors=1)

    def test_deny_globs_and_secret_names(self):
        p, _ = pack_for(
            mod("agent/template/x.py") + mod("src/creds_secret.py") + mod("ok.py"),
            deny=["agent/template/**"],
        )
        self.assertEqual(p.withheld, ["agent/template/x.py", "src/creds_secret.py"])
        self.assertEqual([f.path for f in p.reviewable], ["ok.py"])

    def test_binary_withheld(self):
        p, _ = pack_for(BINARY + mod("a.py"))
        self.assertEqual(p.withheld, ["img.py"])
        self.assertEqual([f.path for f in p.reviewable], ["a.py"])
        self.assertNotIn("Binary files", p.diff)

    def test_unparseable_withheld_as_marker(self):
        bad = "diff --git a/x.py b/x.py\nweird header line\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+SECRETBODY\n"
        p, _ = pack_for(bad + bad + mod("a.py"))
        self.assertEqual(p.withheld, [UNPARSEABLE])
        self.assertNotIn("SECRETBODY", p.diff)
        self.assertEqual([f.path for f in p.reviewable], ["a.py"])

    def test_rename_out_of_denied_dir_withheld(self):
        p, rec = pack_for(
            rename("agent/template/a.py", "src/a.py"),
            {"src/a.py": b"content"},
            deny=["agent/template/**"],
        )
        self.assertEqual(p.reviewable, [])
        self.assertEqual(p.diff, "")
        self.assertEqual(p.withheld, ["agent/template/a.py", "src/a.py"])
        self.assertNotIn("src/a.py", rec.calls)

    def test_rename_into_denied_dir_withheld(self):
        p, _ = pack_for(rename("src/a.py", "agent/template/a.py"), deny=["agent/template/**"])
        self.assertEqual(p.reviewable, [])
        self.assertEqual(p.withheld, ["agent/template/a.py", "src/a.py"])

    def test_rename_withheld_for_any_reason_lists_both_paths(self):
        p, _ = pack_for(rename("src/a.py", "notes.md"))
        self.assertEqual(p.withheld, ["notes.md", "src/a.py"])
        p, _ = pack_for(rename("notes.md", "src/a.py"))
        self.assertEqual(p.withheld, ["notes.md", "src/a.py"])

    def test_file_modes_withhold_pure_rename_of_symlink(self):
        diff = ("diff --git a/src/a.ts b/src/b.ts\nsimilarity index 100%\n"
                "rename from src/a.ts\nrename to src/b.ts\n") + mod("ok.py")
        files = {"src/b.ts": b"DENIED", "ok.py": b"x = 1\n"}
        p, rec = pack_for(diff, files, file_modes={"src/b.ts": "120000", "ok.py": "100644"})
        self.assertEqual(p.withheld, ["src/a.ts", "src/b.ts"])
        self.assertEqual([f.path for f in p.reviewable], ["ok.py"])
        self.assertNotIn("src/b.ts", rec.calls)
        self.assertNotIn("DENIED", p.diff)

    def test_file_modes_missing_or_odd_withheld_regular_modes_kept(self):
        diff = mod("exec.sh") + mod("reg.py") + mod("gone.py") + mod("sub.py") + deleted("del.py")
        modes = {"exec.sh": "100755", "reg.py": "100644", "sub.py": "160000"}
        p, rec = pack_for(diff, {k: b"x" for k in ("exec.sh", "reg.py", "gone.py", "sub.py")}, file_modes=modes)
        self.assertEqual(p.withheld, ["gone.py", "sub.py"])
        self.assertEqual(sorted(f.path for f in p.reviewable), ["del.py", "exec.sh", "reg.py"])
        self.assertNotIn("gone.py", rec.calls)
        self.assertNotIn("sub.py", rec.calls)

    def test_file_modes_claude_md_fetched_only_when_regular(self):
        for mode, expect in (("100644", "rule"), ("100755", "rule"), ("120000", None), (None, None)):
            modes = {"a.py": "100644"}
            if mode:
                modes["CLAUDE.md"] = mode
            p, rec = pack_for(mod("a.py"), {"CLAUDE.md": b"rule", "a.py": b"x"}, file_modes=modes)
            self.assertEqual(p.rules, expect, mode)
            self.assertEqual("CLAUDE.md" in rec.calls, expect is not None, mode)

    def test_symlinks_and_submodules_withheld_never_fetched(self):
        from test_diff import SUBMODULE, SYMLINK_INDEX, SYMLINK_MODE_CHANGE, SYMLINK_NEW
        files = {"src/link.ts": b"PERSONAL", "src/b.ts": b"PERSONAL", "src/c.ts": b"PERSONAL",
                 "vendor/sub.ts": b"PERSONAL", "ok.py": b"x = 1\n"}
        p, rec = pack_for(SYMLINK_NEW + SYMLINK_MODE_CHANGE + SYMLINK_INDEX + SUBMODULE + mod("ok.py"), files)
        self.assertEqual(p.withheld, ["src/b.ts", "src/c.ts", "src/link.ts", "vendor/sub.ts"])
        self.assertEqual([f.path for f in p.reviewable], ["ok.py"])
        self.assertEqual(sorted(rec.calls), ["CLAUDE.md", "ok.py"])
        self.assertNotIn("agent/template", p.diff)

    def test_rename_allowed_uses_new_path(self):
        p, rec = pack_for(rename("old.py", "new.py"), {"new.py": b"n", "old.py": b"o"})
        self.assertEqual(list(p.files), ["new.py"])
        self.assertNotIn("old.py", rec.calls)

    def test_preamble_does_not_leak(self):
        raw = "LEAKY PREAMBLE\n" + mod("a.py")
        p, _ = pack_for(raw)
        self.assertNotIn("LEAKY", p.diff)

    def test_fetch_never_called_for_withheld(self):
        diff = (
            mod("a.py") + mod("notes.md") + mod("src/api_secret.py") + mod("x.env")
            + mod("agent/template/t.py") + BINARY + rename("agent/template/o.py", "src/o.py")
            + mod("sub/CLAUDE.md")
        )
        files = {
            p: b"data" for p in
            ["a.py", "notes.md", "src/api_secret.py", "x.env", "agent/template/t.py",
             "img.py", "src/o.py", "sub/CLAUDE.md", "CLAUDE.md"]
        }
        p, rec = pack_for(diff, files, deny=["agent/template/**"])
        self.assertEqual(sorted(rec.calls), ["CLAUDE.md", "a.py"])
        self.assertEqual(list(p.files), ["a.py"])

    def test_withheld_deduped_and_sorted(self):
        p, _ = pack_for(mod("z.md") + mod("a.md") + mod("z.md"))
        self.assertEqual(p.withheld, ["a.md", "z.md"])

    def test_diff_is_concatenated_section_texts(self):
        d = mod("a.py") + mod("b.py")
        p, _ = pack_for(d)
        self.assertEqual(p.diff, d)
        self.assertIsInstance(p, Pack)


if __name__ == "__main__":
    unittest.main()
