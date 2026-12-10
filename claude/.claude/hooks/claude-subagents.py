#!/usr/bin/env python3
"""Claude Code hook: tell Herdr which sub-agents this Claude runs right now.

Herdr sees one agent per terminal, and Claude Code runs its sub-agents inside
the same process, so Herdr cannot see them. This hook keeps the list itself and
puts it on the terminal as the label `claude.subagents` (a comma list of agent
types, e.g. "Explore,web-fetch"). The space-tree sidebar mod shows it on the
chat's or task's second line.

Events (registered by claude/install-claude-subagents.sh):
  SubagentStart   add the sub-agent      (agent_id, agent_type)
  SubagentStop    remove it               (agent_id)
  SessionStart    startup/resume: start empty; a new process has no sub-agents
  SessionEnd      clear the label

The list is kept per terminal, not per session: /clear starts a new session id
in the same process, and background sub-agents keep running across it.

Does nothing outside a Herdr terminal (no HC_TERMINAL_ID). Always exits 0 and
prints nothing.
"""
import fcntl
import json
import os
import re
import subprocess
import sys

LABEL = "claude.subagents"
STATE_DIR = os.path.expanduser("~/.local/state/claude-subagents")
SAFE = re.compile(r"[^\w.:-]")  # what may appear in an agent type on the label


def hc_binary():
    for path in (os.path.expanduser("~/.local/bin/hc"), "/opt/homebrew/bin/hc", "/usr/local/bin/hc"):
        if os.access(path, os.X_OK):
            return path
    return None


def update(agents, event, data):
    """Return the new {agent_id: agent_type} after one hook event."""
    agent_id = data.get("agent_id")
    if event == "SubagentStart" and isinstance(agent_id, str) and agent_id:
        agents[agent_id] = SAFE.sub("", str(data.get("agent_type") or "agent")) or "agent"
    elif event == "SubagentStop" and isinstance(agent_id, str):
        agents.pop(agent_id, None)
    elif event == "SessionStart" and data.get("source") in ("startup", "resume"):
        agents = {}
    elif event == "SessionEnd":
        agents = {}
    return agents


def label_value(agents):
    return ",".join(agents.values())


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    event = data.get("hook_event_name")
    terminal = os.environ.get("HC_TERMINAL_ID", "")
    if not terminal or not re.fullmatch(r"[\w./-]+", terminal):
        return
    hc = hc_binary()
    if not hc:
        return

    os.makedirs(STATE_DIR, exist_ok=True)
    scope = re.sub(r"[^\w-]", "_", os.environ.get("HC_SCOPE", "") or "default")
    path = os.path.join(STATE_DIR, f"{scope}-{terminal.replace('/', '_')}.json")
    # Parallel sub-agents start at the same moment: hold the lock across read, write and label.
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            before = json.loads(f.read() or "{}")
            if not isinstance(before, dict):
                before = {}
        except ValueError:
            before = {}
        after = update(dict(before), event, data)
        f.seek(0)
        f.truncate()
        json.dump(after, f)
        f.flush()
        if label_value(after) != label_value(before) or event in ("SessionStart", "SessionEnd"):
            subprocess.run([hc, "label", terminal, f"{LABEL}={label_value(after)}"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
