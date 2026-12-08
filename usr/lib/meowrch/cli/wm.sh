#!/bin/bash
# shellcheck shell=bash
#
# meowrch wm — window manager components.
#
# Thin shim: the model and the user interaction live in py/wm.py. Keeping the
# logic in Python avoids reimplementing JSON, set arithmetic and path handling
# in bash, where the shared-package rule in particular would be easy to get
# wrong.

readonly WM_PY="${PY_DIR:-/usr/lib/meowrch/py}/wm.py"

meowrch_wm_usage() {
    cat <<'USAGE'
Usage: meowrch wm <list|add|remove> [name]

  list            Show window managers and whether they are installed
  add <name>      Install packages and add missing configs for your Meowrch release
  remove <name>   Remove a window manager, asking about its configs

Available window managers: bspwm, hyprland, niri
USAGE
}

meowrch_wm_list() {
    python3 -I "$WM_PY" list "$@"
}

meowrch_wm_add() {
    python3 -I "$WM_PY" add "$@"
}

meowrch_wm_remove() {
    python3 -I "$WM_PY" remove "$@"
}
