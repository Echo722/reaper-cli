"""Backward-compatible wrapper: `python reaper_cli.py <tool_name> [json_args]`."""

from __future__ import annotations

import sys
from pathlib import Path

# Allow importing server.* when run directly from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.cli import main as cli_main  # noqa: E402


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python reaper_cli.py <tool_name> [json_args]", file=sys.stderr)
        sys.exit(1)
    cli_main(["call", *sys.argv[1:]])


if __name__ == "__main__":
    main()
