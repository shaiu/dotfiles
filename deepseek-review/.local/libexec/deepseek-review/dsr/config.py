"""Paths, config loading, severity helpers and the Keychain reader."""
from __future__ import annotations

import json
import os
import pwd
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

SEVERITIES = ("blocker", "major", "minor")
DEFAULT_MUST_FIX = "major"


def is_must_fix(severity: str, bar: str) -> bool:
    """True when `severity` is at or above `bar` (blocker > major > minor)."""
    return SEVERITIES.index(severity) <= SEVERITIES.index(bar)


@dataclass
class Paths:
    config_dir: Path
    state_dir: Path
    shepherdr_tasks: Path
    shepherdr_settings: Path

    @classmethod
    def from_env(cls) -> "Paths":
        home = Path.home()

        def pick(var: str, default: Path) -> Path:
            return Path(os.environ[var]) if os.environ.get(var) else default

        return cls(
            config_dir=pick("DSR_CONFIG_DIR", home / ".config/deepseek-review"),
            state_dir=pick("DSR_STATE_DIR", home / ".local/state/deepseek-review"),
            shepherdr_tasks=pick("DSR_SHEPHERDR_TASKS", home / ".local/share/shepherdr/tasks"),
            shepherdr_settings=pick("DSR_SHEPHERDR_SETTINGS", home / ".config/shepherdr/settings.json"),
        )


@dataclass
class Config:
    app_id: Optional[int]
    model: str
    max_rounds: int
    neighbors: int
    budget_tokens: int
    enabled: bool
    allowed: List[str]
    deny: Dict[str, List[str]]
    must_fix: str


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def _read_allowed(path: Path) -> List[str]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    repos = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            repos.append(line)
    return repos


def _read_must_fix(path: Path) -> str:
    try:
        value = json.loads(path.read_text())["everywhere"]["tasks"]["must_fix"]
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_MUST_FIX
    return value if value in SEVERITIES else DEFAULT_MUST_FIX


def load_config(paths: Paths) -> Config:
    data = _read_json(paths.config_dir / "config.json")
    data.update(_read_json(paths.config_dir / "config.local"))
    return Config(
        app_id=data.get("app_id"),
        model=data["model"],
        max_rounds=data["max_rounds"],
        neighbors=data["neighbors"],
        budget_tokens=data["budget_tokens"],
        enabled=data["enabled"],
        allowed=_read_allowed(paths.config_dir / "allowed-repos"),
        deny=data.get("deny", {}),
        must_fix=_read_must_fix(paths.shepherdr_settings),
    )


def read_secret(service: str) -> Optional[str]:
    """Read a Keychain generic password. The secret only travels through stdout."""
    security = os.environ.get("DSR_SECURITY") or "/usr/bin/security"
    account = pwd.getpwuid(os.getuid()).pw_name
    try:
        proc = subprocess.run(
            [security, "find-generic-password", "-s", service, "-a", account, "-w"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace").strip() or None
