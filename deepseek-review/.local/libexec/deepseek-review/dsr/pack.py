"""The context pack: the only thing that leaves the Mac for the model.

This is where the egress filter from `dsr.diff` is enforced. A section is
reviewable only if its path (and, for a rename, its old path) passes
`egress_allowed`, it is not binary, not a symlink or submodule, and the parser could read it. Everything
else is withheld: it is not in `diff`, not fetched, and only its path is listed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Mapping, Optional

from .diff import UNPARSEABLE, FileDiff, egress_allowed

RULES_PATH = "CLAUDE.md"  # repo root only; never a nested CLAUDE.md
REGULAR_MODES = ("100644", "100755")  # anything else (symlink, submodule) is not the file's own text


@dataclass
class Pack:
    diff: str
    files: Dict[str, str] = field(default_factory=dict)
    rules: Optional[str] = None
    withheld: List[str] = field(default_factory=list)
    reviewable: List[FileDiff] = field(default_factory=list)
    too_large: bool = False


def _tokens(*parts: str) -> int:
    return sum(len(p) for p in parts) // 4


def _decode(data: Optional[bytes], max_bytes: Optional[int]) -> Optional[str]:
    """Text of a fetched file, or None if absent, too big, binary or not UTF-8."""
    if data is None:
        return None
    if max_bytes is not None and len(data) > max_bytes:
        return None
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def build_pack(
    file_diffs: List[FileDiff],
    fetch: Callable[[str], Optional[bytes]],
    repo_deny: List[str],
    budget_tokens: int,
    neighbors: int = 0,
    max_file_bytes: int = 100_000,
    file_modes: Optional[Mapping[str, str]] = None,
) -> Pack:
    """Build the pack for one PR.

    `fetch(path)` returns the file at the head SHA, or None. It is never called
    for a withheld path. Budget (tokens = chars // 4 over diff + rules +
    files): drop full texts largest first, then the rules; if the diff alone
    still exceeds the budget, `too_large` is set.

    `file_modes` is `{path: git mode}` of the head tree. When given, a changed
    file (other than a deleted one) whose mode is missing or not a regular file
    is withheld, because a diff header cannot show a pure rename of a symlink and
    fetching a symlink returns its target's text. Root CLAUDE.md is fetched only
    when it is a regular file. `None` skips this check (unit tests).
    """
    if neighbors != 0:
        raise NotImplementedError("neighbors > 0 is not implemented")

    reviewable: List[FileDiff] = []
    withheld = set()
    for fd in file_diffs:
        if fd.path == UNPARSEABLE:
            withheld.add(UNPARSEABLE)
            continue
        kind_ok = (
            file_modes is None
            or fd.status == "deleted"
            or file_modes.get(fd.path) in REGULAR_MODES
        )
        path_ok = egress_allowed(fd.path, repo_deny)
        old_ok = fd.old_path is None or egress_allowed(fd.old_path, repo_deny)
        if fd.binary or fd.special or not kind_ok or not path_ok or not old_ok:
            withheld.add(fd.path)
            if fd.old_path is not None:
                withheld.add(fd.old_path)  # a withheld rename lists both of its paths
            continue
        reviewable.append(fd)

    diff = "".join(fd.text for fd in reviewable)
    pack = Pack(diff="", withheld=sorted(withheld), reviewable=reviewable)

    if not reviewable:
        return pack
    if _tokens(diff) > budget_tokens:
        pack.diff = diff
        pack.too_large = True
        return pack

    files: Dict[str, str] = {}
    for fd in reviewable:
        if fd.status == "deleted" or fd.path in files:
            continue
        text = _decode(fetch(fd.path), max_file_bytes)
        if text is not None:
            files[fd.path] = text
    rules = None
    if file_modes is None or file_modes.get(RULES_PATH) in REGULAR_MODES:
        rules = _decode(fetch(RULES_PATH), None)

    # Largest first; path breaks ties so the result is deterministic.
    for path in sorted(files, key=lambda p: (-len(files[p]), p)):
        if _tokens(diff, rules or "", *files.values()) <= budget_tokens:
            break
        del files[path]
    if rules is not None and _tokens(diff, rules, *files.values()) > budget_tokens:
        rules = None

    pack.diff = diff
    pack.files = files
    pack.rules = rules
    return pack
