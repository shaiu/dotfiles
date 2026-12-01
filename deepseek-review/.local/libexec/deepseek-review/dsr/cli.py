"""Command line entry: tick | status | review <owner/name> <pr> [--dry-run]."""
from __future__ import annotations

import re
import sys
from datetime import datetime
from typing import List

from .config import Paths
from .github import GitHubError
from .model import ModelError
from .state import State, tick_lock
from .tick import (
    STATE_FILE,
    Ctx,
    Outcome,
    configured,
    ensure_secrets,
    make_ctx,
    review_pr,
    run_tick,
)

USAGE = """usage: deepseek-review <command>

commands:
  tick                          review ready task PRs (run by launchd)
  status                        recent reviews and this month's cost
  review <repo> <pr> [--dry-run]  review one PR by hand
"""

# Outcomes a dry run already printed as JSON (everything else needs a line on stderr).
_DRY_JSON_KINDS = ("dry_run", "nothing_reviewable", "too_large")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _line(o: Outcome) -> str:
    text = "%s#%d %s %s" % (o.repo, o.pr, o.sha[:7] or "-", o.kind)
    if o.kind == "reviewed":
        text += " must_fix=%d minor=%d" % (o.must_fix, o.minor)
    if o.cost is not None:
        text += " cost=$%.4f" % o.cost
    if o.detail:
        text += " (%s)" % o.detail
    return text


def _tick() -> int:
    ctx = make_ctx()
    if ctx is None:
        sys.stderr.write("config error (see log.jsonl)\n")
        return 1
    for o in run_tick(ctx):
        print(_line(o))
    return 0


def _status() -> int:
    state = State(Paths.from_env().state_dir / STATE_FILE)
    for rec in state.recent(10):
        when = rec.get("ts")
        stamp = datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M") if isinstance(when, (int, float)) else "-"
        cost = rec.get("cost")
        print("%s  %s#%s  %s  %s  must_fix=%s minor=%s cost=%s attempts=%s" % (
            stamp, rec["repo"], rec["pr"], str(rec["sha"])[:7], rec.get("kind", "pending"),
            rec.get("must_fix", "-"), rec.get("minor", "-"),
            "$%.4f" % cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else "-",
            rec.get("attempts", 0)))
    print("this month: $%.4f" % state.month_cost(datetime.now()))
    return 0


def _review(args: List[str]) -> int:
    dry_run = "--dry-run" in args
    rest = [a for a in args if a != "--dry-run"]
    if len(rest) != 2 or not _REPO.match(rest[0]) or not rest[1].isdigit() or int(rest[1]) <= 0:
        sys.stderr.write(USAGE)
        return 2
    repo, pr = rest[0], int(rest[1])
    ctx = make_ctx()
    if ctx is None:
        sys.stderr.write("config error (see log.jsonl)\n")
        return 1
    if ctx.config.enabled is not True:
        sys.stderr.write("disabled in config\n")
        return 1
    if repo not in ctx.config.allowed:  # egress: only repos approved for DeepSeek review
        sys.stderr.write("%s is not in allowed-repos\n" % repo)
        return 1
    if not configured(ctx):
        sys.stderr.write("not configured (app_id missing)\n")
        return 1
    if dry_run:
        return _review_locked(ctx, repo, pr, True)
    with tick_lock(ctx.paths.state_dir) as got:
        if not got:
            print("a tick is running, try again")
            return 1
        return _review_locked(ctx, repo, pr, False)


def _review_locked(ctx: Ctx, repo: str, pr: int, dry_run: bool) -> int:
    if not ensure_secrets(ctx):
        sys.stderr.write("keychain unavailable\n")
        return 1
    try:
        out = review_pr(ctx, repo, pr, None, dry_run=dry_run)
    except (GitHubError, ModelError) as e:
        sys.stderr.write("error: %s\n" % e)  # kind, status and route only
        return 1
    except Exception as e:  # noqa: BLE001 - never echo an unknown exception's text
        sys.stderr.write("error: %s\n" % type(e).__name__)
        return 1
    if not dry_run:
        print(_line(out))
    elif out.kind not in _DRY_JSON_KINDS:
        sys.stderr.write(_line(out) + "\n")  # e.g. retry_later: say why nothing was printed
    return 1 if out.kind == "retry_later" else 0


def main(argv: List[str]) -> int:
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "tick" and not args:
        return _tick()
    if cmd == "status" and not args:
        return _status()
    if cmd == "review":
        return _review(args)
    sys.stderr.write(USAGE)
    return 2
