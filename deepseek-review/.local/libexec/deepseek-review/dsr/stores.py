"""Reader for Shepherdr's task stores (`<tasks_dir>/<store>.json`).

Each file is `{"tasks": [...]}`. A task has `id` (an int in practice), `state`,
`ready_at` (int milliseconds) and `pr`, which is a dict, `null` or `[]`. A file
may be half-written at any moment, so every read is defensive: anything that
does not look right is skipped, never raised.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ReadyTask:
    store: str
    task_id: str
    repo: str
    pr: int
    ready_at: int


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _load_tasks(path: Path) -> List[Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # includes UnicodeDecodeError and JSONDecodeError
        return []
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return []
    return data["tasks"]


def _task_id(t: Dict[str, Any]) -> Optional[str]:
    tid = t.get("id")
    if _is_int(tid):
        return str(tid)
    if isinstance(tid, str) and tid:
        return tid
    return None


def _parse(store: str, t: Any) -> Optional[ReadyTask]:
    if not isinstance(t, dict) or t.get("state") != "ready":
        return None
    tid = _task_id(t)
    pr = t.get("pr")
    ready_at = t.get("ready_at")
    if tid is None or not isinstance(pr, dict) or not _is_int(ready_at):
        return None
    number, repo = pr.get("number"), pr.get("repo")
    if not _is_int(number) or not isinstance(repo, str) or not repo:
        return None
    return ReadyTask(store, tid, repo, number, ready_at)


def ready_tasks(tasks_dir: Path) -> List[ReadyTask]:
    """Ready tasks that carry a PR, oldest first, one per (repo, pr)."""
    best: Dict[Tuple[str, int], ReadyTask] = {}
    try:
        files = sorted(Path(tasks_dir).glob("*.json"))
    except OSError:
        return []
    for path in files:
        for t in _load_tasks(path):
            rt = _parse(path.stem, t)
            if rt is None:
                continue
            key = (rt.repo, rt.pr)
            if key not in best or rt.ready_at > best[key].ready_at:
                best[key] = rt
    return sorted(best.values(), key=lambda r: (r.ready_at, r.store, r.task_id))


def still_ready(tasks_dir: Path, t: ReadyTask) -> bool:
    """True when the same task is still ready, at the same `ready_at`, on the same PR."""
    if not t.store or "/" in t.store or "\\" in t.store or t.store.startswith("."):
        return False
    for raw in _load_tasks(Path(tasks_dir) / (t.store + ".json")):
        if isinstance(raw, dict) and _task_id(raw) == t.task_id:
            return _parse(t.store, raw) == t
    return False
