#!/usr/bin/env python3
"""Tests for the `meowrch` dispatcher and `meowrch wm`.

Everything runs against a throwaway state directory and a manifest taken from
the repository, with sudo/pacman/yay replaced by shims that log their calls.
That way the destructive parts can be asserted on rather than executed.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
# Vendored copy of the real manifest: the suite must run in CI, where the
# sibling meowrch checkout does not exist.
MANIFEST = Path(__file__).resolve().parent / "fixtures" / "components.json"
BIN = REPO / "usr/bin/meowrch"
CLI_DIR = REPO / "usr/lib/meowrch/cli"
PY_DIR = REPO / "usr/lib/meowrch/py"


@pytest.fixture()
def env(tmp_path):
    """A throwaway HOME, state dir and shims; returns (env, paths, log)."""
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "version").write_text("4.2.0")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.log"

    # Packages the shims consider installed; tests can rewrite this file.
    installed = tmp_path / "installed.txt"
    installed.write_text("")

    def shim(name: str, body: str) -> None:
        path = bindir / name
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    shim("sudo", f'printf "sudo %s\\n" "$*" >> {calls}\n'
                 f'exec "$@"\n')
    shim("pacman", f'''
printf "pacman %s\\n" "$*" >> {calls}
case "$1" in
  -Q)
    grep -qx "$2" {installed} && {{ echo "$2 1.0-1"; exit 0; }}
    exit 1 ;;
  -Rs|-Rns|-Rn)
    exit 0 ;;
esac
exit 0
''')
    shim("yay", f'printf "yay %s\\n" "$*" >> {calls}\nexit 0\n')
    shim("paru", f'printf "paru %s\\n" "$*" >> {calls}\nexit 0\n')

    run_env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "MEOWRCH_CLI_DIR": str(CLI_DIR),
        "MEOWRCH_PY_DIR": str(PY_DIR),
        "MEOWRCH_STATE_DIR": str(state),
        "MEOWRCH_MANIFEST": str(MANIFEST),
        "MEOWRCH_PACKAGED_MANIFEST": str(MANIFEST),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "NO_COLOR": "1",
        "TERM": "dumb",
    }
    paths = {"home": home, "state": state, "calls": calls, "installed": installed, "bindir": bindir}
    return run_env, paths


def run(env_tuple, *args, stdin="", timeout=120):
    run_env, _ = env_tuple
    return subprocess.run(
        ["bash", str(BIN), *args],
        input=stdin, text=True, capture_output=True, env=run_env, timeout=timeout
    )


def out(result):
    return result.stdout + result.stderr


def set_installed(env_tuple, packages):
    _, paths = env_tuple
    paths["installed"].write_text("\n".join(packages) + "\n" if packages else "")


def write_state(env_tuple, wms):
    _, paths = env_tuple
    (paths["state"] / "components.json").write_text(json.dumps({
        "schema": 1,
        "wm": {name: {"installed_at": "2026-01-01T00:00:00+00:00"} for name in wms},
    }, indent=2) + "\n")


def calls(env_tuple):
    _, paths = env_tuple
    if not paths["calls"].exists():
        return []
    return paths["calls"].read_text().splitlines()


# ──────────────────────────────────────────────────────────────────────────────
# Dispatcher
# ──────────────────────────────────────────────────────────────────────────────

def test_help_exits_zero(env):
    result = run(env, "help")
    assert result.returncode == 0
    assert "meowrch wm add" in out(result)


def test_no_arguments_is_a_usage_error(env):
    result = run(env)
    assert result.returncode == 2
    assert "Usage:" in out(result)


def test_unknown_object_lists_available_ones(env):
    result = run(env, "nonsense", "do")
    assert result.returncode == 2
    text = out(result)
    assert "Unknown command: nonsense" in text
    assert "wm" in text and "update" in text


def test_unknown_action_lists_actions(env):
    result = run(env, "wm", "explode")
    assert result.returncode == 2
    assert "Unknown action for 'wm': explode" in out(result)


def test_missing_action_is_a_usage_error(env):
    result = run(env, "wm")
    assert result.returncode == 2


def test_version_flag_prints_the_version_file(env):
    result = run(env, "--version")
    assert result.returncode == 0
    assert result.stdout.strip() == "4.2.0"


def test_status_alias_reaches_the_status_object(env):
    result = run(env, "status", "--json")
    # The update probe calls GitHub; --json still has to produce valid JSON.
    assert result.returncode == 0, out(result)
    data = json.loads(result.stdout)
    assert data["version"] == "4.2.0"
    assert "wm" in data


# ──────────────────────────────────────────────────────────────────────────────
# wm list
# ──────────────────────────────────────────────────────────────────────────────

def test_wm_list_without_state_detects_from_pacman(env):
    set_installed(env, ["hyprland", "bspwm"])
    result = run(env, "wm", "list")
    assert result.returncode == 0
    text = out(result)
    assert "pacman" in text.lower()
    assert "hyprland" in text and "bspwm" in text


def test_wm_list_does_not_report_shared_packages_as_installed(env):
    """waybar alone must not make hyprland and niri both look installed."""
    set_installed(env, ["waybar", "hyprlock", "awww"])
    result = run(env, "wm", "list")
    text = result.stdout
    niri_line = next(line for line in text.splitlines() if "niri" in line)
    assert "not installed" in niri_line


def test_wm_list_prefers_recorded_state(env):
    set_installed(env, ["hyprland", "niri", "bspwm"])
    write_state(env, ["hyprland"])
    result = run(env, "wm", "list")
    text = result.stdout
    hypr = next(line for line in text.splitlines() if "hyprland" in line)
    niri = next(line for line in text.splitlines() if "niri" in line)
    assert "installed" in hypr
    assert "not installed" in niri


# ──────────────────────────────────────────────────────────────────────────────
# wm add
# ──────────────────────────────────────────────────────────────────────────────

def test_wm_add_refuses_when_already_installed(env):
    write_state(env, ["niri"])
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0
    assert "already installed" in out(result)
    assert not [c for c in calls(env) if c.startswith("sudo pacman")]


def test_wm_add_installs_missing_packages(env):
    write_state(env, ["hyprland"])
    set_installed(env, ["hyprland", "waybar"])
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    install_calls = [c for c in calls(env) if c.startswith("sudo pacman -Sy")]
    assert install_calls, calls(env)
    install = " ".join(install_calls)
    assert "niri" in install
    assert "xwayland-satellite" in install
    # Packages already present are not requested again.
    assert "waybar" not in install


def test_wm_add_records_state(env):
    write_state(env, ["hyprland"])
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    data = json.loads((env[1]["state"] / "components.json").read_text())
    assert "niri" in data["wm"]
    assert "hyprland" in data["wm"]


def test_wm_add_can_be_declined(env):
    write_state(env, ["hyprland"])
    result = run(env, "wm", "add", "niri", stdin="n\n")
    assert result.returncode == 0
    assert "Cancelled" in out(result)
    # Only read-only queries may have run to build the preview.
    mutating = [c for c in calls(env) if c.startswith("sudo ")]
    assert not mutating, mutating


def test_wm_add_unknown_name(env):
    result = run(env, "wm", "add", "awesomewm", stdin="y\n")
    assert result.returncode == 1
    assert "Unknown window manager" in out(result)


# ──────────────────────────────────────────────────────────────────────────────
# wm remove
# ──────────────────────────────────────────────────────────────────────────────

def test_wm_remove_refuses_the_last_window_manager(env):
    write_state(env, ["niri"])
    result = run(env, "wm", "remove", "niri", stdin="2\ny\n")
    assert result.returncode == 1
    assert "only window manager" in out(result)


def test_wm_remove_refuses_the_running_session(env, tmp_path):
    write_state(env, ["hyprland", "niri"])
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    result = run(env, "wm", "remove", "niri", stdin="2\ny\n")
    assert result.returncode == 1
    assert "running niri" in out(result)


def test_wm_remove_keeps_shared_packages(env):
    """Removing hyprland while niri stays must not take waybar/hyprlock with it."""
    write_state(env, ["hyprland", "niri"])
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"

    result = run(env, "wm", "remove", "hyprland", stdin="2\ny\n")
    assert result.returncode == 0, out(result)

    removal = next((c for c in calls(env) if "-Rns" in c), "")
    assert removal, f"no removal call: {calls(env)}"
    removed = set(removal.split())
    for shared in ("waybar", "hyprlock", "awww", "uwsm", "grim", "slurp", "swaync"):
        assert shared not in removed, f"{shared} must survive; call was: {removal}"
    assert "hyprland" in removed


def test_wm_remove_with_backup_moves_configs(env):
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    home = env[1]["home"]
    (home / ".config/hypr/default").mkdir(parents=True)
    (home / ".config/hypr/default/general.lua").write_text("-- x\n")
    (home / ".config/hypr/hyprland.lua").write_text("-- top\n")
    (home / ".config/hypr/hyprlock.conf").write_text("-- lock\n")
    write_state(env, ["hyprland", "niri"])

    result = run(env, "wm", "remove", "hyprland", stdin="1\ny\n")
    assert result.returncode == 0, out(result)

    backups = list((home / ".local/state/meowrch/removed").glob("hyprland-*"))
    assert len(backups) == 1, list((home / ".local/state").rglob("*"))
    assert (backups[0] / ".config/hypr/default/general.lua").is_file()
    # The directory is gone, but the file niri reads must survive.
    assert not (home / ".config/hypr/default").exists()
    assert (home / ".config/hypr/hyprlock.conf").exists()


def test_wm_remove_keeping_configs(env):
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    home = env[1]["home"]
    (home / ".config/hypr").mkdir(parents=True)
    (home / ".config/hypr/hyprland.lua").write_text("-- x\n")
    write_state(env, ["hyprland", "niri"])

    result = run(env, "wm", "remove", "hyprland", stdin="2\ny\n")
    assert result.returncode == 0, out(result)
    assert (home / ".config/hypr/hyprland.lua").exists()
    assert not (home / ".local/state/meowrch/removed").exists()


def test_wm_remove_can_be_cancelled_at_the_config_prompt(env):
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    home = env[1]["home"]
    (home / ".config/hypr").mkdir(parents=True)
    write_state(env, ["hyprland", "niri"])

    result = run(env, "wm", "remove", "hyprland", stdin="3\n")
    assert result.returncode == 0
    assert "Cancelled" in out(result)
    assert not [c for c in calls(env) if "-Rns" in c]
    assert "hyprland" in json.loads((env[1]["state"] / "components.json").read_text())["wm"]


def test_wm_remove_not_installed_is_a_no_op(env):
    write_state(env, ["hyprland", "niri"])
    result = run(env, "wm", "remove", "bspwm", stdin="2\ny\n")
    assert result.returncode == 0
    assert "not installed" in out(result)


def test_wm_remove_keeps_only_the_shared_file_inside_a_removed_directory(env):
    """A single protected file must not spare the whole directory."""
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    home = env[1]["home"]
    (home / ".config/hypr/default").mkdir(parents=True)
    (home / ".config/hypr/hyprland.lua").write_text("-- x\n")
    (home / ".config/hypr/default/general.lua").write_text("-- y\n")
    (home / ".config/hypr/hyprlock.conf").write_text("-- lock\n")
    write_state(env, ["hyprland", "niri"])

    # "Move to backup" is what deletes the originals; "keep" leaves everything.
    result = run(env, "wm", "remove", "hyprland", stdin="1\ny\n")
    assert result.returncode == 0, out(result)

    assert (home / ".config/hypr/hyprlock.conf").is_file()
    assert not (home / ".config/hypr/hyprland.lua").exists()
    assert not (home / ".config/hypr/default").exists()
