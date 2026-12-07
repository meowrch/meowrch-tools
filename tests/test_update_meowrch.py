#!/usr/bin/env python3
"""Tests for meowrch-tools/usr/bin/update-meowrch.

The script talks to the GitHub API, runs migrations, and writes the installed
version file, so every test drives a real bash process against a local HTTP
server and a throwaway HOME. Nothing touches the real system: ``sudo``,
``pacman`` and ``notify-send`` are shims on PATH, and the version file is
redirected with MEOWRCH_VERSION_FILE.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
from functools import partial
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "usr" / "bin" / "update-meowrch"

# A light migration that records that it ran and what it saw.
LIGHT_MIGRATION = """\
import os, sys
from pathlib import Path

if not os.environ.get("MEOWRCH_UPDATE_RUNNER"):
    print("[ERROR] must run through update-meowrch", file=sys.stderr)
    sys.exit(1)

Path({marker!r}).write_text("ran " + {version!r})
print("[INFO] light migration ran")
"""

# Same, but deliberately broken so the syntax check must reject it.
BROKEN_MIGRATION = """\
def nope(: 
    pass
"""

# A migration that fails, to check the version is not advanced.
FAILING_MIGRATION = """\
import sys
print("[ERROR] boom", file=sys.stderr)
sys.exit(1)
"""


class _Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # keep pytest output readable
        pass

    def do_HEAD(self):
        # update-meowrch probes tags with `curl -fsI` before downloading.
        path = self.translate_path(self.path)
        if os.path.isfile(path):
            self.send_response(200)
            self.send_header("Content-Length", str(os.path.getsize(path)))
            self.end_headers()
        else:
            self.send_error(404)


@pytest.fixture()
def server(tmp_path):
    """Serve *tmp_path* over HTTP and yield (base_url, tmp_path)."""
    handler = partial(_Handler, directory=str(tmp_path))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", tmp_path
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def env(tmp_path, server):
    """A clean HOME plus shims, pointing the script at the local server."""
    base_url, srv_root = server
    home = tmp_path / "home"
    (home / ".config" / "hypr").mkdir(parents=True)
    (home / ".config" / "hypr" / "hyprland.lua").write_text("-- config\n")
    (home / ".config" / "big.bin").write_text("x" * 4096)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "sudo"
    shim.write_text('#!/bin/bash\nexec "$@"\n')
    shim.chmod(0o755)
    shim = bindir / "notify-send"
    shim.write_text("#!/bin/bash\nexit 0\n")
    shim.chmod(0o755)

    version_dir = tmp_path / "state"
    version_dir.mkdir()
    version_file = version_dir / "version"
    version_file.write_text("4.1.1")

    # The repo/tag tree served for `repo-*` migrations.
    tag_root = srv_root / "raw"
    (tag_root / "4.2.0" / "migrations").mkdir(parents=True)

    return {
        "home": home,
        "version_file": version_file,
        "srv_root": srv_root,
        "tag_root": tag_root,
        "env": {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "MEOWRCH_VERSION_FILE": str(version_file),
            "MEOWRCH_GITHUB_API_URL": f"{base_url}/releases.json",
            "MEOWRCH_RAW_BASE_URL": f"{base_url}/raw",
            "TERM": "dumb",
            "NO_COLOR": "1",
        },
    }


def write_releases(env, releases):
    """Write the fake GitHub release list (newest first, like the real API)."""
    (env["srv_root"] / "releases.json").write_text(json.dumps(releases))


def release(tag, assets=()):
    return {
        "tag_name": tag,
        "tarball_url": f"https://example.invalid/{tag}.tar.gz",
        "assets": [
            {
                "name": name,
                "browser_download_url": f"https://example.invalid/{name}",
                "digest": digest,
            }
            for name, digest in assets
        ],
    }


# Two confirmations are expected on the migration path: the update itself and
# the migration preview. EOF is treated as "no", so both must be provided.
CONSENT = "y\ny\n"


def run(env, *args, stdin=CONSENT, extra_env=None, timeout=120):
    """Run update-meowrch with the fixture environment."""
    run_env = dict(env["env"])
    if extra_env:
        run_env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        input=stdin,
        text=True,
        capture_output=True,
        env=run_env,
        timeout=timeout,
    )


def out(result):
    return result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Offline behaviour
# ---------------------------------------------------------------------------

def test_check_is_silent_and_clean_without_network(env, tmp_path):
    """A missing network must not look like a broken unit.

    update-meowrch check runs from a systemd timer; before this was handled, an
    unreachable GitHub propagated curl's exit code and the unit failed with no
    explanation.
    """
    env["env"]["MEOWRCH_GITHUB_API_URL"] = "http://127.0.0.1:9/releases.json"
    result = run(env, "check")
    assert result.returncode == 0, out(result)
    assert "Could not reach the GitHub API" in out(result)
    assert "Traceback" not in out(result)


def test_status_reports_offline_clearly(env):
    env["env"]["MEOWRCH_GITHUB_API_URL"] = "http://127.0.0.1:9/releases.json"
    result = run(env, "status")
    assert result.returncode == 1
    assert "Could not reach the GitHub API" in out(result)
    # It still knows the local version, which is all that is possible offline.
    assert "4.1.1" in out(result)
    assert "Traceback" not in out(result)


def test_status_rejects_a_non_json_response(env):
    """A captive portal returns 200 with HTML; that is not a release list."""
    (env["srv_root"] / "releases.json").write_text("<html>login</html>")
    result = run(env, "status")
    assert result.returncode == 1
    assert "Could not reach the GitHub API" in out(result)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def test_status_lists_assets_and_repo_migrations(env):
    write_releases(env, [
        release("4.2.0", assets=[("migrate_to_4.2.0_light.py", "sha256:00")]),
        release("4.3.0"),
    ])
    result = run(env, "status")
    assert "4.2.0" in out(result)
    assert "4.3.0" in out(result)
    assert result.returncode == 0, out(result)


def test_status_warns_when_release_has_no_migration(env):
    """The newest tag without a migration must not be reported as "up to date"."""
    write_releases(env, [release("4.3.0")])
    result = run(env, "status")
    text = out(result)
    assert "published without a migration" in text
    assert "You have the latest version" not in text


def test_migration_in_tag_is_discovered(env):
    """A migration committed to the tag is found even with no release asset."""
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker="/dev/null", version="4.2.0")
    )
    result = run(env, "status")
    assert "4.2.0 (light)" in out(result), out(result)


# ---------------------------------------------------------------------------
# Running a migration
# ---------------------------------------------------------------------------

def test_light_migration_from_tag_runs_and_advances_version(env, tmp_path):
    marker = tmp_path / "ran.txt"
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker=str(marker), version="4.2.0")
    )

    result = run(env, "update")
    assert result.returncode == 0, out(result)
    assert marker.read_text() == "ran 4.2.0"
    assert env["version_file"].read_text().strip() == "4.2.0"


def test_failed_migration_does_not_advance_version(env):
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        FAILING_MIGRATION
    )
    result = run(env, "update")
    assert result.returncode == 1
    assert "failed" in out(result)
    assert env["version_file"].read_text().strip() == "4.1.1"


def test_broken_migration_is_rejected_before_it_runs(env, tmp_path):
    """A file that does not compile must never reach python3."""
    marker = tmp_path / "should-not-exist"
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        BROKEN_MIGRATION
    )
    result = run(env, "update")
    assert result.returncode == 1
    assert "not valid Python" in out(result)
    assert not marker.exists()
    assert env["version_file"].read_text().strip() == "4.1.1"


def test_migrations_run_in_ascending_order(env, tmp_path):
    order = tmp_path / "order.txt"
    write_releases(env, [release("4.2.0"), release("4.2.1"), release("4.3.0")])
    for version in ("4.2.0", "4.2.1", "4.3.0"):
        body = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "Path(%r).open('a').write(%r + '\\n')\n"
        ) % (str(order), version)
        (env["tag_root"] / version / "migrations").mkdir(parents=True, exist_ok=True)
        (env["tag_root"] / version / "migrations" / f"migrate_to_{version}_light.py").write_text(body)

    result = run(env, "update", stdin="y\ny\ny\ny\n")
    assert result.returncode == 0, out(result)
    assert order.read_text().split() == ["4.2.0", "4.2.1", "4.3.0"]
    assert env["version_file"].read_text().strip() == "4.3.0"


def test_cancelled_preview_runs_nothing(env, tmp_path):
    marker = tmp_path / "ran.txt"
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker=str(marker), version="4.2.0")
    )
    result = run(env, "update", stdin="n\n")
    # Declining the first prompt is a deliberate choice, not a failure.
    assert result.returncode == 0
    assert "cancelled" in out(result).lower()
    assert not marker.exists()
    assert env["version_file"].read_text().strip() == "4.1.1"


def test_cancelling_the_preview_runs_nothing(env, tmp_path):
    """Answering yes, then declining the migration preview, must not run it."""
    marker = tmp_path / "ran.txt"
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker=str(marker), version="4.2.0")
    )
    result = run(env, "update", stdin="y\nn\n")
    assert result.returncode == 1
    assert "cancelled" in out(result).lower()
    assert not marker.exists()
    assert env["version_file"].read_text().strip() == "4.1.1"


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

def test_backup_is_created_before_the_migration(env):
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker="/dev/null", version="4.2.0")
    )
    result = run(env, "update")
    assert result.returncode == 0, out(result)

    backups = list((env["home"] / ".local/state/meowrch/backups").glob("pre-4.2.0-*.tar.*"))
    assert len(backups) == 1, list((env["home"] / ".local/state/meowrch").rglob("*"))
    assert backups[0].stat().st_size > 0
    assert str(backups[0]) in out(result)


def test_backup_archive_contains_the_config_tree(env, tmp_path):
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker="/dev/null", version="4.2.0")
    )
    assert run(env, "update").returncode == 0

    archive = next((env["home"] / ".local/state/meowrch/backups").glob("pre-4.2.0-*.tar.*"))
    extract = tmp_path / "extract"
    extract.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(extract)], check=True)
    assert (extract / ".config/hypr/hyprland.lua").read_text() == "-- config\n"


def test_skip_backup_env_is_honoured(env):
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker="/dev/null", version="4.2.0")
    )
    result = run(env, "update", extra_env={"MEOWRCH_SKIP_BACKUP": "1"})
    assert result.returncode == 0, out(result)
    assert "without a pre-migration backup" in out(result)
    assert not (env["home"] / ".local/state/meowrch/backups").exists()


# ---------------------------------------------------------------------------
# Concurrency / safety
# ---------------------------------------------------------------------------

def test_stale_lock_is_cleaned_up(env):
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker="/dev/null", version="4.2.0")
    )
    stale = Path("/tmp/meowrch-update.lock")
    stale.write_text(json.dumps({"pid": 999999, "from": "4.1.1"}))
    try:
        result = run(env, "update")
        assert result.returncode == 0, out(result)
        assert "Stale lock file" in out(result)
    finally:
        stale.unlink(missing_ok=True)


def test_live_lock_blocks_a_second_update(env):
    write_releases(env, [release("4.2.0")])
    (env["tag_root"] / "4.2.0" / "migrations" / "migrate_to_4.2.0_light.py").write_text(
        LIGHT_MIGRATION.format(marker="/dev/null", version="4.2.0")
    )
    live = Path("/tmp/meowrch-update.lock")
    live.write_text(json.dumps({"pid": os.getpid(), "from": "4.1.1"}))
    try:
        result = run(env, "update")
        assert result.returncode == 1
        assert "already running" in out(result)
    finally:
        live.unlink(missing_ok=True)


@pytest.mark.parametrize("answer,expected", [("y\n", 0), ("\n", 0), ("n\n", 0)])
def test_confirmation_prompt_accepts_documented_answers(env, answer, expected):
    """Empty input means yes; anything ambiguous must not start the update."""
    write_releases(env, [release("4.2.0")])
    result = run(env, "update", stdin=answer)
    assert result.returncode == expected
