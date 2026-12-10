#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: stop one prompt into an expired, tall cache.

The main session's prompt cache lives one hour. A prompt sent after a longer
pause re-writes the whole context at the 1-hour write price. For example, a
300K-token Opus 5.5 session costs about $2.40 to re-write, against about $0.06
for a cache hit, so a few overnight continues a week add up quickly.

When the last reply is older than IDLE_MIN minutes and the context is larger
than MIN_TOKENS, the first prompt is blocked with the estimated cost. Sending
any prompt again within GRACE_MIN minutes passes. The user can also write a
handoff note and start a fresh session instead.

/cheap-handoff is handled here, never by the model: the hook runs
cheap-handoff.py (Haiku reads the transcript from disk, about 1-3 cents) and
blocks the prompt with the note's path. As a normal command it would re-write
the expired cache itself.

Never blocked: other slash commands (/compact, /clear and skills are deliberate;
the first word is /name with no further "/", so a pasted path is still guarded),
turns Claude Code starts on its own (they start with a known tag such as
<task-notification>; pasted HTML is still guarded), headless `claude -p` runs,
and the first prompt after a compaction (the old size no longer applies). Any error means the prompt passes: the hook prints nothing
and exits 0.

Env overrides: IDLE_CACHE_GUARD=off, IDLE_CACHE_GUARD_IDLE_MIN,
IDLE_CACHE_GUARD_MIN_TOKENS, IDLE_CACHE_GUARD_GRACE_MIN,
IDLE_CACHE_GUARD_STATE_DIR.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

IDLE_MIN = 60          # the main session's cache TTL
MIN_TOKENS = 100_000   # below this a re-write costs too little to interrupt
GRACE_MIN = 10         # a resend within this window passes
STATE_DIR = os.path.expanduser("~/.claude/state/idle-cache-guard")

CHUNK = 1 << 20        # read the transcript backwards, 1 MiB at a time
MAX_SCAN = 32 << 20    # and give up (pass) after this much

# USD per million tokens for a 1-hour cache write.
# Source: platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-09).
# Longest matching prefix wins. Haiku 5.5 is priced by prompt length.
WRITE_PRICE_1H = {
    "claude-fable-5-2": 16.0,
    "claude-fable-5-1": 20.0,
    "claude-fable-5": 20.0,
    "claude-opus-5-5": 8.0,
    "claude-opus-5": 10.0,
    "claude-opus-4": 10.0,       # Opus 4.5 to 4.8
    "claude-opus-4-0": 30.0,     # Opus 4 and 4.1 cost three times as much
    "claude-opus-4-1": 30.0,
    "claude-opus-4-2025": 30.0,  # Opus 4's dated id: claude-opus-4-20250514
    "claude-sonnet-5-5": 4.0,
    "claude-sonnet-5": 4.0,
    "claude-sonnet-4": 6.0,
    "claude-haiku-5-5": (100_000, 0.20, 1.0),  # (threshold, up to, over)
    "claude-haiku-4-5": 2.0,
}

COMMAND = re.compile(r"/[^/\s]+")  # the first word of a slash command
HARNESS_TAG = re.compile(
    r"<(task-notification|command-name|command-message|local-command-stdout|"
    r"local-command-stderr|bash-input|bash-stdout|bash-stderr|system-reminder)\b")
SESSION_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}")


def write_cost(model, tokens):
    """Estimated USD to write `tokens` to the 1-hour cache, or None if unknown."""
    if not isinstance(model, str):
        return None
    model = model.split("[")[0].lower()
    for prefix in sorted(WRITE_PRICE_1H, key=len, reverse=True):
        if model.startswith(prefix):
            price = WRITE_PRICE_1H[prefix]
            if isinstance(price, tuple):
                threshold, low, high = price
                price = low if tokens <= threshold else high
            return tokens * price / 1_000_000
    return None


def _lines_backwards(path):
    """Yield the file's complete lines, last first, reading at most MAX_SCAN bytes."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        scanned = 0
        rest = b""
        while pos > 0 and scanned < MAX_SCAN:
            step = min(CHUNK, pos)
            pos -= step
            scanned += step
            f.seek(pos)
            block = f.read(step) + rest
            lines = block.split(b"\n")
            rest = lines[0]  # may be the tail of a line that starts further back
            for line in reversed(lines[1:]):
                if line.strip():
                    yield line
        if pos == 0 and rest.strip():
            yield rest


def last_usage(path):
    """(context tokens, epoch seconds, model) of the last main-session reply, or None."""
    for line in _lines_backwards(path):
        if b'"assistant"' not in line and b"compact" not in line.lower():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        # A compaction since the last reply: the old size and time no longer apply.
        if record.get("subtype") == "compact_boundary" or record.get("isCompactSummary"):
            return None
        if record.get("type") != "assistant":
            continue
        if record.get("isSidechain"):
            continue
        message = record.get("message")
        if not isinstance(message, dict) or message.get("model") == "<synthetic>":
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        context = sum(int(usage.get(k) or 0) for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if context <= 0:
            continue
        try:
            stamp = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, TypeError, ValueError):
            continue  # fall back to an older reply
        return context, stamp.timestamp(), message.get("model")
    return None


def _setting(env, name, default):
    try:
        value = float(env[name])
        return value if value >= 0 else default
    except (KeyError, ValueError, TypeError):
        return default


def _duration(seconds):
    minutes = int(seconds // 60)
    if minutes < 60:
        return "%d min" % minutes
    return "%dh %02dm" % (minutes // 60, minutes % 60)


def is_headless():
    """True when the nearest `claude` ancestor runs with -p / --print."""
    pid = os.getppid()
    for _ in range(20):
        if pid <= 1:
            break
        line = subprocess.run(
            ["/bin/ps", "-o", "ppid=,command=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2).stdout.split()
        if len(line) < 2:
            break
        if os.path.basename(line[1]) == "claude":
            return "-p" in line[2:] or "--print" in line[2:]
        pid = int(line[0])
    return False


def run_handoff(transcript, cwd):
    """Run cheap-handoff.py, which lives next to this file."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cheap-handoff.py")
    spec = importlib.util.spec_from_file_location("cheap_handoff", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.run(transcript, cwd)


def handle_cheap_handoff(data, handoff):
    """Block reason for /cheap-handoff: where the note went, or why it failed."""
    transcript = data.get("transcript_path")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    try:
        if not isinstance(transcript, str) or not os.path.isfile(transcript):
            raise RuntimeError("no transcript for this session")
        note = handoff(transcript, cwd)
    except Exception as e:
        return ("cheap-handoff failed: %s. Nothing was sent to the model. "
                "You can run it by hand: ~/.claude/hooks/cheap-handoff.py <transcript> <dir>" % e)
    return ("Handoff note written by Haiku (%dK tokens read, $%.3f): %s\n"
            "Next: /clear, then ask the fresh session to read that file. "
            "It is a summary, so check its claims against the files."
            % (round(note["input_tokens"] / 1000), note["cost"], note["path"]))


def decide(data, now, state_dir, headless=is_headless, env=os.environ, handoff=run_handoff):
    """The block reason for this prompt, or None to let it through."""
    if not isinstance(data, dict):
        return None
    prompt = data.get("prompt")
    if isinstance(prompt, str) and prompt.split()[:1] == ["/cheap-handoff"]:
        return handle_cheap_handoff(data, handoff)
    if env.get("IDLE_CACHE_GUARD", "").lower() in ("off", "0", "false"):
        return None
    if isinstance(prompt, str):
        words = prompt.split()
        if words and COMMAND.fullmatch(words[0]):
            return None
        if HARNESS_TAG.match(prompt.lstrip()):
            return None
    session = data.get("session_id")
    transcript = data.get("transcript_path")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return None
    if not isinstance(transcript, str) or not os.path.isfile(transcript):
        return None

    found = last_usage(transcript)
    if found is None:
        return None
    context, last, model = found
    idle = now - last
    if idle < _setting(env, "IDLE_CACHE_GUARD_IDLE_MIN", IDLE_MIN) * 60:
        return None
    if context < _setting(env, "IDLE_CACHE_GUARD_MIN_TOKENS", MIN_TOKENS):
        return None
    if headless():
        return None

    grace = _setting(env, "IDLE_CACHE_GUARD_GRACE_MIN", GRACE_MIN) * 60
    marker = os.path.join(state_dir, session)
    try:
        with open(marker) as f:
            blocked_at = float(f.read().strip())
        os.remove(marker)
        if 0 <= now - blocked_at <= grace:
            return None
    except (OSError, ValueError):
        pass

    os.makedirs(state_dir, exist_ok=True)
    _forget_old(state_dir, now)
    with open(marker, "w") as f:
        f.write("%f\n" % now)

    cost = write_cost(model, context)
    price = " ≈ $%.2f" % cost if cost is not None else ""
    return (
        "Idle cache guard: the last reply was %s ago, so the prompt cache has expired. "
        "Continuing re-writes ~%dK tokens%s on %s, once; after that, replies are cheap again. "
        "Asking this session for a handoff note costs the same, because it re-reads the "
        "same context. Type /cheap-handoff instead: Haiku writes the note from the "
        "transcript on disk for a few cents. If you don't need the context, /clear and "
        "start from your files and notes. To continue anyway, send the same prompt again within %d min."
        % (_duration(idle), round(context / 1000), price, model or "this model",
           round(grace / 60)))


def _forget_old(state_dir, now):
    """Drop markers older than a day, so the folder does not grow."""
    for name in os.listdir(state_dir):
        path = os.path.join(state_dir, name)
        try:
            if now - os.path.getmtime(path) > 86400:
                os.remove(path)
        except OSError:
            pass


def main():
    data = json.loads(sys.stdin.read())
    state_dir = os.environ.get("IDLE_CACHE_GUARD_STATE_DIR") or STATE_DIR
    reason = decide(data, time.time(), state_dir)
    if reason:
        sys.stdout.write(json.dumps({"decision": "block", "reason": reason}) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A broken guard must never stop the user from talking to Claude.
        pass
