---
description: Write a handoff note with Haiku from this session's transcript on disk (a few cents). Handled by the idle-cache-guard hook; it never reaches the model.
---
The idle-cache-guard hook should have handled /cheap-handoff before this reached you, and it did not.
Do not write a handoff note yourself: that re-reads the whole context, which is what this command avoids.
Reply in one line: "The idle-cache-guard hook is not active. Run ./install.sh in ~/git/dotfiles, or run ~/.claude/hooks/cheap-handoff.py <transcript.jsonl> <project dir> in a terminal."
