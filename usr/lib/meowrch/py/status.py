#!/usr/bin/env python3
"""`meowrch status` — one screen showing what this machine is running.

Combines the pieces that used to be spread across `update-meowrch status` and
`meowrch wm list`, so a support question starts with one command.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import meowrch_lib as lib


def version_line() -> str:
    version = lib.installed_version()
    return version or "unknown (no version file)"


def update_line() -> str:
    """Ask the update object for the available chain without duplicating it."""
    cli_dir = os.environ.get("CLI_DIR") or os.environ.get("MEOWRCH_CLI_DIR") or "/usr/lib/meowrch/cli"
    try:
        proc = subprocess.run(
            ["bash", "-c", 'source "$1"; get_versions_with_migrations "$2"',
             "_", str(Path(cli_dir) / "update.sh"), lib.installed_version()],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode != 0:
        return "unknown (GitHub unreachable)"
    chain = [line for line in proc.stdout.splitlines() if line.strip()]
    if not chain:
        return "up to date"
    return "available: " + " -> ".join(chain)


def session_line() -> str:
    desktop = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("XDG_SESSION_DESKTOP")
    session_type = os.environ.get("XDG_SESSION_TYPE", "")
    if desktop and session_type:
        return f"{desktop} ({session_type})"
    return desktop or "unknown"


def collect() -> dict:
    manifest = lib.load_manifest()
    installed = lib.installed_components(manifest)
    return {
        "version": version_line(),
        "session": session_line(),
        "wm": installed,
        "wm_source": "state" if lib.state_is_recorded() else "pacman",
        "update": update_line(),
    }


def render(data: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return

    print()
    print(f"  version   {data['version']}")
    print(f"  session   {data['session']}")
    label = "wm" + ("" if data["wm_source"] == "state" else "  (detected from pacman)")
    print(f"  {label:<9} {', '.join(data['wm']) or 'none'}")
    print(f"  update    {data['update']}")
    print()


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    try:
        data = collect()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 — status must not crash with a traceback
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    render(data, as_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
