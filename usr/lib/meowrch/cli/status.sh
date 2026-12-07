#!/bin/bash
# shellcheck shell=bash
#
# meowrch status — version, session, window managers and update state.

readonly STATUS_PY="${PY_DIR:-/usr/lib/meowrch/py}/status.py"

meowrch_status_usage() {
    cat <<'USAGE'
Usage: meowrch status [--json]

Shows the installed Meowrch version, the running session, the installed window
managers and whether an update is available. --json prints the same data for
scripts.
USAGE
}

meowrch_status_status() {
    python3 -I "$STATUS_PY" "$@"
}
