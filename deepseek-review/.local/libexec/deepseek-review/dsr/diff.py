"""Unified-diff parser and the egress filter.

This module is the security boundary for personal data. The repos we review
(ausie and others) keep personal data in ordinary-looking files, so only a path
that passes `egress_allowed` may ever leave the Mac. The rule throughout is to
fail closed: anything the parser cannot read with confidence gets the path
`UNPARSEABLE`, which `egress_allowed` always refuses.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import List, Optional, Set, Tuple

CODE_EXTS = frozenset(
    "ts tsx js mjs cjs jsx py sh bash zsh sql go rs rb yml yaml toml".split()
)

# Matched case-insensitively against every path component (this includes the
# basename) and against the full path. `*` matches across "/".
SECRET_GLOBS = (".env*", "*.pem", "*.key", "*.p12", "*secret*", "*credential*")

# Path given to a file whose path could not be read with confidence. It has no
# code extension, so egress_allowed() refuses it.
UNPARSEABLE = "<unparseable>"


@dataclass
class FileDiff:
    path: str
    old_path: Optional[str]
    status: str  # added | modified | deleted | renamed
    binary: bool
    text: str  # the file's whole section, starting at its "diff --git" line
    # New-side line numbers of "+" and context lines (what GitHub accepts with
    # side RIGHT). Empty for deleted, binary and unparseable files.
    new_lines: Set[int] = field(default_factory=set)
    # A symlink (120000) or submodule (160000) on either side. Its "content" is a
    # target path, and fetching the path at the head SHA would return the target
    # file's text, so it is never fetched or sent.
    special: bool = False


# --- globs and the egress filter -------------------------------------------


@lru_cache(maxsize=256)
def _glob_regex(pattern: str, ignore_case: bool):
    out = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            # "**/" at the start or after "/" may match zero directories.
            if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
                out.append("(?:.*/)?")
                i += 3
                continue
            while i < n and pattern[i] == "*":
                i += 1
            out.append(".*")
            continue
        out.append("." if c == "?" else re.escape(c))
        i += 1
    return re.compile("".join(out), re.DOTALL | (re.IGNORECASE if ignore_case else 0))


def glob_match(path: str, pattern: str, ignore_case: bool = False) -> bool:
    """Whole-string glob match. `*` matches across "/"; `**/` at the start of
    the pattern (or after a "/") may match zero directories; `?` is any one
    character; everything else is literal."""
    return _glob_regex(pattern, ignore_case).fullmatch(path) is not None


def egress_allowed(path: str, repo_deny: List[str]) -> bool:
    """True only if this one path may leave the Mac.

    Pure function of the path. Callers must check every path a file touches
    (for a rename, both `path` and `old_path`).

    Allowed means: a normalised repo-relative path whose final extension (of
    the basename, lowercased) is in CODE_EXTS, that matches no SECRET_GLOBS
    (case-insensitive, on the full path and on each path component) and no
    glob in `repo_deny` (case-insensitive, on the full path). A file with no
    extension is not code. `CLAUDE.md` is refused here: the pack adds it
    separately.
    """
    if not path or path == UNPARSEABLE:
        return False
    if path.startswith("/") or "\\" in path or "\n" in path or "\x00" in path:
        return False
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    base = parts[-1]
    dot = base.rfind(".")
    if dot <= 0 or base[dot + 1:].lower() not in CODE_EXTS:
        return False
    for pat in SECRET_GLOBS:
        if glob_match(path, pat, ignore_case=True):
            return False
        if any(glob_match(p, pat, ignore_case=True) for p in parts):
            return False
    for pat in repo_deny or []:
        # gitignore style: "dir", "dir/" and "/dir" all deny everything under dir.
        # A pattern with no "/" in it (and no leading one) matches at any depth.
        core = pat.strip("/")
        if not core.strip():
            return False  # an empty or "/" pattern is a mistake: fail closed
        forms = [core, core + "/**"]
        if not pat.startswith("/") and "/" not in core:
            forms += ["**/" + core, "**/" + core + "/**"]
        if any(glob_match(path, f, ignore_case=True) for f in forms):
            return False
    return True


# --- git path quoting -------------------------------------------------------

_SIMPLE_ESCAPES = {
    "a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34,
}


def _read_quoted(s: str, i: int) -> Tuple[str, int]:
    """Decode a git C-quoted string starting at s[i] == '"'. Returns the text
    and the index after the closing quote. Raises ValueError on anything odd."""
    if i >= len(s) or s[i] != '"':
        raise ValueError("not quoted")
    i += 1
    buf = bytearray()
    n = len(s)
    while i < n:
        c = s[i]
        if c == '"':
            return buf.decode("utf-8"), i + 1  # UnicodeDecodeError is a ValueError
        if c == "\\":
            i += 1
            if i >= n:
                raise ValueError("dangling escape")
            e = s[i]
            if e in "0123":
                digits = s[i:i + 3]
                if len(digits) != 3 or any(d not in "01234567" for d in digits):
                    raise ValueError("bad octal escape")
                buf.append(int(digits, 8))
                i += 3
                continue
            if e in _SIMPLE_ESCAPES:
                buf.append(_SIMPLE_ESCAPES[e])
                i += 1
                continue
            raise ValueError("unknown escape")
        buf.extend(c.encode("utf-8"))
        i += 1
    raise ValueError("unterminated quote")


def _whole_quoted(s: str) -> str:
    text, end = _read_quoted(s, 0)
    if s[end:].strip("\t ") != "":
        raise ValueError("trailing text after quoted path")
    return text


def _strip_prefix(p: str, prefix: str) -> str:
    if not p.startswith(prefix) or len(p) == len(prefix):
        raise ValueError("missing %s prefix" % prefix)
    return p[len(prefix):]


def _header_paths(rest: str) -> Optional[Tuple[str, str]]:
    """Read (old, new) from the text after "diff --git ". None when it cannot
    be done with confidence. Only a/ b/ prefixed forms are accepted."""
    try:
        if rest.startswith('"'):
            a, end = _read_quoted(rest, 0)
            if not rest.startswith(" ", end):
                return None
            tok = rest[end + 1:]
            b = _whole_quoted(tok) if tok.startswith('"') else tok
        elif rest.endswith('"'):
            idx = rest.find(' "')
            if idx < 0:
                return None
            a = rest[:idx]
            b = _whole_quoted(rest[idx + 1:])
        else:
            # Both sides unquoted: a/P b/P with equal P is the only
            # unambiguous reading (P may itself contain spaces).
            n = len(rest)
            if n < 5 or (n - 5) % 2:
                return None
            plen = (n - 5) // 2
            if rest[:2 + plen] != "a/" + rest[2:2 + plen] or rest[2 + plen:] != " b/" + rest[2:2 + plen]:
                return None
            a, b = rest[:2 + plen], rest[3 + plen:]
        return _strip_prefix(a, "a/"), _strip_prefix(b, "b/")
    except ValueError:
        return None


def _marker_path(raw: str, prefix: str) -> Optional[str]:
    """Path from a "---"/"+++" line. None for /dev/null. Raises ValueError."""
    if raw.startswith('"'):
        p = _whole_quoted(raw)
    else:
        p, _, tail = raw.partition("\t")  # git adds a bare tab after paths with spaces
        if tail:
            raise ValueError("text after the tab")
    if p == "/dev/null":
        return None
    return _strip_prefix(p, prefix)


def _plain_or_quoted(raw: str) -> str:
    return _whole_quoted(raw) if raw.startswith('"') else raw


# --- parsing ----------------------------------------------------------------
#
# Every line of a section's `text` must be attributed: a header line we
# understand, a counted hunk line, a "\\ No newline" marker, or a well-formed
# binary-patch line. A section with any line we cannot account for is
# UNPARSEABLE, because `text` is what gets sent and we cannot vouch for it.

_SECTION = re.compile(r"^diff ", re.MULTILINE)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NO_NEWLINE = "\\ No newline at end of file"

# Header lines git may emit, other than the path lines handled separately.
_HEADER_OK = (
    re.compile(r"index [0-9a-f]+\.\.[0-9a-f]+( [0-7]+)?"),
    re.compile(r"(old|new|new file|deleted file) mode [0-7]+"),
    re.compile(r"(dis)?similarity index \d+%"),
    re.compile(r"Binary files .* differ"),
)
# A file mode that makes the "content" something other than the file's own text.
_SPECIAL_MODE = re.compile(
    r"(?:(?:old|new|new file|deleted file) mode |index [0-9a-f]+\.\.[0-9a-f]+ )(?:120000|160000)"
)
_B85 = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!#$%&()*+-;<=>?@^_`{|}~")
_BIN_SIZE = re.compile(r"(literal|delta) \d+")


def _binary_line_ok(ln: str) -> bool:
    """One line of a "GIT binary patch" body: "literal N", "delta N", a blank
    separator, or a base85 data line whose length char matches its payload."""
    if ln == "" or _BIN_SIZE.fullmatch(ln):
        return True
    c = ln[0]
    if "A" <= c <= "Z":
        nbytes = ord(c) - ord("A") + 1
    elif "a" <= c <= "z":
        nbytes = ord(c) - ord("a") + 27
    else:
        return False
    return len(ln) - 1 == ((nbytes + 3) // 4) * 5 and all(ch in _B85 for ch in ln[1:])


def _unique(values: List[str]) -> Optional[str]:
    if not values or any(v != values[0] for v in values):
        raise ValueError("conflicting or missing paths")
    return values[0]


def _unparseable(text: str, binary: bool = False) -> FileDiff:
    return FileDiff(UNPARSEABLE, None, "modified", binary, text, set())


def _parse_section(text: str) -> FileDiff:
    if not text.startswith("diff --git "):
        return _unparseable(text)  # "diff --cc", "diff --combined", anything else
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()  # the final newline, not a blank line
    header_line = lines[0][len("diff --git "):]
    flags = {"new": False, "deleted": False, "binary": False, "patch": False, "special": False}
    minus = plus = None  # path, or None for /dev/null, once seen
    seen = {"minus": False, "plus": False}
    rename_from = rename_to = None
    bad = False

    body_start = len(lines)
    for idx in range(1, len(lines)):
        ln = lines[idx]
        if ln.startswith("@@ "):
            body_start = idx
            break
        if flags["patch"]:
            if not _binary_line_ok(ln):
                bad = True
            continue
        if _SPECIAL_MODE.fullmatch(ln):
            flags["special"] = True
        try:
            if ln.startswith("rename from "):
                bad = bad or rename_from is not None
                rename_from = _plain_or_quoted(ln[len("rename from "):])
            elif ln.startswith("rename to "):
                bad = bad or rename_to is not None
                rename_to = _plain_or_quoted(ln[len("rename to "):])
            elif ln.startswith("--- "):
                bad = bad or seen["minus"]
                minus, seen["minus"] = _marker_path(ln[4:], "a/"), True
            elif ln.startswith("+++ "):
                bad = bad or seen["plus"]
                plus, seen["plus"] = _marker_path(ln[4:], "b/"), True
            elif ln == "GIT binary patch":
                flags["binary"] = flags["patch"] = True
            elif not any(r.fullmatch(ln) for r in _HEADER_OK):
                bad = True  # unknown header line (this includes "copy from/to")
            elif ln.startswith("new file mode "):
                bad = bad or flags["new"]
                flags["new"] = True
            elif ln.startswith("deleted file mode "):
                bad = bad or flags["deleted"]
                flags["deleted"] = True
            elif ln.startswith("Binary files "):
                flags["binary"] = True
        except ValueError:
            bad = True

    path = UNPARSEABLE
    old_path: Optional[str] = None
    status = "modified"
    try:
        if bad:
            raise ValueError("unreadable or repeated header line")
        if flags["binary"] and body_start < len(lines):
            raise ValueError("binary file with a text hunk")
        renamed = rename_from is not None or rename_to is not None
        header = None if renamed else _header_paths(header_line)
        if renamed:
            if rename_from is None or rename_to is None:
                raise ValueError("half a rename")
            status = "renamed"
            olds = [rename_from] + ([minus] if minus else [])
            news = [rename_to] + ([plus] if plus else [])
            old_path, path = _unique(olds), _unique(news)
        else:
            deleted = flags["deleted"] or (seen["plus"] and plus is None)
            added = flags["new"] or (seen["minus"] and minus is None)
            if deleted and added:
                raise ValueError("both new and deleted")
            olds = ([minus] if minus else []) + ([header[0]] if header else [])
            news = ([plus] if plus else []) + ([header[1]] if header else [])
            if deleted:
                if plus or (header and header[0] != header[1]):
                    raise ValueError("deleted file with a new side")
                status, path = "deleted", _unique(olds)
            elif added:
                if minus or (header and header[0] != header[1]):
                    raise ValueError("added file with an old side")
                status, path = "added", _unique(news)
            else:
                path = _unique(olds + news)
        new_lines = _new_lines(lines, body_start)
        if new_lines is None:
            raise ValueError("hunk lines not accounted for")
    except ValueError:
        return _unparseable(text, flags["binary"])

    if status == "deleted":
        new_lines = set()  # never a commentable line on a deleted file
    return FileDiff(path, old_path, status, flags["binary"], text, new_lines, flags["special"])


def _new_lines(lines: List[str], start: int) -> Optional[Set[int]]:
    """New-side line numbers of "+" and context lines, or None if any line
    from `start` on is not consumed by a counted hunk (or a no-newline marker)."""
    out: Set[int] = set()
    old_left = new_left = 0
    new_no = 0
    for ln in lines[start:]:
        if ln == _NO_NEWLINE:
            continue
        if old_left <= 0 and new_left <= 0:
            m = _HUNK.match(ln)
            if not m:
                return None  # text outside any hunk
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            new_no = int(m.group(3))
            continue
        tag = ln[:1]
        if tag == "+" and new_left > 0:
            out.add(new_no)
            new_no += 1
            new_left -= 1
        elif tag == "-" and old_left > 0:
            old_left -= 1
        elif (tag == " " or ln == "") and old_left > 0 and new_left > 0:
            out.add(new_no)
            new_no += 1
            old_left -= 1
            new_left -= 1
        else:
            return None  # malformed hunk line or count overrun
    if old_left > 0 or new_left > 0:
        return None  # truncated hunk
    return out


def parse_diff(text: str) -> List[FileDiff]:
    """Split a unified diff into per-file sections and read each one."""
    starts = [m.start() for m in _SECTION.finditer(text)]
    starts.append(len(text))
    return [_parse_section(text[a:b]) for a, b in zip(starts, starts[1:])]
