"""Tick orchestration: one review per Ready task PR and head SHA.

`review_pr` is the whole per-PR pipeline (see its docstring for the order the
tests pin). `run_tick` wraps it with the kill switch, the lock, Keychain and the
per-PR safety net. Logs carry kinds, counts, cost and tokens, never code,
prompts, secrets or the text of unknown exceptions.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import Config, Paths, load_config, read_secret
from .diff import parse_diff
from .findings import Placed, check_summary, inline_comment, marker, place, review_body
from .github import GitHub, GitHubError
from .model import ModelError, ModelResult, ask
from .pack import build_pack
from .state import State, log_event, tick_lock
from .stores import ReadyTask, ready_tasks, still_ready

DEFAULT_GITHUB_API = "https://api.github.com"
DEFAULT_OPENROUTER_API = "https://openrouter.ai/api/v1"
OPENROUTER_SERVICE = "openrouter-claude-oss"
APP_SERVICE = "deepseek-review-app"
STATE_FILE = "state.json"
MAX_ATTEMPTS = 3
# Seconds to wait before attempt 2 and attempt 3 of one SHA. A short OpenRouter or
# GitHub outage must not use every attempt in a few ticks: the tick runs every
# two minutes, so without this spacing a ~6-minute outage ends in a permanent
# `skip:failed` check and that head is never reviewed.
BACKOFF = (600, 3600)
UNCOUNTED = ("skipped_seen", "discarded_stale")  # do not use up a tick's candidate limit


@dataclass
class Ctx:
    paths: Paths
    config: Config
    github_base: str
    openrouter_base: str
    gh: Optional[GitHub] = field(default=None, repr=False)
    openrouter_key: Optional[str] = field(default=None, repr=False)
    now: Callable[[], float] = time.time  # injectable clock (epoch seconds) for the retry backoff


@dataclass
class Outcome:
    repo: str
    pr: int
    sha: str
    kind: str  # reviewed|round_cap|nothing_reviewable|too_large|failed|retry_later|discarded_stale|skipped_seen|dry_run
    must_fix: int = 0
    minor: int = 0
    cost: Optional[float] = None
    detail: str = ""


# --- setup ---------------------------------------------------------------------


def _validate(cfg: Config) -> None:
    def is_int(v: Any) -> bool:
        return isinstance(v, int) and not isinstance(v, bool)

    if not (isinstance(cfg.model, str) and cfg.model):
        raise ValueError("model")
    if not (is_int(cfg.max_rounds) and is_int(cfg.neighbors) and is_int(cfg.budget_tokens)):
        raise ValueError("limits")
    # Values that would pass here and then fail on every PR are config errors too:
    # `build_pack` does not implement neighbour files, and a zero cap or budget
    # can never review anything.
    if cfg.neighbors != 0 or cfg.max_rounds < 1 or cfg.budget_tokens <= 0:
        raise ValueError("limits")
    if not (
        isinstance(cfg.deny, dict)
        and all(isinstance(v, list) and all(isinstance(g, str) for g in v) for v in cfg.deny.values())
    ):
        raise ValueError("deny")
    # Braces and classes are not supported by glob_match and would fail open.
    if any(c in g for v in cfg.deny.values() for g in v for c in "{}[]"):
        raise ValueError("deny")
    # An empty pattern or "/" means nothing sensible and must not silently deny or allow all.
    if any(not g.strip("/").strip() for v in cfg.deny.values() for g in v):
        raise ValueError("deny")


def make_ctx() -> Optional[Ctx]:
    """Load paths and config from the environment. None (and a log line) on a config error."""
    paths = Paths.from_env()
    try:
        cfg = load_config(paths)
        _validate(cfg)
    except Exception as e:  # noqa: BLE001 - class name only; the message could echo file content
        log_event(paths.state_dir, {"event": "config_error", "error": type(e).__name__})
        return None
    return Ctx(
        paths=paths,
        config=cfg,
        github_base=os.environ.get("DSR_GITHUB_API") or DEFAULT_GITHUB_API,
        openrouter_base=os.environ.get("DSR_OPENROUTER_API") or DEFAULT_OPENROUTER_API,
    )


def configured(ctx: Ctx) -> bool:
    """False (with a log line) when `app_id` is missing from config.local."""
    app_id = ctx.config.app_id
    if isinstance(app_id, bool) or not isinstance(app_id, int):
        log_event(ctx.paths.state_dir, {"event": "not_configured"})
        return False
    return True


def _decode_pem(b64: Optional[str]) -> Optional[bytes]:
    if not b64:
        return None
    try:
        pem = base64.b64decode("".join(b64.split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    return pem or None


def ensure_secrets(ctx: Ctx) -> bool:
    """Fill `ctx.gh` and `ctx.openrouter_key` from Keychain when they are not injected.

    False (with a log line, no HTTP, no state change) when either is unavailable.
    """
    if ctx.gh is not None and ctx.openrouter_key is not None:
        return True
    key = ctx.openrouter_key or read_secret(OPENROUTER_SERVICE)
    pem = None
    if ctx.gh is None:
        pem = _decode_pem(read_secret(APP_SERVICE))
    missing = []
    if not key:
        missing.append(OPENROUTER_SERVICE)
    if ctx.gh is None and pem is None:
        missing.append(APP_SERVICE)
    if missing:
        log_event(ctx.paths.state_dir, {"event": "keychain_unavailable", "missing": missing})
        return False
    ctx.openrouter_key = key
    if ctx.gh is None:
        ctx.gh = GitHub(ctx.github_base, ctx.config.app_id, pem)  # type: ignore[arg-type]
    return True


# --- one PR ----------------------------------------------------------------------


def _err_detail(e: Exception) -> str:
    kind = getattr(e, "kind", type(e).__name__)
    status = getattr(e, "status", None)
    return "%s %s" % (kind, status) if status is not None else str(kind)


def _post_review(gh: GitHub, repo: str, pr: int, sha: str, placed: Placed) -> int:
    comments = [inline_comment(f) for f in placed.inline]
    try:
        return gh.create_review(repo, pr, sha, review_body(placed, sha), comments)
    except GitHubError as e:
        if not (comments and e.kind == "http" and e.status == 422):
            raise
    # GitHub rejected an inline position: say everything in the body instead.
    folded = Placed(inline=[], off_diff=placed.inline + placed.off_diff, minor=placed.minor)
    return gh.create_review(repo, pr, sha, review_body(folded, sha), [])


def review_pr(
    ctx: Ctx, repo: str, pr: int, task: Optional[ReadyTask], dry_run: bool = False
) -> Outcome:
    """Review one PR head once.

    Order: pull (open? seen? pending check? review already on GitHub?), round
    cap, attempt count, diff + pack (nothing reviewable / too large, both before
    any model call), ask, place, dry-run output, stale guard, review (then
    record), check (then record). A dry run reads and calls the model but writes
    and posts nothing.

    Attempts: one is counted when the work starts (before the diff is fetched),
    so any failure after that, API or not, is bounded to MAX_ATTEMPTS model
    calls per SHA. A "task left ready" discard is not a failure: its attempt is
    refunded once per `ready_at` (a new Ready is a fresh candidate), so the same
    unchanged Ready that keeps being discarded is still bounded.

    Backoff: a failed attempt stores `next_try_at` (see BACKOFF). Until then a
    tick returns `retry_later` ("backoff") before any review lookup, model call
    or attempt, so a short outage cannot use up all attempts. Dry runs have no
    state and ignore it.

    Spend: every paid call is added to the SHA's `cost` (`State.add_cost`):
    discards and failed attempts included, so `status` and the month total show
    what was actually paid.

    File kind: the head tree (`gh.tree_modes`) decides which changed files are
    regular files. Symlinks and submodules are withheld; a truncated tree
    withholds everything.

    GitHub is the source of truth for "was this SHA reviewed": a review we
    posted whose local record was lost (ambiguous 5xx, crash, disk error) is
    found again through `our_reviews` and recorded instead of asked for twice.
    """
    gh, cfg = ctx.gh, ctx.config
    assert gh is not None and ctx.openrouter_key is not None
    state = None if dry_run else State(ctx.paths.state_dir / STATE_FILE)
    tokens: Dict[str, Any] = {}

    def done(sha: str, kind: str, **kw: Any) -> Outcome:
        out = Outcome(repo, pr, sha, kind, **kw)
        event: Dict[str, Any] = {
            "event": "pr", "kind": kind, "repo": repo, "pr": pr, "sha": sha[:7],
            "must_fix": out.must_fix, "minor": out.minor, "cost": out.cost, "dry_run": dry_run,
        }
        if out.detail:
            event["detail"] = out.detail
        event.update(tokens)
        log_event(ctx.paths.state_dir, event)
        return out

    def post_check(sha: str, kind: str, title: str, summary: str, external_id: str) -> None:
        assert state is not None
        # Stored first so a failed POST is recovered by the next tick (no re-review).
        state.record(repo, pr, sha, kind=kind, check_title=title, check_summary=summary,
                     check_external_id=external_id)
        cid = gh.create_check_run(repo, sha, title, summary, external_id)
        state.record(repo, pr, sha, check_run_id=cid)

    def skip(sha: str, kind: str, withheld: List[str]) -> Outcome:
        if dry_run:
            print(json.dumps({"repo": repo, "pr": pr, "sha": sha, "outcome": kind,
                              "findings": [], "withheld": withheld}, indent=2))
            return done(sha, kind)
        title, summary = check_summary(kind)
        post_check(sha, kind, title, summary, "skip:" + kind)
        return done(sha, kind)

    def failed(sha: str, err: Exception) -> Outcome:
        detail = _err_detail(err)
        if state is not None:
            state.add_cost(repo, pr, sha, getattr(err, "cost", None))  # a paid, unusable call is spend
        if state is None:
            return done(sha, "retry_later", detail=detail)
        used = state.attempts(repo, pr, sha)
        if used < MAX_ATTEMPTS:
            # Space the next attempt out (see BACKOFF); this tick used one attempt.
            wait = BACKOFF[min(max(used, 1), len(BACKOFF)) - 1]
            state.record(repo, pr, sha, next_try_at=int(ctx.now()) + wait)
            return done(sha, "retry_later", detail=detail)
        title, summary = check_summary(
            "failed", reason="The review could not be completed (%s)." % getattr(err, "kind", "error"))
        post_check(sha, "failed", title, summary, "skip:failed")
        return done(sha, "failed", detail=detail)

    reviews: List[Tuple[str, int]] = []

    # 1. open? seen? a check still owed from an earlier tick?
    cur = gh.pull(repo, pr)
    sha = cur["head_sha"]
    if cur["state"] != "open":
        return done(sha, "discarded_stale", detail="not open")
    if state is not None:
        rec = state.get(repo, pr, sha) or {}
        title, summary = rec.get("check_title"), rec.get("check_summary")
        if isinstance(title, str) and isinstance(summary, str) and not rec.get("check_run_id"):
            runs = gh.our_check_runs(repo, sha)
            if not runs:
                ext = rec.get("check_external_id")
                cid = gh.create_check_run(repo, sha, title, summary, ext if isinstance(ext, str) else "review")
                state.record(repo, pr, sha, check_run_id=cid)
                return done(sha, "skipped_seen", detail="check recovered")
            # GitHub already has it (the POST landed, only its id was lost): store the id
            # so no later tick asks again.
            found = runs[0].get("id") if isinstance(runs[0], dict) else None
            if isinstance(found, int) and not isinstance(found, bool):
                state.record(repo, pr, sha, check_run_id=found)
            return done(sha, "skipped_seen")
        if state.seen(repo, pr, sha) or gh.our_check_runs(repo, sha):
            return done(sha, "skipped_seen")
        retry_at = rec.get("next_try_at")
        if isinstance(retry_at, int) and not isinstance(retry_at, bool) and retry_at > ctx.now():
            # Backing off after a failed attempt: no more GitHub calls, no model call, no attempt used.
            return done(sha, "retry_later", detail="backoff")
        reviews = gh.our_reviews(repo, pr)
        review_id = next((rid for commit_id, rid in reviews if commit_id == sha), None)
        if review_id is not None:
            # Our review is on GitHub but never got recorded or its check posted.
            summary = ("A review was posted on this commit; its summary was not recorded locally.\n\n"
                       + marker("review"))
            state.record(repo, pr, sha, kind="review", review_id=review_id,
                         check_external_id="review", check_title="Review posted", check_summary=summary)
            cid = gh.create_check_run(repo, sha, "Review posted", summary, "review")
            state.record(repo, pr, sha, check_run_id=cid)
            return done(sha, "skipped_seen", detail="review recovered")

    # 2. round cap. Counted three ways because each alone can undercount: check
    # runs vanish with a force-push, a review can lack its check, local state can be lost.
    if state is not None:
        rounds = max(
            gh.rounds_used(repo, pr),
            len({commit_id for commit_id, _ in reviews}),
            state.rounds(repo, pr),
        )
        if rounds >= cfg.max_rounds:
            return skip(sha, "round_cap", [])
        # 3a. count the attempt now: whatever goes wrong from here on is bounded.
        if state.bump_attempt(repo, pr, sha) > MAX_ATTEMPTS:
            title, summary = check_summary(
                "failed", reason="The review could not be completed (repeated errors).")
            post_check(sha, "failed", title, summary, "skip:failed")
            return done(sha, "failed", detail="attempts exhausted")

    # 3-4. diff, pack, model. Nothing reviewable and too large are decided before any model call.
    skip_kind: Optional[str] = None
    withheld: List[str] = []
    result: Optional[ModelResult] = None
    pack = None
    try:
        try:
            diff_text = gh.diff(repo, pr)
        except GitHubError as e:
            if e.kind != "too_large":
                raise
            skip_kind = "too_large"
        if skip_kind is None:
            sections = parse_diff(diff_text)
            modes = gh.tree_modes(repo, sha)  # once per review: the file kind comes from the head tree
            if modes is None:
                # Truncated tree: file kinds are unknown, so fail closed and withhold everything.
                withheld = sorted({p for fd in sections for p in (fd.path, fd.old_path) if p})
                skip_kind = "nothing_reviewable"
            else:
                pack = build_pack(
                    sections,
                    fetch=lambda path: gh.content(repo, path, sha),
                    repo_deny=cfg.deny.get(repo, []),
                    budget_tokens=cfg.budget_tokens,
                    neighbors=cfg.neighbors,
                    file_modes=modes,
                )
                withheld = pack.withheld
                if not pack.reviewable:
                    skip_kind = "nothing_reviewable"
                elif pack.too_large:
                    skip_kind = "too_large"  # pack.diff is populated but must never be sent
                else:
                    result = ask(pack, api_key=ctx.openrouter_key, model=cfg.model,
                                 base_url=ctx.openrouter_base, repo=repo, pr=pr, sha=sha)
    except (ModelError, GitHubError) as e:
        if isinstance(e, GitHubError) and e.kind == "auth":
            raise
        return failed(sha, e)
    if skip_kind is not None:
        return skip(sha, skip_kind, withheld)
    assert result is not None and pack is not None
    tokens.update(tokens_in=result.tokens_in, tokens_out=result.tokens_out)

    # 5. place findings
    placed = place(result.findings, {fd.path: fd for fd in pack.reviewable}, cfg.must_fix)
    n_must, n_minor = placed.must_fix_count, len(placed.minor)
    if dry_run:
        print(json.dumps({
            "repo": repo, "pr": pr, "sha": sha, "outcome": "dry_run",
            "findings": [asdict(f) for f in result.findings],
            "must_fix": n_must, "minor": n_minor,
            "withheld": pack.withheld, "cost": result.cost, "summary": result.summary,
        }, indent=2))
        return done(sha, "dry_run", must_fix=n_must, minor=n_minor, cost=result.cost)
    assert state is not None

    # 6. stale guard: after the model, immediately before any POST. Nothing is recorded.
    again = gh.pull(repo, pr)
    if again["state"] != "open" or again["head_sha"] != sha:
        state.add_cost(repo, pr, sha, result.cost)  # the call was paid for, discarded or not
        return done(sha, "discarded_stale", detail="head moved", cost=result.cost)
    if task is not None and not still_ready(ctx.paths.shepherdr_tasks, task):
        # A discard is not a failure (spec §5): give the attempt back, once per
        # picked ready_at, so a new Ready is a fresh candidate but an unchanged
        # one stays bounded.
        state.add_cost(repo, pr, sha, result.cost)
        rec = state.get(repo, pr, sha) or {}
        if rec.get("discard_ready_at") != task.ready_at:
            state.record(repo, pr, sha, attempts=max(0, state.attempts(repo, pr, sha) - 1),
                         discard_ready_at=task.ready_at)
        return done(sha, "discarded_stale", detail="task left ready", cost=result.cost)

    # 7. the review, then record it at once
    title, summary = check_summary(
        "review", placed=placed, model=cfg.model, cost=result.cost, withheld=pack.withheld)
    # Adds to what earlier paid calls on this SHA already cost (a discard, a failed attempt).
    total_cost = state.add_cost(repo, pr, sha, result.cost)
    fields: Dict[str, Any] = dict(
        kind="review", must_fix=n_must, minor=n_minor, cost=total_cost,
        tokens_in=result.tokens_in, tokens_out=result.tokens_out,
        check_title=title, check_summary=summary, check_external_id="review",
    )
    if n_must > 0:
        try:
            fields["review_id"] = _post_review(gh, repo, pr, sha, placed)
        except GitHubError as e:
            if e.kind == "auth":
                raise
            return failed(sha, e)
    state.record(repo, pr, sha, **fields)

    # 8. the check run, then its id
    cid = gh.create_check_run(repo, sha, title, summary, "review")
    state.record(repo, pr, sha, check_run_id=cid)
    return done(sha, "reviewed", must_fix=n_must, minor=n_minor, cost=result.cost)


# --- the tick -----------------------------------------------------------------------


def _safe_review(ctx: Ctx, t: ReadyTask) -> Tuple[Outcome, bool]:
    """review_pr, but one bad PR never stops the others. Returns (outcome, used a slot)."""
    sd = ctx.paths.state_dir
    try:
        out = review_pr(ctx, t.repo, t.pr, t)
        # A PR still backing off made no call and must not starve the others of a slot.
        return out, out.kind not in UNCOUNTED and out.detail != "backoff"
    except (GitHubError, ModelError) as e:
        detail = _err_detail(e)
        log_event(sd, {"event": "pr_error", "repo": t.repo, "pr": t.pr, "error": type(e).__name__,
                       "kind": e.kind, "status": e.status})
    except Exception as e:  # noqa: BLE001 - the message of an unknown exception could carry content
        detail = type(e).__name__
        log_event(sd, {"event": "pr_error", "repo": t.repo, "pr": t.pr, "error": detail})
    return Outcome(t.repo, t.pr, "", "retry_later", detail="error: " + detail), False


def run_tick(ctx: Ctx, limit: int = 3) -> List[Outcome]:
    cfg, sd = ctx.config, ctx.paths.state_dir
    if cfg.enabled is not True:  # kill switch: anything but a real True is off
        log_event(sd, {"event": "tick_skipped", "reason": "disabled"})
        return []
    if not configured(ctx):
        return []
    outcomes: List[Outcome] = []
    with tick_lock(sd) as got:
        if not got:
            log_event(sd, {"event": "tick_skipped", "reason": "locked"})
            return []
        if not ensure_secrets(ctx):
            return []
        used = 0
        for t in ready_tasks(ctx.paths.shepherdr_tasks):
            if t.repo not in cfg.allowed:
                continue
            if used >= limit:
                break
            out, counted = _safe_review(ctx, t)
            outcomes.append(out)
            used += 1 if counted else 0
    log_event(sd, {"event": "tick", "reviewed": sum(o.kind == "reviewed" for o in outcomes),
                   "outcomes": len(outcomes)})
    return outcomes
