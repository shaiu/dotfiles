"""Local state, the event log and the tick lock.

State is a cache and a record of what this Mac already did. GitHub stays the
source of truth for "was this SHA reviewed", so losing the file never causes a
repeat review. It lives in one JSON file written atomically (temp + replace).
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

LOG_NAME = "log.jsonl"
LOCK_NAME = "tick.lock"
# A record holding only these keys means "tried, not yet done" (see State.seen).
# `cost` is here because a paid discard or a paid failure is spend, not a verdict;
# `next_try_at` is the retry backoff (epoch seconds) set after a failed attempt.
_BOOKKEEPING = {"attempts", "ts", "discard_ready_at", "cost", "next_try_at"}


def log_event(state_dir: Path, event: Dict[str, Any]) -> None:
    """Append one JSON line to log.jsonl. Never raises: logging must not stop a tick."""
    try:
        line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        line.update(event)
        data = (json.dumps(line, default=str) + "\n").encode("utf-8")
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        fd = os.open(str(Path(state_dir) / LOG_NAME), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        pass


@contextmanager
def tick_lock(state_dir: Path) -> Iterator[bool]:
    """Yield True when this process holds the tick lock, False when another does."""
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    fd = os.open(str(Path(state_dir) / LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            pass
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _key(repo: str, pr: int) -> str:
    return "%s#%d" % (repo, pr)


class State:
    """`{"prs": {"owner/name#12": {"<sha>": {record}}}}`, written after every change."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._prs: Dict[str, Dict[str, Dict[str, Any]]] = self._load()

    # -- persistence --------------------------------------------------------

    def _load(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            return self._quarantine()
        try:
            data = json.loads(raw)
            prs = data["prs"]
            ok = isinstance(prs, dict) and all(
                isinstance(shas, dict) and all(isinstance(r, dict) for r in shas.values())
                for shas in prs.values()
            )
        except (ValueError, KeyError, TypeError):
            ok = False
        return prs if ok else self._quarantine()

    def _quarantine(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        moved = self.path.with_name("%s.corrupt-%d" % (self.path.name, int(time.time())))
        try:
            os.replace(str(self.path), str(moved))
            target: Optional[str] = moved.name
        except OSError:
            target = None
        log_event(self.path.parent, {"event": "state_corrupt", "moved_to": target})
        return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name("%s.tmp-%d" % (self.path.name, os.getpid()))
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"prs": self._prs}, fh, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp), str(self.path))
        except BaseException:
            try:
                os.unlink(str(tmp))
            except OSError:
                pass
            raise

    # -- access -------------------------------------------------------------

    def _rec(self, repo: str, pr: int, sha: str, create: bool) -> Optional[Dict[str, Any]]:
        shas = self._prs.get(_key(repo, pr))
        if shas is None:
            if not create:
                return None
            shas = self._prs.setdefault(_key(repo, pr), {})
        rec = shas.get(sha)
        if rec is None and create:
            rec = shas[sha] = {"ts": int(time.time())}
        return rec

    def get(self, repo: str, pr: int, sha: str) -> Optional[Dict[str, Any]]:
        rec = self._rec(repo, pr, sha, False)
        return dict(rec) if rec is not None else None

    def seen(self, repo: str, pr: int, sha: str) -> bool:
        """True once something beyond attempt counting was recorded for this SHA."""
        rec = self._rec(repo, pr, sha, False)
        return rec is not None and any(k not in _BOOKKEEPING for k in rec)

    def record(self, repo: str, pr: int, sha: str, **fields: Any) -> None:
        """Merge `fields` into the SHA's record (`ts` is set on the first write)."""
        rec = self._rec(repo, pr, sha, True)
        assert rec is not None
        rec.update(fields)
        self._save()

    def add_cost(self, repo: str, pr: int, sha: str, amount: Optional[float]) -> Optional[float]:
        """Add a paid call's cost to this SHA's record; returns the new total.

        Costs of one SHA accumulate (a discarded call, then the call that was
        reviewed), so `month_cost` and `status` see everything that was paid.
        An unknown cost (None) adds nothing and creates no record.
        """
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            rec = self._rec(repo, pr, sha, False)
            prev = rec.get("cost") if rec else None
            return prev if isinstance(prev, (int, float)) and not isinstance(prev, bool) else None
        rec = self._rec(repo, pr, sha, True)
        assert rec is not None
        prev = rec.get("cost")
        base = prev if isinstance(prev, (int, float)) and not isinstance(prev, bool) else 0.0
        rec["cost"] = base + amount
        self._save()
        return rec["cost"]

    def rounds(self, repo: str, pr: int) -> int:
        """How many head SHAs of this PR this Mac recorded as reviewed."""
        shas = self._prs.get(_key(repo, pr), {})
        return sum(1 for rec in shas.values() if rec.get("kind") == "review")

    def attempts(self, repo: str, pr: int, sha: str) -> int:
        rec = self._rec(repo, pr, sha, False)
        return int(rec.get("attempts", 0)) if rec else 0

    def bump_attempt(self, repo: str, pr: int, sha: str) -> int:
        rec = self._rec(repo, pr, sha, True)
        assert rec is not None
        rec["attempts"] = int(rec.get("attempts", 0)) + 1
        self._save()
        return rec["attempts"]

    def recent(self, limit: int) -> List[Dict[str, Any]]:
        rows = []
        n = 0
        for key, shas in self._prs.items():
            repo, _, pr = key.rpartition("#")
            for sha, rec in shas.items():
                out = dict(rec)
                out.update(repo=repo, pr=int(pr) if pr.isdigit() else pr, sha=sha)
                rows.append((rec.get("ts", 0), n, out))
                n += 1
        rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
        return [r[2] for r in rows[: max(0, limit)]]

    def month_cost(self, now: datetime) -> float:
        if now.tzinfo is not None:
            now = now.astimezone()
        total = 0.0
        for shas in self._prs.values():
            for rec in shas.values():
                cost, ts = rec.get("cost"), rec.get("ts")
                if isinstance(cost, bool) or not isinstance(cost, (int, float)):
                    continue
                if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                    continue
                when = datetime.fromtimestamp(ts)
                if (when.year, when.month) == (now.year, now.month):
                    total += cost
        return total
