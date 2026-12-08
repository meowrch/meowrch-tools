"""Stage the missing files for a WM from the installed Meowrch release.

The caller can inspect the package spec and config plan before changing the
machine. The checkout and any Pawlette output live in a temporary directory;
only files in the plan are published into the user's config directory.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator

import meowrch_lib as lib

REPO_URL = "https://github.com/meowrch/meowrch.git"
# A call from a Git hook/worktree must not point this checkout at that repo.
GIT_LOCAL_ENV = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
    "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX", "GIT_REPLACE_REF_BASE", "GIT_NO_REPLACE_OBJECTS",
    "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
})
ENTRYPOINTS = {
    "bspwm": ("bspwm/bspwmrc",),
    "hyprland": ("hypr/hyprland.lua", "hypr/hyprland.conf"),
    "niri": ("niri/config.kdl",),
}
WAYLAND_CONFIGS = (
    ".config/waybar", ".config/swaync", ".config/uwsm/env", ".config/uwsm/env.d",
)
# Session support files outside manifest ownership. Adding a session can fill
# these in, but removing it must not recursively delete shared user settings.
EXTRA_CONFIGS = {
    "bspwm": (
        ".config/systemd/user/betterlockscreen-watch.path",
        ".config/systemd/user/betterlockscreen-watch.service",
    ),
    "hyprland": (
        *WAYLAND_CONFIGS, ".config/systemd/user/meowrch-hyprland-uwsm.service",
    ),
    "niri": WAYLAND_CONFIGS,
}
THEME = "catppuccin-mocha"
THEME_FILE = Path(f"home/.local/share/pawlette/themes/{THEME}/colors.toml")


class ConfigError(Exception):
    """A release or destination cannot be used for this installation."""


def _xdg(name: str, default: str) -> Path:
    path = Path(os.environ.get(name, ""))
    return path if path.is_absolute() else Path.home() / default


def _git(repo: Path, *args: str, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key not in GIT_LOCAL_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
            capture_output=True, text=True,
            env=env, timeout=90,
        )
    except FileNotFoundError as exc:
        raise ConfigError("Git is required to fetch the Meowrch configs.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ConfigError("Timed out fetching the Meowrch configs. Check your connection and retry.") from exc
    if result.returncode and not allow_failure:
        raise ConfigError(f"Could not read the release checkout: {result.stderr.strip()}")
    return result


def _checkout(repo: Path, version: str) -> str:
    repo.mkdir()
    _git(repo, "init", "--quiet", "--template=")
    url = os.environ.get("MEOWRCH_CONFIG_REPO_URL") or REPO_URL
    _git(repo, "remote", "add", "--", "origin", url)
    errors = []
    for tag in (f"v{version}", version):
        result = _git(
            repo, "fetch", "--quiet", "--depth=1", "--filter=blob:none", "--no-tags", "--no-recurse-submodules",
            "origin", f"refs/tags/{tag}", allow_failure=True,
        )
        if result.returncode == 0:
            break
        if result.stderr.strip():
            errors.append(result.stderr.strip())
    else:
        detail = errors[-1] if errors else "no matching tag"
        raise ConfigError(f"Cannot fetch Meowrch {version} (tried v{version} and {version}): {detail}")

    _git(repo, "sparse-checkout", "set", "--no-cone", "/VERSION", "/misc/components.json", "/Builder/packages.py")
    _git(repo, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    version_file = repo / "VERSION"
    if version_file.is_symlink() or not version_file.is_file():
        raise ConfigError(f"Tag {tag} does not contain a VERSION file.")
    if version_file.read_text(encoding="utf-8").strip().removeprefix("v") != version:
        raise ConfigError(f"Tag {tag} does not match installed Meowrch {version}.")
    return tag


def _legacy_packages(path: Path, name: str) -> dict[str, list[str]]:
    """Read literal package lists from pre-manifest Builder releases; never run them."""
    if path.is_symlink() or not path.is_file():
        raise ConfigError("The release has neither a component manifest nor Builder package lists.")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    key = f"{name}_packages"
    for assignment in tree.body:
        if not isinstance(assignment, ast.Assign) or not any(
            isinstance(target, ast.Name) and target.id == "BASE" for target in assignment.targets
        ) or not isinstance(assignment.value, ast.Call):
            continue
        lists = {}
        for group in assignment.value.keywords:
            if group.arg in ("pacman", "aur") and isinstance(group.value, ast.Call):
                for item in group.value.keywords:
                    if item.arg == key:
                        lists[group.arg] = ast.literal_eval(item.value)
        if lists.get("pacman"):
            return lists
    raise ConfigError(f"The release does not provide a package list for {name}.")


def _release_spec(repo: Path, name: str, version: str, fallback: dict) -> dict:
    manifest = repo / "misc/components.json"
    if manifest.is_symlink():
        raise ConfigError("The component manifest in the release is not a regular file.")
    if manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("components"), dict):
            raise ConfigError("Invalid component manifest in the release.")
        spec = data["components"].get(name)
        if not isinstance(spec, dict):
            raise ConfigError(f"Meowrch {version} does not provide {name}.")
    else:
        spec = {**fallback, "aur": [], **_legacy_packages(repo / "Builder/packages.py", name)}
    for field in ("pacman", "aur", "owns", "needs"):
        values = spec.get(field, [])
        if field in lib.PACKAGE_GROUPS:
            if not lib.valid_package_list(values):
                raise ConfigError(f"Invalid {field} package list for {name} in the release.")
        elif not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ConfigError(f"Invalid {field} list for {name} in the release.")
    return spec


def _config_path(value: str) -> Path:
    # These are exact paths, not globs or options for Git sparse-checkout.
    posix = PurePosixPath(value)
    if (len(posix.parts) < 2 or posix.parts[0] != ".config" or str(posix) != value
            or any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) or part in (".", "..") for part in posix.parts)):
        raise ConfigError(f"Invalid config path in the release: {value!r}")
    return Path(*posix.parts[1:])


def _source_files(root: Path, relative: Path) -> Iterator[tuple[Path, Path]]:
    # Never install symlinks from a release or read through one when staging.
    source = root / relative
    for part in (source, *source.parents):
        if part == root.parent.parent:
            break
        if part.is_symlink():
            raise ConfigError(f"Unexpected symlink in the release: {part.relative_to(root.parent.parent)}")
    if source.is_file():
        yield relative, source
    elif source.is_dir():
        for child in sorted(source.iterdir()):
            yield from _source_files(root, child.relative_to(root))


def _pending_file(root: Path, relative: Path) -> bool:
    parent = root
    for part in relative.parts[:-1]:
        parent /= part
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ConfigError(f"Cannot add configs under {parent}: it is a symlink or not a directory.")
    target = root / relative
    return not (target.exists() or target.is_symlink())


NIRI_THEME = Path("niri/theme.kdl")
NIRI_THEME_TEMPLATE = Path("niri/theme.kdl.pawlette")


def _can_install(root: Path, relative: Path, niri_render: Path | None = None) -> bool:
    if not _pending_file(root, relative):
        return False
    if relative.suffix != ".pawlette" or _pending_file(root, relative.with_suffix("")):
        return True
    # A new template must not take ownership of a hand-written config.
    if relative != NIRI_THEME_TEMPLATE or niri_render is None:
        return False
    theme = root / NIRI_THEME
    try:
        return not theme.is_symlink() and theme.is_file() and theme.read_bytes() == niri_render.read_bytes()
    except OSError:
        return False


def _render_templates(repo: Path, work: Path, config: Path, files: dict[Path, Path]) -> Path | None:
    pending = {
        relative: source for relative, source in files.items()
        if relative.suffix == ".pawlette" and _pending_file(config, relative.with_suffix(""))
    }
    theme_output = config / NIRI_THEME
    compare_niri = (NIRI_THEME_TEMPLATE in files and _pending_file(config, NIRI_THEME_TEMPLATE)
                    and not theme_output.is_symlink() and theme_output.is_file())
    if compare_niri:
        pending[NIRI_THEME_TEMPLATE] = files[NIRI_THEME_TEMPLATE]
    if not pending:
        return None
    pawlette = shutil.which("pawlette")
    if not pawlette:
        lib.warn("Pawlette is not installed; only the tagged config files and templates will be added.")
        return None

    stage = work / "render"
    data = work / "data"
    state = work / "state"
    opts = {
        **os.environ, "XDG_CONFIG_HOME": str(stage), "XDG_DATA_HOME": str(data),
        "XDG_STATE_HOME": str(state), "XDG_CACHE_HOME": str(work / "cache"),
    }
    for relative, source in pending.items():
        # A saved template is the user's source of truth, not the tagged default.
        existing = config / relative
        if existing.is_symlink() or (existing.exists() and not existing.is_file()):
            lib.warn(f"Keeping {existing}; its output will not be generated by wm add.")
            continue
        if existing.is_file():
            source = existing
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def render(*args: str) -> bool:
        return subprocess.run(
            [pawlette, *args, "--skip-plugins"], env=opts, capture_output=True, timeout=30,
        ).returncode == 0

    palette = _xdg("XDG_STATE_HOME", ".local/state") / "pawlette/active_palette.json"
    rendered = False
    try:
        if palette.is_file():
            target = state / "pawlette/active_palette.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(palette, target)
            rendered = render("render")
        theme = repo / THEME_FILE
        if not rendered and theme.is_file() and not theme.is_symlink():
            target = data / "pawlette/themes" / THEME / "colors.toml"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(theme, target)
            rendered = render("apply", "theme", THEME)
    except (OSError, subprocess.TimeoutExpired) as exc:
        lib.warn(f"Could not render the new templates: {exc}")
    niri_render = None
    for relative in pending:
        output = relative.with_suffix("")
        rendered_file = stage / output
        if rendered and rendered_file.is_file() and not rendered_file.is_symlink():
            if compare_niri and relative == NIRI_THEME_TEMPLATE:
                niri_render = rendered_file
            else:
                files[output] = rendered_file
        elif output not in files:
            lib.warn(f"Could not generate {output}; the .pawlette template can be rendered later.")
    return niri_render


@dataclass
class ConfigPlan:
    tag: str
    spec: dict
    root: Path
    files: dict[Path, Path]
    niri_render: Path | None = None

    def install(self) -> int:
        """Publish complete files without overwriting even a dangling symlink."""
        added = 0
        entrypoints = {Path(path) for paths in ENTRYPOINTS.values() for path in paths}
        # Publish templates before their outputs and entrypoints last, so the
        # template check sees pre-existing configs, not files we just added.
        for relative in sorted(self.files, key=lambda path: (path in entrypoints, path.suffix != ".pawlette", path)):
            if not _can_install(self.root, relative, self.niri_render):
                continue
            source = self.files[relative]
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            # Builder makes all shell scripts executable, including e.g. the
            # tracked 0644 Polybar launcher. Preserve that for new files only.
            with source.open("rb") as input_file, tempfile.NamedTemporaryFile(dir=target.parent) as temporary:
                executable = bool(source.stat().st_mode & stat.S_IXUSR) or input_file.read(2) == b"#!"
                input_file.seek(0)
                shutil.copyfileobj(input_file, temporary)
                os.fchmod(temporary.fileno(), 0o755 if executable else 0o644)
                temporary.flush()
                try:
                    os.link(temporary.name, target)
                except FileExistsError:
                    continue
                added += 1
        return added


def prepare(work: Path, name: str, installed_version: str, fallback: dict) -> ConfigPlan:
    """Fetch the installed tag and stage the complete add plan, without touching HOME."""
    if not installed_version:
        raise ConfigError(f"No installed Meowrch version in {lib.version_file()}; cannot select configs.")
    if not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", installed_version):
        raise ConfigError(f"Invalid installed Meowrch version: {installed_version!r}.")
    # Builder and the versioned session configs both refer to ~/.config.
    root = Path.home() / ".config"
    if (root.exists() or root.is_symlink()) and not root.is_dir():
        raise ConfigError(f"The config root is not a directory: {root}")
    root = root.resolve()
    if _xdg("XDG_CONFIG_HOME", ".config").resolve() != root:
        raise ConfigError("wm add requires XDG_CONFIG_HOME to point to ~/.config: the session files refer to ~/.config directly.")

    version = installed_version.removeprefix("v")
    repo = work / "release"
    tag = _checkout(repo, version)
    spec = _release_spec(repo, name, version, fallback)
    extras = list(EXTRA_CONFIGS.get(name, ()))
    if name == "hyprland" and "mewline" in spec.get("aur", []):
        extras.append(".config/mewline")
    relative_paths = sorted({_config_path(path) for path in [*spec.get("owns", []), *spec.get("needs", []), *extras]})
    _git(repo, "sparse-checkout", "add", *(f"/home/.config/{path}" for path in relative_paths), f"/{THEME_FILE}")
    sources = repo / "home/.config"
    files = {relative: source for path in relative_paths for relative, source in _source_files(sources, path)}
    entrypoint = next((Path(path) for path in ENTRYPOINTS.get(name, ()) if Path(path) in files), None)
    if entrypoint is None:
        raise ConfigError(f"Meowrch {version} does not contain a {name} session config.")
    existing = root / entrypoint
    if not _pending_file(root, entrypoint):
        if not existing.is_file() or not os.access(existing, os.R_OK):
            raise ConfigError(f"Cannot use {existing} as the session config; fix or move it aside and run wm add again.")
        if existing.read_bytes() != files[entrypoint].read_bytes():
            lib.warn(f"Keeping the existing entry point {existing}. If it does not load the Meowrch defaults, move it to a backup and run wm add again.")

    # Validate destination parents before a package transaction.
    for relative in files:
        _pending_file(root, relative)
    niri_render = _render_templates(repo, work, root, files)
    ready = {path: source for path, source in files.items() if _can_install(root, path, niri_render)}
    if (NIRI_THEME_TEMPLATE in files and NIRI_THEME_TEMPLATE not in ready
            and _pending_file(root, NIRI_THEME_TEMPLATE)):
        lib.warn(f"Keeping {root / NIRI_THEME} without a template. Move it to a backup path and "
                 "rerun 'meowrch wm add niri' to enable automatic themes.")
    return ConfigPlan(tag, spec, root, ready, niri_render)
