"""Placing findings (inline / off-diff / minor) and rendering them for GitHub.

Everything the model wrote ends up on GitHub, and the model reads untrusted
code, so its text can be steered by a prompt-injected diff. Model text is
therefore defanged before it is rendered (`_defang`): `@name` would notify a
real user, `![x](url)` / `<img src=...>` would make GitHub's image proxy fetch
a URL that may carry code the diff told the model to embed, and `owner/repo#12`
would cross-reference other repos. A zero-width space breaks each of these
without changing what a reader sees. Paths (which come from the diff, i.e. from
the repo) are cleaned so that they cannot break out of the code span or line
they are shown in. Our own markers and fixed text are never passed through the
defanger.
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


_DEFANG = re.compile(
    r"\](?=[(\[:])"          # inline link/image, reference link/image, link definition
    r"|<(?=[A-Za-z/!])"       # raw HTML tag, closing tag, comment
    r"|#(?=[0-9])"            # #12 and owner/repo#12 cross-references
    r"|@(?!%s)" % _ZWSP       # mentions (the lookahead keeps this idempotent)
)


def _defang(text: str) -> str:
    """Model text made inert on GitHub: no mention, link, image, HTML or cross-reference.

    A zero-width space is inserted after the trigger character, so the text
    reads the same but no longer parses as markup. Applying it twice is a no-op.
    """
    return _DEFANG.sub(lambda m: m.group(0) + _ZWSP, str(text))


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
    title = _defang(_one_line(f.title))
    return {
        "path": f.file,
        "line": f.line,
        "side": "RIGHT",
        "body": "**[%s] %s**\n\n%s" % (_one_line(f.severity), title, _defang(f.body)),
    }


_MINOR_NOTE = (
    "Minor notes are in the `deepseek-review` check; they need no action or reply."
)
_REPLY_NOTE = (
    "For each one, either fix it and reply inline \"Fixed in `<sha>`\", or reply "
    "inline with one line on why not. "
)
# Same sentence for the mixed shape, where "each one" must not cover the listed findings.
_REPLY_NOTE_MIXED = _REPLY_NOTE.replace("For each one,", "For each inline one,")
_OFF_DIFF_INTRO = (
    "Not on a changed line, so these have no inline thread. "
    "For each, either fix it or say why not, in one PR comment:"
)


def review_body(placed: Placed, sha: str) -> str:
    """The review's top-level text (spec §5).

    The header must be true for the shape of this review: findings with an inline
    thread (the spec sentence tells the author to reply there), findings listed
    only here (no thread to reply to, so the list says where to answer), or both.
    A 422 fold puts every finding in `off_diff`, which is the second shape.
    """
    n, n_off = placed.must_fix_count, len(placed.off_diff)
    noun = "finding" if n == 1 else "findings"
    head = "DeepSeek second-opinion review of `%s`: %d must-fix %s" % (_path(sha)[:7], n, noun)
    if not n_off:
        text = "%s, inline below. %s%s" % (head, _REPLY_NOTE, _MINOR_NOTE)
    elif placed.inline:
        text = "%s: %d inline below, %d listed at the end of this review. %s%s" % (
            head, len(placed.inline), n_off, _REPLY_NOTE_MIXED, _MINOR_NOTE)
    else:
        text = "%s, listed at the end of this review. %s" % (head, _MINOR_NOTE)
    if placed.off_diff:
        lines = ["", "", _OFF_DIFF_INTRO, ""]
        for f in placed.off_diff:
            lines.append(
                "- %s — [%s] %s: %s"
                % (
                    _code("%s:%s" % (f.file, f.line)),
                    _one_line(f.severity),
                    _defang(_one_line(f.title)),
                    _defang(f.body),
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
        text = _defang(_one_line(reason)) if reason else _DEFAULT_REASON[kind]
        if kind == "failed" and detail:
            text += "\n\nDetail: " + _defang(_cap(_one_line(detail), DETAIL_MAX))
        return _TITLES[kind], text + "\n\n" + marker(kind)

    placed = placed if placed is not None else Placed()
    title = "%d must-fix, %d minor" % (placed.must_fix_count, len(placed.minor))
    lines = [
        "Model: %s" % (_defang(_one_line(model)) if model else "unknown"),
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
                    _defang(_one_line(f.title)),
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
