"""Placing findings (inline / off-diff / minor) and rendering them for GitHub.

Everything the model wrote ends up on GitHub, where `@name` notifies a real
user. Model text is therefore neutralised before it is rendered, and paths
(which come from the diff, i.e. from the repo) are cleaned so that they cannot
break out of the code span or line they are shown in.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Optional, Tuple

from .config import is_must_fix
from .diff import FileDiff
from .model import Finding

TITLE_MAX = 200
BODY_MAX = 1500
DETAIL_MAX = 500
LIST_MAX = 50  # withheld paths shown in a check summary

KINDS = ("review", "round_cap", "nothing_reviewable", "too_large", "failed")

_ZWSP = "​"
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f  ]")
_WS_RUN = re.compile(r"\s+")

_DEFAULT_REASON = {
    "round_cap": "Round cap reached, not reviewed.",
    "nothing_reviewable": "Nothing in this change could be sent for review.",
    "too_large": "The diff is too large to review.",
    "failed": "The review could not be completed.",
}
_TITLES = {
    "round_cap": "Round cap reached, not reviewed",
    "nothing_reviewable": "Nothing reviewable",
    "too_large": "Too large to review",
    "failed": "Review failed",
}


def marker(kind: str) -> str:
    """Hidden line in every check summary; lets later ticks count real reviews."""
    return "<!-- deepseek-review:kind=%s -->" % kind


def _cap(text: str, limit: int) -> str:
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _no_mentions(text: str) -> str:
    """A zero-width space after `@` stops GitHub from notifying anyone."""
    return str(text).replace("@", "@" + _ZWSP)


def _one_line(text: str) -> str:
    return _WS_RUN.sub(" ", _CONTROL.sub(" ", str(text))).strip()


def _path(path: str) -> str:
    """A path safe to put inside a markdown code span on a single line."""
    return _cap(_CONTROL.sub("?", str(path)).replace("`", "'"), 300)


def _code(text: str) -> str:
    return "`%s`" % _path(text)


@dataclass
class Placed:
    inline: List[Finding] = field(default_factory=list)
    off_diff: List[Finding] = field(default_factory=list)
    minor: List[Finding] = field(default_factory=list)

    @property
    def must_fix_count(self) -> int:
        return len(self.inline) + len(self.off_diff)


def place(findings: List[Finding], reviewable: Dict[str, FileDiff], bar: str) -> Placed:
    placed = Placed()
    for f in findings:
        fd = reviewable.get(f.file)
        if fd is None:
            continue
        f = replace(f, title=_cap(f.title, TITLE_MAX), body=_cap(f.body, BODY_MAX))
        try:
            must = is_must_fix(f.severity, bar)
        except ValueError:
            must = False
        if not must:
            placed.minor.append(f)
        elif f.line in fd.new_lines:
            placed.inline.append(f)
        else:
            placed.off_diff.append(f)
    return placed


def inline_comment(f: Finding) -> dict:
    title = _no_mentions(_one_line(f.title))
    return {
        "path": f.file,
        "line": f.line,
        "side": "RIGHT",
        "body": "**[%s] %s**\n\n%s" % (_one_line(f.severity), title, _no_mentions(f.body)),
    }


def review_body(placed: Placed, sha: str) -> str:
    n = placed.must_fix_count
    noun = "finding" if n == 1 else "findings"
    text = (
        "DeepSeek second-opinion review of `%s`: %d must-fix %s, inline below. "
        "For each one, either fix it and reply inline \"Fixed in `<sha>`\", or reply "
        "inline with one line on why not. Minor notes are in the `deepseek-review` "
        "check; they need no action or reply." % (_path(sha)[:7], n, noun)
    )
    if placed.off_diff:
        lines = [
            "",
            "",
            "These could not be attached to a changed line:",
            "",
            "These have no inline thread: reply to the ones listed here in a PR comment.",
            "",
        ]
        for f in placed.off_diff:
            lines.append(
                "- %s — [%s] %s: %s"
                % (
                    _code("%s:%s" % (f.file, f.line)),
                    _one_line(f.severity),
                    _no_mentions(_one_line(f.title)),
                    _no_mentions(f.body),
                )
            )
        text += "\n".join(lines)
    return text


def _cost_text(cost: Optional[float]) -> str:
    if cost is None:
        return "unknown"
    return "$%.4f" % cost


def check_summary(
    kind: str,
    *,
    placed: Optional[Placed] = None,
    model: Optional[str] = None,
    cost: Optional[float] = None,
    withheld: Iterable[str] = (),
    reason: Optional[str] = None,
    detail: Optional[str] = None,
) -> Tuple[str, str]:
    """Return (title, summary) for the `deepseek-review` check run."""
    if kind not in KINDS:
        raise ValueError("unknown check kind: %r" % (kind,))
    if kind != "review":
        text = _no_mentions(_one_line(reason)) if reason else _DEFAULT_REASON[kind]
        if kind == "failed" and detail:
            text += "\n\nDetail: " + _no_mentions(_cap(_one_line(detail), DETAIL_MAX))
        return _TITLES[kind], text + "\n\n" + marker(kind)

    placed = placed if placed is not None else Placed()
    title = "%d must-fix, %d minor" % (placed.must_fix_count, len(placed.minor))
    lines = [
        "Model: %s" % (_no_mentions(_one_line(model)) if model else "unknown"),
        "Cost: %s" % _cost_text(cost),
        "Must-fix: %d (%d inline, %d in the review body)"
        % (placed.must_fix_count, len(placed.inline), len(placed.off_diff)),
        "Minor: %d" % len(placed.minor),
    ]
    if placed.minor:
        lines += ["", "Minor findings:", ""]
        for f in placed.minor:
            lines.append(
                "- %s [%s] %s"
                % (
                    _code("%s:%s" % (f.file, f.line)),
                    _one_line(f.severity),
                    _no_mentions(_one_line(f.title)),
                )
            )
    paths = list(withheld)
    if paths:
        lines += ["", "Withheld from the model (%d):" % len(paths), ""]
        lines += ["- " + _code(p) for p in paths[:LIST_MAX]]
        if len(paths) > LIST_MAX:
            lines.append("- … and %d more" % (len(paths) - LIST_MAX))
    lines += ["", marker(kind)]
    return title, "\n".join(lines)
