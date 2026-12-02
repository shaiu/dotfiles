from __future__ import annotations

import unittest
from pathlib import Path

from dsr.diff import UNPARSEABLE, egress_allowed, glob_match, parse_diff

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return parse_diff((FIXTURES / name).read_text(encoding="utf-8"))


def by_path(files):
    return {f.path: f for f in files}


class ParseDiffTest(unittest.TestCase):
    def test_basic_new_lines(self):
        files = load("basic.diff")
        self.assertEqual(len(files), 1)
        f = files[0]
        self.assertEqual(f.path, "src/a.ts")
        self.assertIsNone(f.old_path)
        self.assertEqual(f.status, "modified")
        self.assertFalse(f.binary)
        self.assertEqual(f.new_lines, {1, 2, 3, 4, 5, 11, 12})
        self.assertTrue(f.text.startswith("diff --git a/src/a.ts b/src/a.ts\n"))

    def test_odd_statuses(self):
        files = by_path(load("odd.diff"))
        self.assertEqual(len(files), 5)
        png = files["img/logo.png"]
        self.assertTrue(png.binary)
        self.assertEqual(png.new_lines, set())
        self.assertEqual(png.status, "added")
        ren = files["src/new.ts"]
        self.assertEqual(ren.status, "renamed")
        self.assertEqual(ren.old_path, "src/old.ts")
        self.assertEqual(ren.new_lines, set())
        gone = files["tools/gone.py"]
        self.assertEqual(gone.status, "deleted")
        self.assertEqual(gone.new_lines, set())
        spaced = files["src/my file.py"]
        self.assertEqual(spaced.status, "modified")
        self.assertEqual(spaced.new_lines, {1, 2})

    def test_no_newline_marker_not_counted(self):
        tail = by_path(load("odd.diff"))["src/tail.js"]
        self.assertEqual(tail.new_lines, {1, 2, 3})

    def test_sections_partition_the_input(self):
        raw = (FIXTURES / "odd.diff").read_text(encoding="utf-8")
        self.assertEqual("".join(f.text for f in parse_diff(raw)), raw)

    def test_added_file_all_lines(self):
        raw = (
            "diff --git a/n.sh b/n.sh\nnew file mode 100644\nindex 0000000..1111111\n"
            "--- /dev/null\n+++ b/n.sh\n@@ -0,0 +1,3 @@\n+a\n+b\n+c\n"
        )
        (f,) = parse_diff(raw)
        self.assertEqual((f.path, f.status, f.new_lines), ("n.sh", "added", {1, 2, 3}))

    def test_rename_with_edits_is_renamed_with_lines(self):
        raw = (
            "diff --git a/src/old.ts b/src/new.ts\nsimilarity index 80%\n"
            "rename from src/old.ts\nrename to src/new.ts\nindex 111..222 100644\n"
            "--- a/src/old.ts\n+++ b/src/new.ts\n@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
        )
        (f,) = parse_diff(raw)
        self.assertEqual(f.status, "renamed")
        self.assertEqual(f.path, "src/new.ts")
        self.assertEqual(f.old_path, "src/old.ts")
        self.assertEqual(f.new_lines, {1, 2, 3})

    def test_quoted_non_ascii_path(self):
        raw = (
            'diff --git "a/src/\\327\\251.ts" "b/src/\\327\\251.ts"\nindex 111..222 100644\n'
            '--- "a/src/\\327\\251.ts"\n+++ "b/src/\\327\\251.ts"\n@@ -1 +1,2 @@\n x\n+y\n'
        )
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, "src/ש.ts")
        self.assertEqual(f.new_lines, {1, 2})

    def test_quoted_path_header_only(self):
        raw = 'diff --git "a/src/\\327\\251.ts" "b/src/\\327\\251.ts"\nold mode 100644\nnew mode 100755\n'
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, "src/ש.ts")
        self.assertEqual(f.status, "modified")

    def test_octal_escape_cannot_hide_a_secret_name(self):
        # \162 is "r": the real name is src/secret.ts, which must be withheld.
        raw = (
            'diff --git "a/src/sec\\162et.ts" "b/src/sec\\162et.ts"\n'
            '--- "a/src/sec\\162et.ts"\n+++ "b/src/sec\\162et.ts"\n@@ -1 +1 @@\n-a\n+b\n'
        )
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, "src/secret.ts")
        self.assertFalse(egress_allowed(f.path, []))

    def test_quoted_rename_paths(self):
        raw = (
            'diff --git "a/s/\\327\\251.ts" "b/s/\\327\\252.ts"\nsimilarity index 100%\n'
            'rename from "s/\\327\\251.ts"\nrename to "s/\\327\\252.ts"\n'
        )
        (f,) = parse_diff(raw)
        self.assertEqual((f.old_path, f.path), ("s/ש.ts", "s/ת.ts"))

    def test_trailing_tab_on_path_lines_is_dropped(self):
        raw = "diff --git a/s/a b.py b/s/a b.py\n--- a/s/a b.py\t\n+++ b/s/a b.py\t\n@@ -1 +1 @@\n-a\n+b\n"
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, "s/a b.py")

    def test_hunk_body_lines_that_look_like_headers_are_content(self):
        # Deleted content "-- a/x.pem" renders as "--- a/x.pem"; added "++ b/y.pem" as "+++ b/y.pem".
        raw = (
            "diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/src/a.ts\n"
            "@@ -1,2 +1,2 @@\n--- a/x.pem\n+++ b/y.pem\n ctx\n"
        )
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, "src/a.ts")
        self.assertEqual(f.new_lines, {1, 2})

    def test_unreadable_path_fails_closed(self):
        # Copy-style header with no ---/+++ and differing sides: cannot be read with confidence.
        raw = "diff --git a/src/a.ts b/src/b.ts\nsimilarity index 100%\ncopy from src/a.ts\ncopy to src/b.ts\n"
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, UNPARSEABLE)
        self.assertFalse(egress_allowed(f.path, []))

    def test_conflicting_path_sources_fail_closed(self):
        raw = (
            "diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/notes/other.pem\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        )
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, UNPARSEABLE)
        self.assertEqual(f.new_lines, set())

    def test_invalid_utf8_escape_fails_closed(self):
        raw = 'diff --git "a/s/\\377.ts" "b/s/\\377.ts"\nold mode 100644\nnew mode 100755\n'
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, UNPARSEABLE)

    def test_deleted_file_never_yields_lines(self):
        raw = (
            "diff --git a/a.py b/a.py\ndeleted file mode 100644\n--- a/a.py\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-x\n-y\n"
        )
        (f,) = parse_diff(raw)
        self.assertEqual((f.status, f.path, f.new_lines), ("deleted", "a.py", set()))

    def test_empty_and_garbage_input(self):
        self.assertEqual(parse_diff(""), [])
        self.assertEqual(parse_diff("not a diff\n"), [])


HEAD = "diff --git a/src/a.ts b/src/a.ts\nindex 111..222 100644\n--- a/src/a.ts\n+++ b/src/a.ts\n"


class UnattributedContentTest(unittest.TestCase):
    """Every line of FileDiff.text is what gets sent, so a section with a line
    the parser did not read must come out UNPARSEABLE."""

    def only(self, raw):
        (f,) = parse_diff(raw)
        self.assertEqual(f.path, UNPARSEABLE, raw)
        self.assertEqual(f.new_lines, set())
        self.assertFalse(egress_allowed(f.path, []))
        return f

    def test_baseline_head_parses(self):
        (f,) = parse_diff(HEAD + "@@ -1 +1 @@\n-a\n+b\n")
        self.assertEqual((f.path, f.new_lines), ("src/a.ts", {1}))

    def test_foreign_diff_cc_block_is_split_out_not_absorbed(self):
        raw = (
            HEAD + "@@ -1 +1 @@\n-a\n+b\n"
            "diff --cc data/people.json\nindex 1,2..3\n--- a/data/people.json\n+++ b/data/people.json\n"
            "@@@ -1 -1 +1 @@@\n PERSONAL\n"
        )
        first, second = parse_diff(raw)
        self.assertEqual(first.path, "src/a.ts")
        self.assertNotIn("people.json", first.text)
        self.assertEqual(second.path, UNPARSEABLE)
        self.assertTrue(second.text.startswith("diff --cc "))

    def test_diff_combined_alone(self):
        self.only("diff --combined src/a.ts\n@@@ -1 -1 +1 @@@\n x\n")

    def test_extra_line_beyond_hunk_counts(self):
        self.only(HEAD + "@@ -1 +1 @@\n-a\n+b\n+PERSONAL more\n")

    def test_stray_text_between_hunks(self):
        self.only(HEAD + "@@ -1 +1 @@\n-a\n+b\nPERSONAL stray\n@@ -5 +5 @@\n-c\n+d\n")

    def test_stray_text_after_last_hunk(self):
        self.only(HEAD + "@@ -1 +1 @@\n-a\n+b\n\nPERSONAL\n")

    def test_malformed_hunk_line(self):
        self.only(HEAD + "@@ -1,2 +1,2 @@\n x\nPERSONAL no tag\n")

    def test_truncated_hunk(self):
        self.only(HEAD + "@@ -1,3 +1,3 @@\n x\n y\n")

    def test_count_overrun_of_one_side(self):
        self.only(HEAD + "@@ -1,2 +1,1 @@\n-a\n-b\n+c\n+d\n")

    def test_no_newline_marker_with_foreign_text(self):
        self.only(HEAD + "@@ -1 +1 @@\n-a\n+b\n\\ PERSONAL text\n")

    def test_unknown_header_line(self):
        self.only(
            "diff --git a/src/a.ts b/src/a.ts\nPERSONAL junk\n--- a/src/a.ts\n+++ b/src/a.ts\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        )

    def test_blank_line_in_header_region(self):
        self.only("diff --git a/src/a.ts b/src/a.ts\n\n--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1 +1 @@\n-a\n+b\n")

    def test_header_line_with_trailing_text(self):
        self.only("diff --git a/src/a.ts b/src/a.ts\nindex 111..222 100644 PERSONAL\n--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1 +1 @@\n-a\n+b\n")

    def test_text_after_tab_on_path_line(self):
        self.only("diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\tPERSONAL\n+++ b/src/a.ts\n@@ -1 +1 @@\n-a\n+b\n")

    def test_repeated_minus_line(self):
        self.only(
            "diff --git a/src/a.ts b/src/a.ts\n--- a/notes.md\n--- a/src/a.ts\n+++ b/src/a.ts\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        )

    def test_repeated_plus_line(self):
        self.only(
            "diff --git a/src/a.ts b/src/a.ts\n--- a/src/a.ts\n+++ b/notes.md\n+++ b/src/a.ts\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        )

    def test_repeated_rename_line(self):
        self.only(
            "diff --git a/x.ts b/y.ts\nrename from notes.md\nrename from x.ts\nrename to y.ts\n"
        )

    def test_repeated_mode_lines(self):
        self.only("diff --git a/a.ts b/a.ts\nnew file mode 100644\nnew file mode 100644\n--- /dev/null\n+++ b/a.ts\n@@ -0,0 +1 @@\n+x\n")

    def test_copy_lines_are_not_trusted(self):
        self.only("diff --git a/src/a.ts b/src/a.ts\ncopy from PERSONAL text\ncopy to src/a.ts\n")

    def test_binary_patch_fixture_parses(self):
        (f,) = load("binary_patch.diff")
        self.assertEqual((f.path, f.status, f.binary, f.new_lines), ("b.bin", "added", True, set()))

    def test_binary_patch_with_injected_line(self):
        raw = (FIXTURES / "binary_patch.diff").read_text(encoding="utf-8")
        self.only(raw + "PERSONAL name and phone\n")
        lines = raw.split("\n")
        lines.insert(5, "PERSONAL name and phone")
        self.only("\n".join(lines))

    def test_binary_patch_wrong_length_char(self):
        raw = (FIXTURES / "binary_patch.diff").read_text(encoding="utf-8")
        lines = raw.split("\n")
        lines[5] = "A" + lines[5][1:]
        self.only("\n".join(lines))

    def test_binary_marker_with_a_text_hunk(self):
        self.only(
            "diff --git a/src/a.ts b/src/a.ts\nBinary files a/src/a.ts and b/src/a.ts differ\n"
            "@@ -1 +1 @@\n-a\n+PERSONAL\n"
        )


SYMLINK_NEW = (
    "diff --git a/src/link.ts b/src/link.ts\nnew file mode 120000\nindex 0000000..1111111\n"
    "--- /dev/null\n+++ b/src/link.ts\n@@ -0,0 +1 @@\n+../agent/template/user-profile.md\n"
    "\\ No newline at end of file\n"
)
SYMLINK_MODE_CHANGE = (
    "diff --git a/src/b.ts b/src/b.ts\nold mode 100644\nnew mode 120000\n"
    "index 1111111..2222222\n--- a/src/b.ts\n+++ b/src/b.ts\n@@ -1 +1 @@\n-x\n+../secret/x.md\n"
    "\\ No newline at end of file\n"
)
SYMLINK_INDEX = (
    "diff --git a/src/c.ts b/src/c.ts\nindex 1111111..2222222 120000\n"
    "--- a/src/c.ts\n+++ b/src/c.ts\n@@ -1 +1 @@\n-x\n+../secret/x.md\n"
)
SYMLINK_DELETED = (
    "diff --git a/src/d.ts b/src/d.ts\ndeleted file mode 120000\nindex 1111111..0000000\n"
    "--- a/src/d.ts\n+++ /dev/null\n@@ -1 +0,0 @@\n-../x.md\n"
)
SUBMODULE = (
    "diff --git a/vendor/sub.ts b/vendor/sub.ts\nnew file mode 160000\nindex 0000000..1111111\n"
    "--- /dev/null\n+++ b/vendor/sub.ts\n@@ -0,0 +1 @@\n+Subproject commit 1111111111111111111111111111111111111111\n"
)


class SpecialModeTest(unittest.TestCase):
    def test_symlink_and_submodule_sections_are_special(self):
        for raw, path in (
            (SYMLINK_NEW, "src/link.ts"),
            (SYMLINK_MODE_CHANGE, "src/b.ts"),
            (SYMLINK_INDEX, "src/c.ts"),
            (SYMLINK_DELETED, "src/d.ts"),
            (SUBMODULE, "vendor/sub.ts"),
        ):
            (f,) = parse_diff(raw)
            self.assertEqual(f.path, path)
            self.assertTrue(f.special, path)

    def test_regular_files_are_not_special(self):
        (f,) = parse_diff(HEAD + "@@ -1 +1 @@\n-a\n+b\n")
        self.assertFalse(f.special)
        (f,) = parse_diff("diff --git a/a.ts b/a.ts\nnew file mode 100755\nindex 0000000..1111111\n--- /dev/null\n+++ b/a.ts\n@@ -0,0 +1 @@\n+x\n")
        self.assertFalse(f.special)

    def test_constructor_stays_backward_compatible(self):
        from dsr.diff import FileDiff
        self.assertFalse(FileDiff("a.ts", None, "modified", False, "t").special)


class GlobTest(unittest.TestCase):
    def test_star_crosses_slash(self):
        self.assertTrue(glob_match("a/b/c.ts", "a/*"))
        self.assertTrue(glob_match("a/b/c.ts", "*.ts"))

    def test_leading_double_star_matches_zero_dirs(self):
        self.assertTrue(glob_match("x/a.ts", "**/x/*"))
        self.assertTrue(glob_match("x/a.ts", "**/x/**"))
        self.assertTrue(glob_match("p/q/x/a.ts", "**/x/**"))

    def test_anchored_and_literal(self):
        self.assertFalse(glob_match("zagent/template/a.ts", "agent/template/**"))
        self.assertTrue(glob_match("a.b", "a.b"))
        self.assertFalse(glob_match("axb", "a.b"))
        self.assertFalse(glob_match("a[1].ts", "a1.ts"))
        self.assertTrue(glob_match("a[1].ts", "a[1].ts"))

    def test_case_flag(self):
        self.assertFalse(glob_match("A.TS", "*.ts"))
        self.assertTrue(glob_match("A.TS", "*.ts", ignore_case=True))


class EgressTest(unittest.TestCase):
    def test_egress_code_only(self):
        self.assertTrue(egress_allowed("src/a.ts", []))
        for p in ("README.md", "data.json", "x.jsonl", "t.csv", "Makefile", "CLAUDE.md"):
            self.assertFalse(egress_allowed(p, []), p)

    def test_extension_is_final_and_case_insensitive(self):
        self.assertTrue(egress_allowed("src/A.TS", []))
        self.assertFalse(egress_allowed("src/a.ts.json", []))
        self.assertFalse(egress_allowed("src/a.ts.bak", []))
        self.assertFalse(egress_allowed("src/ts", []))
        self.assertFalse(egress_allowed("src/.ts", []))

    def test_egress_secrets(self):
        self.assertFalse(egress_allowed(".env.local.ts", []))
        self.assertFalse(egress_allowed("src/secrets/store.ts", []))
        self.assertFalse(egress_allowed("keys/server.pem", []))
        self.assertFalse(egress_allowed("lib/Credentials.py", []))
        self.assertFalse(egress_allowed("config/.ENV.sh", []))
        self.assertFalse(egress_allowed("config/.env/loader.ts", []))
        self.assertFalse(egress_allowed("src/my_SECRET.py", []))
        self.assertTrue(egress_allowed("src/secure.py", []))

    def test_egress_repo_deny(self):
        deny = ["agent/template/**", "**/test-fixtures/**"]
        self.assertFalse(egress_allowed("agent/template/ausie/x.ts", deny))
        self.assertFalse(egress_allowed("test-fixtures/a.ts", deny))
        self.assertFalse(egress_allowed("agent/hooks/test-fixtures/b.mjs", deny))
        self.assertTrue(egress_allowed("agent/hooks/run.mjs", deny))

    def test_gitignore_style_deny_globs_fail_closed(self):
        for pat in ("agent/template", "agent/template/", "/agent/template", "/agent/template/", "agent/template/**"):
            self.assertFalse(egress_allowed("agent/template/x.ts", [pat]), pat)
            self.assertFalse(egress_allowed("agent/template/sub/y.py", [pat]), pat)
            self.assertTrue(egress_allowed("agent/templates/x.ts", [pat]), pat)
            self.assertTrue(egress_allowed("agent/other.ts", [pat]), pat)

    def test_slashless_deny_globs_match_at_any_depth(self):
        for pat in ("template", "template/"):
            self.assertFalse(egress_allowed("agent/template/x.ts", [pat]), pat)
            self.assertFalse(egress_allowed("template/x.ts", [pat]), pat)
            self.assertFalse(egress_allowed("a/b/template/c/x.ts", [pat]), pat)
            self.assertTrue(egress_allowed("agent/templates/x.ts", [pat]), pat)
        self.assertFalse(egress_allowed("a/b/fixtures.ts", ["fixtures.ts"]))
        # a leading slash anchors at the root, so it does not get the any-depth forms
        self.assertFalse(egress_allowed("template/x.ts", ["/template"]))
        self.assertTrue(egress_allowed("agent/template/x.ts", ["/template"]))
        # a slash inside the pattern anchors it too
        self.assertTrue(egress_allowed("x/agent/template/a.ts", ["agent/template"]))

    def test_degenerate_deny_pattern_denies_everything(self):
        for pat in ("", "/", "//"):
            self.assertFalse(egress_allowed("src/a.ts", [pat]), repr(pat))

    def test_repo_deny_is_case_insensitive(self):
        self.assertFalse(egress_allowed("Agent/Template/x.ts", ["agent/template/**"]))

    def test_non_normalised_paths_fail_closed(self):
        for p in ("", "/src/a.ts", "./src/a.ts", "src/../a.ts", "src//a.ts", UNPARSEABLE, "a\\b.ts", "a\n.ts"):
            self.assertFalse(egress_allowed(p, []), repr(p))


if __name__ == "__main__":
    unittest.main()
