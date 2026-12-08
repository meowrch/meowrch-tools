#!/usr/bin/env python3
"""`meowrch wm list|add|remove` implementation.

The model (manifest, state, shared-package rules) lives in meowrch_lib.py; this
file only does the talking: what will change, what survives, what to ask.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import meowrch_lib as lib
import wm_configs


def confirm(prompt: str, *, default: bool = False) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"{prompt} {suffix}: ").strip().lower()
    except EOFError:
        # No terminal attached: never assume consent for something that
        # installs or removes packages.
        return False
    if not answer:
        return default
    return answer in ("y", "yes")


def ask_configs(name: str) -> str:
    """Ask what to do with the configs. Returns 'backup', 'keep' or 'cancel'."""
    print(
        "\nWhat about the configs?\n"
        "  1) Move to backup\n"
        "  2) Keep in place\n"
        "  3) Cancel"
    )
    while True:
        try:
            answer = input("Choice [1/2/3]: ").strip()
        except EOFError:
            return "cancel"
        if answer in ("1",):
            return "backup"
        if answer in ("2",):
            return "keep"
        if answer in ("3", "", "q"):
            return "cancel"
        print("Enter 1, 2 or 3.", file=sys.stderr)


def current_session_wm() -> str:
    """Window manager of the running session, lowercased, or an empty string."""
    raw = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("XDG_SESSION_DESKTOP") or ""
    for name in raw.split(":"):
        name = name.strip().lower()
        if name in ("hyprland", "niri", "bspwm"):
            return name
    return ""


# ──────────────────────────────────────────────────────────────────────────────
# list
# ──────────────────────────────────────────────────────────────────────────────

def cmd_list(_args: list[str]) -> int:
    manifest = lib.load_manifest()
    installed = set(lib.installed_components(manifest))
    recorded = lib.state_is_recorded()
    session = current_session_wm()

    width = max(len(name) for name in manifest["components"])
    print()
    for name in sorted(manifest["components"]):
        spec = manifest["components"][name]
        if name in installed:
            status = "installed"
            if name == session:
                status += "  (current session)"
        else:
            status = "not installed"
        print(f"  {name:<{width}}  {spec['description']:<32}  {status}")

    print()
    if not recorded:
        print(
            "  Source: pacman. No component state is recorded for this user yet;\n"
            "  the next 'meowrch wm add/remove' will create it.",
            file=sys.stderr,
        )
    print("  Add:    meowrch wm add <name>", file=sys.stderr)
    print("  Remove: meowrch wm remove <name>", file=sys.stderr)
    print(file=sys.stderr)
    return 0


# ──────────────────────────────────────────────────────────────────────────────
# add
# ──────────────────────────────────────────────────────────────────────────────

def check_config_version(expected: str) -> None:
    if (lib.state_dir() / ".installing").exists():
        lib.fail("Meowrch setup is not complete. Finish the installer first.")
    if lib.installed_version() != expected:
        lib.fail("The installed Meowrch version changed. Re-run wm add to get the correct configs.")


def cmd_add(args: list[str]) -> int:
    if len(args) != 1:
        print("Usage: meowrch wm add <name>", file=sys.stderr)
        return 2

    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        lib.fail("Run 'meowrch wm add' without sudo so configs go into your own home.")
    manifest = lib.load_manifest()
    name = args[0]
    fallback = lib.component(manifest, name)
    version = lib.installed_version()
    check_config_version(version)
    try:
        with tempfile.TemporaryDirectory(prefix="meowrch-wm-") as directory:
            lib.info(f"Preparing configs for {name} from the installed Meowrch release...")
            plan = wm_configs.prepare(Path(directory), name, version, fallback)
            spec = plan.spec
            pacman = spec.get("pacman", [])
            aur = spec.get("aur", [])
            missing_pacman = [pkg for pkg in pacman if not lib.is_installed(pkg)]
            missing_aur = [pkg for pkg in aur if not lib.is_installed(pkg)]
            if not (missing_pacman or missing_aur or plan.files) and name in lib.installed_components(manifest):
                lib.info(f"{name} is already installed; no configs are missing.")
                return 0

            print(f"\nInstalling {name}: {spec.get('description', fallback['description'])}\n")
            print(f"  pacman : {', '.join(missing_pacman) or 'already satisfied'}")
            if aur:
                print(f"  AUR    : {', '.join(missing_aur) or 'already satisfied'}")
            print(f"  configs: {len(plan.files)} missing file(s) from {plan.tag} in {plan.root}")
            print("           Existing files will be kept.\n")
            if not confirm(f"Install {name}?", default=True):
                lib.warn("Cancelled.")
                return 0

            check_config_version(version)
            lib.install_packages(missing_pacman, missing_aur)
            check_config_version(version)
            added = plan.install()
            state = lib.bootstrap_state(manifest)
            entry = state["wm"].get(name)
            if not isinstance(entry, dict):
                entry = {"installed_at": datetime.now().astimezone().replace(microsecond=0).isoformat()}
                state["wm"][name] = entry
            lib.record_release_packages(entry, version, spec, fallback)
            lib.write_state(state)
    except (wm_configs.ConfigError, OSError, ValueError, SyntaxError) as exc:
        lib.fail(str(exc))

    lib.info(f"{name} installed. Added {added} config file(s) from {plan.tag}.")
    lib.info("Log out and pick the session in your display manager.")
    return 0


# ──────────────────────────────────────────────────────────────────────────────
# remove
# ──────────────────────────────────────────────────────────────────────────────

def backup_paths(paths: list[Path], name: str, home: Path) -> Path:
    """Copy *paths* into a timestamped directory, keeping their layout under home."""
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else home / ".local" / "state"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = base / "meowrch" / "removed" / f"{name}-{stamp}"
    target.mkdir(parents=True, exist_ok=True)
    for path in paths:
        if not path.exists() and not path.is_symlink():
            continue
        try:
            relative = path.relative_to(home)
        except ValueError:
            relative = Path(path.name)
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            shutil.copytree(path, destination, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(path, destination, follow_symlinks=False)
    return target


def remove_configs(paths: list[Path], protected: set[Path], backup_dir: Path | None) -> int:
    """Delete config paths, sparing any file in *protected*. Returns the count."""
    removed = 0
    for path in paths:
        if not path.exists() and not path.is_symlink():
            continue

        kept_here = lib.protected_descendants(path, protected)
        if not kept_here:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed += 1
            continue

        # Something inside must survive, so take only the rest.
        for victim in lib.iter_deletable(path, protected):
            if victim.is_dir() and not victim.is_symlink():
                try:
                    victim.rmdir()
                except OSError:
                    pass
            else:
                victim.unlink()
        removed += 1
    return removed


def cmd_remove(args: list[str]) -> int:
    if len(args) != 1:
        print("Usage: meowrch wm remove <name>", file=sys.stderr)
        return 2

    manifest = lib.manifest_with_release_packages(lib.load_manifest())
    name = args[0]
    spec = lib.component(manifest, name)
    session = current_session_wm()
    if session == name:
        lib.fail(
            f"You are running {name} right now.\n"
            "Log out, start a different session, then remove it."
        )

    packages = lib.installed_package_names()
    detected = set(lib.installed_components(manifest, packages))
    if name not in detected:
        lib.warn(f"{name} is not installed.")
        return 0

    if not (detected - {name}):
        lib.fail(
            f"{name} is the only window manager installed.\n"
            "Install another one first: meowrch wm add <name>"
        )

    installed = sorted(detected | set(lib.load_state()["wm"]) | ({session} if session else set()))
    shared = lib.packages_owned_by_others(manifest, name, installed)
    owned = [pkg for pkg in dict.fromkeys([*spec.get("pacman", []), *spec.get("aur", [])]) if pkg in packages]
    removable_pkgs = [pkg for pkg in owned if pkg not in shared]
    kept_pkgs = sorted(pkg for pkg in owned if pkg in shared)
    own_cfgs, protected_cfgs = lib.removal_plan(manifest, name, installed)

    print(f"\nRemoving {name}: {spec['description']}\n")
    print(f"  packages to remove : {' '.join(removable_pkgs) or '(none)'}")
    if kept_pkgs:
        print(f"  packages kept      : {' '.join(kept_pkgs)}")
        print("                       (still needed by another installed window manager)")
    if protected_cfgs:
        print(f"  configs kept       : {' '.join(str(p) for p in sorted(protected_cfgs))}")
        print("                       (another installed window manager reads them)")
    print()

    choice = ask_configs(name)
    if choice == "cancel":
        lib.warn("Cancelled.")
        return 0

    if not confirm(f"Remove {name}?", default=False):
        lib.warn("Cancelled.")
        return 0

    lib.remove_packages(removable_pkgs)

    if choice == "backup":
        existing = [path for path in own_cfgs if path.exists()]
        if existing:
            target = backup_paths(existing, name, Path.home())
            lib.info(f"Configs backed up to {target}")
            remove_configs(own_cfgs, protected_cfgs, target)
            lib.info("Original config paths removed.")
        else:
            lib.info("No configs to move.")
    else:
        lib.info("Configs left in place.")

    state = lib.bootstrap_state(manifest)
    state.get("wm", {}).pop(name, None)
    lib.write_state(state)

    print()
    lib.info(f"{name} removed.")
    if kept_pkgs:
        lib.info(f"Kept {len(kept_pkgs)} package(s) shared with the remaining window manager.")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(
            "Usage: meowrch wm <list|add|remove> [name]\n\n"
            "  list            Show window managers and whether they are installed\n"
            "  add <name>      Install packages and add missing configs for your Meowrch release\n"
            "  remove <name>   Remove a window manager, asking about its configs",
            file=sys.stderr,
        )
        return 2

    action, rest = argv[0], argv[1:]
    handlers = {"list": cmd_list, "add": cmd_add, "remove": cmd_remove}
    handler = handlers.get(action)
    if handler is None:
        print(
            f"Unknown action for 'wm': {action}\n"
            f"Available: {', '.join(sorted(handlers))}",
            file=sys.stderr,
        )
        return 2
    return handler(rest)


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)
    except subprocess.CalledProcessError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
