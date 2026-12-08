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
RELEASE_PACKAGES = json.loads(MANIFEST.read_text())["components"]
BIN = REPO / "usr/bin/meowrch"
CLI_DIR = REPO / "usr/lib/meowrch/cli"
PY_DIR = REPO / "usr/lib/meowrch/py"


@pytest.fixture(scope="session")
def release_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("meowrch-releases")

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "--quiet", "--initial-branch=main")
    git("config", "user.name", "Meowrch test")
    git("config", "user.email", "test@example.invalid")
    git("config", "uploadpack.allowFilter", "true")
    legacy = root / "Builder/packages.py"
    legacy.parent.mkdir()
    legacy.write_text('''BASE = Packages(
    pacman=DistributionPackages(hyprland_packages=["hyprland", "waybar"], bspwm_packages=["bspwm", "polybar"]),
    aur=DistributionPackages(hyprland_packages=["mewline", "legacy-hypr-tool"], bspwm_packages=[]),
)
''')
    for version, tag, entries in (
        ("4.1.1", "4.1.1", {"hypr/hyprland.lua": "old Hyprland\n", "bspwm/bspwmrc": "old BSPWM\n"}),
        ("4.2.0", "v4.2.0", {"hypr/hyprland.lua": "4.2 Hyprland\n", "bspwm/bspwmrc": "4.2 BSPWM\n", "niri/config.kdl": "4.2 Niri\n"}),
        ("4.3.0", None, {"niri/config.kdl": "main is not a release\n"}),
    ):
        (root / "VERSION").write_text(version + "\n")
        for path, contents in entries.items():
            target = root / "home/.config" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
        (root / "home/.config/bspwm/bspwmrc").chmod(0o755)
        if version == "4.2.0":
            for path, contents in {
                "home/.config/niri/default/binds.kdl": "4.2 bindings\n",
                "home/.config/niri/userprefs.kdl": "4.2 userprefs\n",
                "home/.config/niri/theme.kdl.pawlette": "// Pawlette renders this template to theme.kdl.\n\ncolor {{color_primary}}\n",
                "home/.config/hypr/hyprlock.conf": "shared lock screen\n",
                "home/.config/hypr/hyprlock.conf.pawlette": "lock {{color_primary}}\n",
                "home/.config/waybar/config.jsonc": "4.2 Waybar\n",
                "home/.config/waybar/config.jsonc.pawlette": "4.2 Waybar {{color_primary}}\n",
                "home/.config/betterlockscreen/betterlockscreenrc": "4.2 betterlockscreen\n",
                "home/.config/polybar/launch.sh": "#!/bin/sh\n",
                "misc/components.json": MANIFEST.read_text(),
            }.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(contents)
        git("add", ".")
        git("commit", "--quiet", "-m", version)
        if tag:
            git("tag", "-a", tag, "-m", version)
    return root.as_uri()


@pytest.fixture()
def env(tmp_path, release_repo):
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
  -Qq)
    if [ "${{TEST_PACMAN_QUERY_STATUS:-0}}" != 0 ]; then exit 1; fi
    cat {installed} ;;
  -Q)
    grep -qx "$2" {installed} && {{ echo "$2 1.0-1"; exit 0; }}
    exit 1 ;;
  -S|-Sy)
    exit "${{TEST_PACMAN_INSTALL_STATUS:-0}}" ;;
  -R)
    shift
    for package in "$@"; do
      [ "$package" = "--noconfirm" ] || grep -qxF "$package" {installed} || exit 1
    done ;;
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
        "MEOWRCH_CONFIG_REPO_URL": release_repo,
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "NO_COLOR": "1",
        "TERM": "dumb",
        "XDG_CURRENT_DESKTOP": "",
        "XDG_SESSION_DESKTOP": "",
    }
    run_env.pop("SUDO_USER", None)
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


def set_installed_wms(env, *names):
    installed = {pkg for name in names for group in ("pacman", "aur") for pkg in RELEASE_PACKAGES[name][group]}
    set_installed(env, sorted(installed))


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

def test_wm_add_repairs_configs_even_if_session_is_already_installed(env):
    write_state(env, ["bspwm", "niri"])
    set_installed(env, RELEASE_PACKAGES["niri"]["pacman"])
    state_path = env[1]["state"] / "components.json"
    before = json.loads(state_path.read_text())
    config = env[1]["home"] / ".config/niri"
    config.mkdir(parents=True)
    (config / "config.kdl").write_text("my layout\n")
    (config / "userprefs.kdl").write_text("my keybindings\n")
    (config / "userprefs.kdl").chmod(0o600)
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    assert (config / "config.kdl").read_text() == "my layout\n"
    assert (config / "userprefs.kdl").read_text() == "my keybindings\n"
    assert (config / "userprefs.kdl").stat().st_mode & 0o777 == 0o600
    assert (config / "default/binds.kdl").read_text() == "4.2 bindings\n"
    assert "existing entry point" in out(result)
    assert json.loads(state_path.read_text()) == before
    assert not [c for c in calls(env) if c.startswith("sudo pacman")]
    again = run(env, "wm", "add", "niri")
    assert again.returncode == 0 and "no configs are missing" in out(again)


def test_wm_add_installs_missing_packages(env):
    write_state(env, ["hyprland"])
    set_installed(env, ["hyprland", "waybar"])
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    install_calls = [c for c in calls(env) if c.startswith("sudo pacman -S ")]
    assert install_calls, calls(env)
    install = " ".join(install_calls)
    assert "niri" in install
    assert "xwayland-satellite" in install
    # Packages already present are not requested again.
    assert "waybar" not in install


def test_wm_add_installs_configs_from_the_users_release(env):
    write_state(env, ["hyprland"])
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    config = env[1]["home"] / ".config"
    assert (config / "niri/config.kdl").read_text() == "4.2 Niri\n"
    assert (config / "niri/default/binds.kdl").read_text() == "4.2 bindings\n"
    assert (config / "hypr/hyprlock.conf").read_text() == "shared lock screen\n"
    assert (config / "waybar/config.jsonc").read_text() == "4.2 Waybar\n"
    assert not (config / "hypr/hyprland.lua").exists()
    assert not (config / "bspwm").exists()


@pytest.fixture
def themed_env(env):
    env_vars, paths = env
    palette = Path(env_vars["XDG_STATE_HOME"]) / "pawlette/active_palette.json"
    palette.parent.mkdir(parents=True)
    palette.write_text(json.dumps({"color_primary": "#cba6f7"}))
    renderer = paths["bindir"] / "pawlette"
    renderer.write_text("""#!/usr/bin/python3
import json
import os
import sys
from pathlib import Path

assert sys.argv[1:] == ["render", "--skip-plugins"]
state = Path(os.environ["XDG_STATE_HOME"])
palette = json.loads((state / "pawlette/active_palette.json").read_text())
for template in Path(os.environ["XDG_CONFIG_HOME"]).rglob("*.pawlette"):
    output = template.read_text().replace("{{color_primary}}", palette["color_primary"])
    template.with_suffix("").write_text(output)
""")
    renderer.chmod(0o755)
    return env


def test_wm_add_niri_installs_theme_template_and_its_output(themed_env):
    result = run(themed_env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    config = themed_env[1]["home"] / ".config/niri"
    template = (config / "theme.kdl.pawlette").read_text()
    assert "{{color_primary}}" in template
    assert (config / "theme.kdl").read_text() == template.replace("{{color_primary}}", "#cba6f7")


@pytest.mark.parametrize("edited", [False, True], ids=["stock-render", "edited-render"])
def test_wm_add_niri_restores_template_only_for_matching_output(themed_env, edited):
    install = run(themed_env, "wm", "add", "niri", stdin="y\n")
    assert install.returncode == 0, out(install)
    set_installed_wms(themed_env, "niri")
    config = themed_env[1]["home"] / ".config/niri"
    template = config / "theme.kdl.pawlette"
    template.unlink()
    theme = config / "theme.kdl"
    original = theme.read_text()
    if edited:
        original = original.replace("#cba6f7", "#ffffff")
        theme.write_text(original)
    prefs = config / "userprefs.kdl"
    prefs.write_text("my keybindings\n")

    repair = run(themed_env, "wm", "add", "niri", stdin="y\n")

    assert repair.returncode == 0, out(repair)
    assert template.exists() == (not edited)
    assert theme.read_text() == original
    assert prefs.read_text() == "my keybindings\n"
    assert ("enable automatic themes" in out(repair)) == edited


def test_wm_add_records_state(env):
    write_state(env, ["hyprland"])
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    data = json.loads((env[1]["state"] / "components.json").read_text())
    assert "niri" in data["wm"]
    assert "hyprland" in data["wm"]


@pytest.mark.parametrize(("name", "extra", "entrypoint"), [
    ("bspwm", "polybar/launch.sh", "bspwm/bspwmrc"),
    ("hyprland", "waybar/config.jsonc", "hypr/hyprland.lua"),
])
def test_wm_add_installs_other_sessions_without_touching_niri(env, name, extra, entrypoint):
    write_state(env, ["niri"])
    result = run(env, "wm", "add", name, stdin="y\n")
    assert result.returncode == 0, out(result)
    config = env[1]["home"] / ".config"
    assert (config / entrypoint).is_file()
    assert (config / extra).is_file()
    if name == "bspwm":
        assert os.access(config / extra, os.X_OK)
        assert os.access(config / entrypoint, os.X_OK)
    assert not (config / "niri").exists()


def test_wm_add_uses_legacy_tag_and_legacy_packages(env):
    (env[1]["state"] / "version").write_text("4.1.1\n")
    result = run(env, "wm", "add", "hyprland", stdin="y\n")
    assert result.returncode == 0, out(result)
    assert (env[1]["home"] / ".config/hypr/hyprland.lua").read_text() == "old Hyprland\n"
    assert any(c.startswith("yay -S ") and "mewline" in c.split() for c in calls(env)), calls(env)
    assert not any("mewline-qs" in c.split() for c in calls(env))


def test_wm_add_does_not_add_a_template_that_would_overwrite_a_custom_config(env):
    config = env[1]["home"] / ".config/waybar/config.jsonc"
    config.parent.mkdir(parents=True)
    config.write_text("user Waybar\n")
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 0, out(result)
    assert config.read_text() == "user Waybar\n"
    assert not config.with_suffix(".jsonc.pawlette").exists()


def test_wm_add_ignores_an_inherited_git_worktree(env, tmp_path):
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    subprocess.run(["git", "-C", str(unrelated), "init", "--quiet"], check=True)
    before = (unrelated / ".git/config").read_bytes()
    env[0].update(GIT_DIR=str(unrelated / ".git"), GIT_WORK_TREE=str(unrelated))

    result = run(env, "wm", "add", "niri", stdin="y\n")

    assert result.returncode == 0, out(result)
    assert (env[1]["home"] / ".config/niri/config.kdl").is_file()
    assert (unrelated / ".git/config").read_bytes() == before
    assert not (unrelated / "VERSION").exists()


def test_wm_add_rejects_a_broken_entrypoint_without_replacing_it(env):
    config = env[1]["home"] / ".config/niri/config.kdl"
    config.parent.mkdir(parents=True)
    config.symlink_to("missing-config.kdl")
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 1, out(result)
    assert "config.kdl" in out(result)
    assert config.readlink() == Path("missing-config.kdl")
    assert not any(c.startswith("sudo ") for c in calls(env))


def test_wm_add_explains_an_unsupported_config_root_before_installing(env, tmp_path):
    other_root = tmp_path / "custom-config"
    env[0]["XDG_CONFIG_HOME"] = str(other_root)
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 1, out(result)
    assert "XDG_CONFIG_HOME" in out(result)
    assert not other_root.exists()
    assert not any(c.startswith("sudo ") for c in calls(env))


def test_wm_remove_uses_packages_recorded_by_legacy_wm_add(env):
    (env[1]["state"] / "version").write_text("4.1.1\n")
    write_state(env, ["bspwm"])
    set_installed(env, ["bspwm", "polybar"])
    added = run(env, "wm", "add", "hyprland", stdin="y\n")
    assert added.returncode == 0, out(added)
    set_installed(env, ["bspwm", "hyprland", "waybar", "mewline", "legacy-hypr-tool", "grimblast-git"])
    removed = run(env, "wm", "remove", "hyprland", stdin="2\ny\n")
    assert removed.returncode == 0, out(removed)
    packages = next(c.split() for c in calls(env) if c.startswith("sudo pacman -R "))
    assert "legacy-hypr-tool" in packages
    assert "mewline" not in packages  # Still needed by BSPWM on this release.
    assert "grimblast-git" not in packages


@pytest.mark.parametrize(("version", "message"), [
    ("4.3.0", "Cannot fetch Meowrch 4.3.0"),
    ("../main", "Invalid installed Meowrch version"),
    ("", "No installed Meowrch version"),
    ("4.1.1", "does not provide a package list for niri"),
])
def test_wm_add_fails_before_mutating_if_release_cannot_supply_configs(env, version, message):
    (env[1]["state"] / "version").write_text(version + "\n")
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 1, out(result)
    assert message in out(result)
    assert not (env[1]["state"] / "components.json").exists()
    assert not (env[1]["home"] / ".config").exists()
    assert not any(c.startswith("sudo ") for c in calls(env))


def test_wm_add_leaves_configs_and_state_alone_when_package_install_fails(env):
    env[0]["TEST_PACMAN_INSTALL_STATUS"] = "1"
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 1, out(result)
    assert "Failed to install" in out(result)
    assert not (env[1]["home"] / ".config").exists()
    assert not (env[1]["state"] / "components.json").exists()


def test_wm_add_does_not_copy_files_through_a_symlinked_subdirectory(env, tmp_path):
    config = env[1]["home"] / ".config"
    config.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (config / "niri").symlink_to(outside, target_is_directory=True)
    result = run(env, "wm", "add", "niri", stdin="y\n")
    assert result.returncode == 1, out(result)
    assert "symlink" in out(result)
    assert not list(outside.iterdir())
    assert not any(c.startswith("sudo ") for c in calls(env))


def test_wm_add_can_be_declined(env):
    write_state(env, ["hyprland"])
    result = run(env, "wm", "add", "niri", stdin="n\n")
    assert result.returncode == 0
    assert "Cancelled" in out(result)
    assert not (env[1]["home"] / ".config").exists()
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
    write_state(env, ["niri", "bspwm"])
    set_installed_wms(env, "niri")
    result = run(env, "wm", "remove", "niri", stdin="2\ny\n")
    assert result.returncode == 1
    assert "only window manager" in out(result)


def test_wm_remove_refuses_the_running_session(env, tmp_path):
    write_state(env, ["hyprland", "niri"])
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    result = run(env, "wm", "remove", "niri", stdin="2\ny\n")
    assert result.returncode == 1
    assert "running niri" in out(result)


def test_wm_remove_keeps_packages_for_an_unrecorded_session(env):
    write_state(env, ["hyprland", "bspwm"])
    set_installed_wms(env, "hyprland", "bspwm", "niri")
    env[0]["XDG_CURRENT_DESKTOP"] = "bspwm"

    result = run(env, "wm", "remove", "hyprland", stdin="2\ny\n")
    assert result.returncode == 0, out(result)

    removal = next((c for c in calls(env) if c.startswith("sudo pacman -R ")), "")
    assert removal, f"no removal call: {calls(env)}"
    removed = set(removal.split())
    for shared in ("waybar", "hyprlock", "awww", "uwsm", "grim", "slurp", "swaync"):
        assert shared not in removed, f"{shared} must survive; call was: {removal}"
    assert "hyprland" in removed


def test_wm_remove_with_backup_moves_configs(env):
    set_installed_wms(env, "hyprland", "niri")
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
    set_installed_wms(env, "hyprland", "niri")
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
    set_installed_wms(env, "hyprland", "niri")
    env[0]["XDG_CURRENT_DESKTOP"] = "niri"
    home = env[1]["home"]
    (home / ".config/hypr").mkdir(parents=True)
    write_state(env, ["hyprland", "niri"])

    result = run(env, "wm", "remove", "hyprland", stdin="3\n")
    assert result.returncode == 0
    assert "Cancelled" in out(result)
    assert not [c for c in calls(env) if c.startswith("sudo ")]
    assert "hyprland" in json.loads((env[1]["state"] / "components.json").read_text())["wm"]


def test_wm_remove_not_installed_is_a_no_op(env):
    set_installed_wms(env, "hyprland", "niri")
    write_state(env, ["hyprland", "niri"])
    result = run(env, "wm", "remove", "bspwm", stdin="2\ny\n")
    assert result.returncode == 0
    assert "not installed" in out(result)


def test_wm_remove_preserves_the_unrecorded_session_lock_config(env):
    set_installed_wms(env, "hyprland", "bspwm", "niri")
    env[0]["XDG_CURRENT_DESKTOP"] = "bspwm"
    home = env[1]["home"]
    (home / ".config/hypr/default").mkdir(parents=True)
    (home / ".config/hypr/hyprland.lua").write_text("-- x\n")
    (home / ".config/hypr/default/general.lua").write_text("-- y\n")
    (home / ".config/hypr/hyprlock.conf").write_text("-- lock\n")
    (home / ".config/hypr/hyprlock.conf.pawlette").write_text("-- lock template\n")
    write_state(env, ["hyprland", "bspwm"])

    # "Move to backup" is what deletes the originals; "keep" leaves everything.
    result = run(env, "wm", "remove", "hyprland", stdin="1\ny\n")
    assert result.returncode == 0, out(result)

    assert (home / ".config/hypr/hyprlock.conf").is_file()
    assert (home / ".config/hypr/hyprlock.conf.pawlette").is_file()
    assert not (home / ".config/hypr/hyprland.lua").exists()
    assert not (home / ".config/hypr/default").exists()



def test_wm_remove_legacy_bspwm_skips_packages_that_are_not_installed(env):
    (env[1]["state"] / "version").write_text("4.1.1\n")
    write_state(env, ["bspwm", "hyprland"])
    set_installed(env, ["bspwm", "feh", "hyprland"])

    removed = run(env, "wm", "remove", "bspwm", stdin="2\ny\n")

    assert removed.returncode == 0, out(removed)
    assert [c for c in calls(env) if c.startswith("sudo ")] == ["sudo pacman -R --noconfirm bspwm feh"]


def test_wm_remove_aborts_when_the_package_inventory_is_unavailable(env):
    write_state(env, ["bspwm", "hyprland"])
    set_installed_wms(env, "bspwm", "hyprland")
    env[0]["TEST_PACMAN_QUERY_STATUS"] = "1"

    removed = run(env, "wm", "remove", "bspwm", stdin="1\ny\n")

    assert removed.returncode == 1
    assert "Could not read installed packages" in out(removed)
    assert not [c for c in calls(env) if c.startswith("sudo ")]
