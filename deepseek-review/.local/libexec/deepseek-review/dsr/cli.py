"""Command line entry. Subcommands are added in later tasks."""
from __future__ import annotations

import sys
from typing import List

USAGE = """usage: deepseek-review <command>

commands:
  tick                          review ready task PRs (run by launchd)
  status                        recent reviews and this month's cost
  review <repo> <pr> [--dry-run]  review one PR by hand
"""


def main(argv: List[str]) -> int:
    sys.stderr.write(USAGE)
    return 2
