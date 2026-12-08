#!/usr/bin/env python3
"""Shared helpers for the `meowrch` command.

The dispatcher is bash (it has to run before Python is a safe assumption and
on a system whose Python may be mid-upgrade), and every subcommand sources
this file. Keeping the model in one place means `wm add` and `wm remove`
cannot disagree about what a component owns.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

SCHEMA = 1
DEFAULT_REPO = "meowrch/meowrch"


def info(message: str) -> None:
    print(f"[INFO] {message}")


def warn(message: str) -> None:
    print(f"[WARN] {message}", file=sys.stderr)


def fail(message: str, code: int = 1) -> NoReturn:
    print(f"[ERROR] {message}", file=sys.stderr)
    raise SystemExit(code)


# ──────────────────────────────────────────────────────────────────────────────
# Locations
# ──────────────────────────────────────────────────────────────────────────────

def state_dir() -> Path:
    override = os.environ.get("MEOWRCH_STATE_DIR")
    if override:
        return Path(override)
    # Prefer the account name from the uid: $USER is caller-controlled and made
    # the state path reachable by e.g. USER=/etc or a path traversal.
    try:
        import pwd

        user = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        user = os.environ.get("USER") or os.getenv("LOGNAME") or ""
    return Path("/usr/local/share/meowrch/users") / user


def version_file() -> Path:
    return state_dir() / "version"


def user_state_file() -> Path:
    return state_dir() / "components.json"


def system_manifest() -> Path:
    override = os.environ.get("MEOWRCH_MANIFEST")
    if override:
        return Path(override)
    return Path("/usr/local/share/meowrch/components.json")


def cache_manifest() -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME")
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "meowrch" / "components.json"


def packaged_manifest() -> Path:
    """Copy shipped inside meowrch-tools.

    This is what keeps `meowrch wm` and `meowrch status` working on a package
    installed without the Meowrch installer having published the system copy.
    """
    override = os.environ.get("MEOWRCH_PACKAGED_MANIFEST")
    if override:
        return Path(override)
    return Path("/usr/share/meowrch-tools/components.json")


def installed_version() -> str:
    try:
        return version_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# ──────────────────────────────────────────────────────────────────────────────
# Manifest
# ──────────────────────────────────────────────────────────────────────────────

def _read_manifest(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
        return None
    return data


def _fetch_manifest(version: str) -> dict | None:
    """Pull the manifest that shipped with *version* and cache it."""
    if not version:
        return None
    repo = os.environ.get("MEOWRCH_REPO", DEFAULT_REPO)
    raw_base = os.environ.get(
        "MEOWRCH_RAW_BASE_URL",
        "https://raw.githubusercontent.com/meowrch/meowrch/refs/tags",
    )
    for tag in (version, f"v{version}"):
        url = f"{raw_base}/{tag}/misc/components.json"
        try:
            proc = subprocess.run(
                ["curl", "-fsSL", "--max-time", "30", url],
                capture_output=True, text=True,
            )
        except FileNotFoundError:
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
            continue
        target = cache_manifest()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(proc.stdout, encoding="utf-8")
        except OSError:
            pass
        return data
    return None


def load_manifest() -> dict:
    """System copy first, then the per-version cache, then the release tag.

    The system copy is written by the installer. Older installations have none,
    so the tag of the installed version is the fallback — that keeps `meowrch
    wm add` working on a 4.2 machine whose manifest was never published.
    """
    data = _read_manifest(system_manifest())
    if data:
        return data

    # Shipped with the package: present even when the installer never ran.
    data = _read_manifest(packaged_manifest())
    if data:
        return data

    data = _read_manifest(cache_manifest())
    if data:
        return data

    data = _fetch_manifest(installed_version())
    if data:
        return data

    fail(
        "Cannot find the component manifest.\n"
        f"Looked in {system_manifest()}, {packaged_manifest()} and {cache_manifest()}.\n"
        "Reinstall Meowrch, or set MEOWRCH_MANIFEST to a components.json file."
    )
    raise AssertionError("unreachable")


def component(manifest: dict, name: str) -> dict:
    components = manifest["components"]
    if name not in components:
        fail(
            f"Unknown window manager: {name}\n"
            f"Available: {', '.join(sorted(components))}"
        )
    return components[name]


# ──────────────────────────────────────────────────────────────────────────────
# User state
# ──────────────────────────────────────────────────────────────────────────────

def empty_state() -> dict:
    return {"schema": SCHEMA, "wm": {}}


def load_state() -> dict:
    try:
        data = json.loads(user_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty_state()
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return empty_state()
    if not isinstance(data.get("wm"), dict):
        data["wm"] = {}
    return data


def _state_is_valid() -> bool:
    """True only when the file exists AND parses with the expected schema.

    `state_is_recorded` used to mean "the file exists", so a truncated or
    hand-edited file made every installed window manager look absent. The next
    `wm add` then wrote a state containing only the new component, and a later
    `wm remove` would delete packages another window manager still needed.
    """
    try:
        data = json.loads(user_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("schema") == SCHEMA


def state_is_recorded() -> bool:
    """False when there is no usable state file and we fall back to pacman."""
    return _state_is_valid()


def bootstrap_state(manifest: dict) -> dict:
    """State to start from when writing for the first time.

    Existing installations have no state file. Seeding it from what pacman
    shows keeps components the user installed earlier instead of forgetting
    them on the first write.
    """
    if _state_is_valid():
        return load_state()

    seeded = empty_state()
    for name, spec in manifest["components"].items():
        primary = spec.get("primary")
        if primary and is_installed(primary):
            seeded["wm"][name] = {"installed_at": None, "detected": True}
    return seeded


def write_state(state: dict) -> None:
    """Write with sudo: the state directory is root-owned like the version file."""
    path = user_state_file()
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    if os.access(path.parent, os.W_OK):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8")
        return

    subprocess.run(["sudo", "mkdir", "-p", str(path.parent)], check=True)
    subprocess.run(
        ["sudo", "tee", str(path)],
        input=payload.encode(),
        stdout=subprocess.DEVNULL,
        check=True,
    )
    subprocess.run(["sudo", "chmod", "644", str(path)], check=True)


def installed_components(manifest: dict, packages: set[str] | None = None) -> list[str]:
    """Use recorded choices for display, or the supplied package inventory."""
    if packages is None and state_is_recorded():
        return sorted(load_state().get("wm", {}))

    found = []
    for name, spec in manifest["components"].items():
        primary = spec.get("primary") or (spec.get("pacman") or [None])[0]
        if primary and (primary in packages if packages is not None else is_installed(primary)):
            found.append(name)
    return sorted(found)


# ──────────────────────────────────────────────────────────────────────────────
# Packages
# ──────────────────────────────────────────────────────────────────────────────

PACKAGE_NAME = re.compile(r"[a-zA-Z0-9@._+][a-zA-Z0-9@._+-]*")
PACKAGE_GROUPS = ("pacman", "aur")


def valid_package_list(packages: object) -> bool:
    return isinstance(packages, list) and all(
        isinstance(name, str) and PACKAGE_NAME.fullmatch(name) for name in packages
    )


def record_release_packages(entry: dict, version: str, spec: dict, fallback: dict) -> None:
    """Remember deltas from the bundled manifest for offline wm remove."""
    groups = {key: spec.get(key, []) for key in PACKAGE_GROUPS}
    if any(groups[key] != fallback.get(key, []) for key in PACKAGE_GROUPS):
        entry["release_packages"] = {"version": version.removeprefix("v"), **groups}
    else:
        entry.pop("release_packages", None)


def manifest_with_release_packages(manifest: dict) -> dict:
    version = installed_version().removeprefix("v")
    components = manifest["components"].copy()
    for name, entry in load_state()["wm"].items():
        if name not in components or not isinstance(entry, dict):
            continue
        packages = entry.get("release_packages")
        if (isinstance(packages, dict) and packages.get("version") == version
                and all(valid_package_list(packages.get(key)) for key in PACKAGE_GROUPS)):
            components[name] = {**components[name], **{key: packages[key] for key in PACKAGE_GROUPS}}
    return {**manifest, "components": components}


def is_installed(package: str) -> bool:
    return subprocess.run(
        ["pacman", "-Q", package], capture_output=True
    ).returncode == 0


def installed_package_names() -> set[str]:
    try:
        result = subprocess.run(["pacman", "-Qq"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        fail(f"Could not read installed packages: {detail.strip()}")
    names = result.stdout.splitlines()
    if not valid_package_list(names):
        fail("Unexpected package inventory from pacman; nothing was removed.")
    return set(names)


def detect_aur_helper() -> str | None:
    for helper in ("yay", "paru"):
        if shutil.which(helper):
            return helper
    return None


def install_packages(pacman: list[str], aur: list[str]) -> None:
    # Fail before the first transaction rather than halfway through: a missing
    # AUR helper discovered after pacman ran leaves the component half-installed
    # and unrecorded.
    helper = None
    if aur:
        helper = detect_aur_helper()
        if not helper:
            fail(
                f"Cannot install AUR packages ({', '.join(aur)}): "
                "no AUR helper found. Install yay or paru first.\n"
                "Nothing has been changed."
            )

    if pacman:
        info(f"Installing pacman packages: {' '.join(pacman)}")
        rc = subprocess.run(
            ["sudo", "pacman", "-S", "--noconfirm", "--needed", *pacman]
        ).returncode
        if rc != 0:
            fail(f"Failed to install: {', '.join(pacman)}")

    if aur and helper is not None:
        info(f"Installing AUR packages via {helper}: {' '.join(aur)}")
        rc = subprocess.run(
            [helper, "-S", "--noconfirm", "--needed", *aur]
        ).returncode
        if rc != 0:
            fail(f"Failed to install AUR packages: {', '.join(aur)}")


def remove_packages(packages: list[str]) -> None:
    if not packages:
        return
    info(f"Removing packages: {' '.join(packages)}")
    rc = subprocess.run(
        ["sudo", "pacman", "-R", "--noconfirm", *packages]
    ).returncode
    if rc != 0:
        fail(f"Failed to remove: {', '.join(packages)}")


def packages_owned_by_others(manifest: dict, name: str, installed: list[str]) -> set[str]:
    """Packages another installed component still needs.

    Without this, removing hyprland while niri is installed would rip out
    waybar, hyprlock, awww and eleven more packages that niri depends on.
    """
    shared: set[str] = set()
    for other in installed:
        if other == name:
            continue
        spec = manifest["components"].get(other, {})
        shared.update(spec.get("pacman", []))
        shared.update(spec.get("aur", []))
    # In 4.1.x the Fabric bar was listed under Hyprland, but BSPWM also
    # launched it. Do not remove it with Hyprland on those installations.
    if (name == "hyprland" and "bspwm" in installed
            and "mewline" in manifest["components"][name].get("aur", [])):
        shared.add("mewline")
    return shared


# ──────────────────────────────────────────────────────────────────────────────
# Config files owned by a component
# ──────────────────────────────────────────────────────────────────────────────

def home_path(relative: str) -> Path:
    return Path.home() / relative


def config_owned_paths(manifest: dict, name: str) -> list[Path]:
    spec = manifest["components"][name]
    return [home_path(rel) for rel in spec.get("owns", [])]


def paths_needed_by_others(manifest: dict, name: str, installed: list[str]) -> set[Path]:
    """Files this component owns that another installed component still uses.

    niri locks through Hyprland's hyprlock.conf, so that one file has to survive
    removing Hyprland. Matching is by prefix: a component needs the exact file,
    not the whole directory it happens to live in.
    """
    protected: set[Path] = set()
    own = config_owned_paths(manifest, name)
    for other in installed:
        if other == name:
            continue
        for needed in manifest["components"].get(other, {}).get("needs", []):
            target = home_path(needed)
            if any(target == path or target.is_relative_to(path) for path in own):
                protected.add(target)
    return protected


def removal_plan(
    manifest: dict, name: str, installed: list[str]
) -> tuple[list[Path], set[Path]]:
    """What to delete and what to keep inside it.

    Returns ``(paths, protected)``. A directory stays in *paths* even when a
    file inside it is protected: the directory is removed except for those
    files, rather than being spared wholesale.
    """
    own = config_owned_paths(manifest, name)
    protected = paths_needed_by_others(manifest, name, installed)
    return own, protected


def iter_deletable(path: Path, protected: set[Path]) -> list[Path]:
    """Files under *path* that are not protected, deepest first.

    Changing a directory's contents means walking it: ``rmtree`` would take the
    protected files with it.
    """
    if path.is_file() or path.is_symlink():
        return [] if path in protected else [path]

    victims: list[Path] = []
    for child in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if child in protected:
            continue
        # Keep any directory that still contains a protected file at any depth.
        if any(keep.is_relative_to(child) for keep in protected):
            continue
        victims.append(child)
    return victims


def protected_descendants(path: Path, protected: set[Path]) -> set[Path]:
    return {keep for keep in protected if keep == path or keep.is_relative_to(path)}
