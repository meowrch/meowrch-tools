# shellcheck shell=bash

# Constants
readonly GITHUB_API_URL="${MEOWRCH_GITHUB_API_URL:-https://api.github.com/repos/meowrch/meowrch/releases?per_page=100}"
readonly RAW_BASE_URL="${MEOWRCH_RAW_BASE_URL:-https://raw.githubusercontent.com/meowrch/meowrch/refs/tags}"
readonly MIGRATIONS_DIR="migrations"
readonly VERSION_FILE="${MEOWRCH_VERSION_FILE:-/usr/local/share/meowrch/users/$(whoami)/version}"
readonly NOTIFICATION_STATE="$HOME/.local/state/meowrch-notifications"
readonly BACKUP_DIR="$HOME/.local/state/meowrch/backups"
readonly API_TIMEOUT=30

# Set by create_pre_migration_backup(); reported in the final summary.
PRE_MIGRATION_BACKUP=""

# Releases are fetched at most once per run and reused. The unauthenticated
# GitHub API allows 60 requests per hour per IP, and a single `status` or
# `update` run would otherwise burn through several of them.
_RELEASES_CACHE=""

# Colors
readonly GREEN='\033[0;32m'
readonly YELLOW='\033[1;33m'
readonly RED='\033[0;31m'
readonly NC='\033[0m'

# Output functions
log() {
    echo -e "${GREEN}[INFO]${NC} $1" >&2
}

warn() {
    echo -e "${YELLOW}[WARN]${NC} $1" >&2
}

error() {
    echo -e "${RED}[ERROR]${NC} $1" >&2
}

# Fetch the release list once per run.
#
# Returns non-zero when the API cannot be reached or does not answer with a
# JSON array. Callers must handle that themselves: under `set -e` a bare
# `releases=$(curl ...)` turns a flaky network into an unexplained exit code,
# which is exactly what used to happen to `check` and `status`.
fetch_releases() {
    if [[ -n "$_RELEASES_CACHE" ]]; then
        printf '%s' "$_RELEASES_CACHE"
        return 0
    fi

    local data
    if ! data=$(curl -fsSL --max-time "$API_TIMEOUT" --retry 2 --retry-delay 1 \
        "$GITHUB_API_URL" 2>/dev/null); then
        return 1
    fi

    # A captive portal or a proxy error page is still valid HTTP; make sure we
    # actually got the release array before caching it.
    if ! printf '%s' "$data" | jq -e 'type == "array"' > /dev/null 2>&1; then
        return 1
    fi

    _RELEASES_CACHE="$data"
    printf '%s' "$data"
}

# Migrations are published in two places:
#
#   1. as a GitHub release asset (how 3.x and 4.0/4.1 shipped)
#   2. committed to the release tag at migrations/migrate_to_<version>*.py
#
# The repository is checked first because a tag always exists and cannot be
# forgotten, while an asset is a manual upload step that silently leaves users
# stranded when it is missed. Release assets remain supported so older versions
# keep working.
declare -A _MIGRATION_KIND_CACHE=()

# Resolve the raw.githubusercontent URL for a migration in the release tag.
# Tags in this repository have no "v" prefix, but accept both rather than
# depending on that staying true.
resolve_repo_migration_url() {
    local version="$1"
    local kind="$2"   # "light" | "full"
    local tag candidate

    for tag in "$version" "v$version"; do
        if [[ "$kind" == "light" ]]; then
            candidate="$RAW_BASE_URL/$tag/$MIGRATIONS_DIR/migrate_to_${version}_light.py"
        else
            candidate="$RAW_BASE_URL/$tag/$MIGRATIONS_DIR/migrate_to_$version.py"
        fi
        if curl -fsI --max-time "$API_TIMEOUT" "$candidate" > /dev/null 2>&1; then
            printf '%s' "$candidate"
            return 0
        fi
    done

    return 1
}

# Report where a version's migration lives: "repo-light", "repo-full",
# "light", "full" or "none". Results are cached for the run.
migration_kind() {
    local version="$1"
    local cached="${_MIGRATION_KIND_CACHE[$version]:-}"

    if [[ -n "$cached" ]]; then
        printf '%s' "$cached"
        return 0
    fi

    local kind="" releases
    if releases=$(fetch_releases); then
        kind=$(echo "$releases" | jq -r \
            --arg version "v$version" --arg version_no_v "$version" \
            --arg light_filename "migrate_to_${version}_light.py" \
            --arg full_filename "migrate_to_$version.py" '
            .[] | select(.tag_name == $version or .tag_name == $version_no_v)
            | [.assets[].name] as $names
            | if ($names | index($light_filename)) then "light"
              elif ($names | index($full_filename)) then "full"
              else empty end' | head -n1)
    fi

    if [[ -z "$kind" ]]; then
        kind="none"
        if resolve_repo_migration_url "$version" light > /dev/null; then
            kind="repo-light"
        elif resolve_repo_migration_url "$version" full > /dev/null; then
            kind="repo-full"
        fi
    fi

    _MIGRATION_KIND_CACHE[$version]="$kind"
    printf '%s' "$kind"
}

# Get current version
get_current_version() {
    local base_dir
    base_dir=$(dirname "$VERSION_FILE")
    
    # Check for incomplete installation
    if [[ -f "$base_dir/.installing" ]]; then
        error "Previous installation was interrupted"
        error "Please complete or reinstall Meowrch before updating"
        return 1
    fi
    
    if [[ -f "$VERSION_FILE" ]]; then
        cat "$VERSION_FILE"
    else
        echo "2.0.0"  # Default
    fi
}

# Get latest version from GitHub
get_latest_version() {
    local releases
    releases=$(fetch_releases) || return 1
    # The API returns releases newest-first, but sort by version rather than
    # trusting that: a back-ported patch release is published later and would
    # otherwise be reported as the latest.
    echo "$releases" | jq -r '.[].tag_name // empty' | sed 's/^v//' | sort -V | tail -n1
}

# Find latest version with migration file
get_latest_version_with_migration() {
    local releases
    releases=$(fetch_releases) || return 1

    for version in $(echo "$releases" | jq -r '.[].tag_name' | sed 's/^v//'); do
        local migration_exists
        migration_exists=$(echo "$releases" | jq --arg version "v$version" --arg version_no_v "$version" \
            --arg full_filename "migrate_to_$version.py" \
            --arg light_filename "migrate_to_${version}_light.py" '
            .[] | select(.tag_name == $version or .tag_name == $version_no_v) | 
            .assets[] | select(.name == $full_filename or .name == $light_filename) | .name'
        )

        if [[ -n "$migration_exists" ]] || [[ "$(migration_kind "$version")" != "none" ]]; then
            echo "$version"
            return 0
        fi
    done
    
    return 1
}


# Новая функция для получения всех версий с миграциями, которые новее текущей
get_versions_with_migrations() {
    local current_version="$1"
    local target_version="${2:-}"  # Опциональная целевая версия
    
    local releases
    releases=$(fetch_releases) || return 1
    
    local versions=()
    while IFS= read -r version; do
        # Пропускаем версии старее или равные текущей
        if ! version_gt "$version" "$current_version"; then
            continue
        fi
        
        # Если указана целевая версия, пропускаем версии новее целевой
        if [[ -n "$target_version" ]] && version_gt "$version" "$target_version"; then
            continue
        fi
        
        # Проверяем наличие миграционного файла (ассет релиза или migrations/ в теге)
        local kind
        kind=$(migration_kind "$version")

        if [[ "$kind" != "none" ]]; then
            versions+=("$version")
        fi
    done < <(echo "$releases" | jq -r '.[].tag_name' | sed 's/^v//' | sort -V)

    # Print nothing at all when the list is empty: an empty array expands to no
    # arguments, and `printf '%s\n'` with no arguments still emits a blank line,
    # which callers would read as one version with an empty name.
    if [[ ${#versions[@]} -eq 0 ]]; then
        return 0
    fi
    printf '%s\n' "${versions[@]}"
}

# A new function for determining the migration type
get_migration_type() {
    local version="$1"
    local kind
    # The release list is fetched lazily inside migration_kind(); a failure here
    # must not look like "this version has no migration".
    if ! releases=$(fetch_releases); then
        return 1
    fi
    kind=$(migration_kind "$version")

    case "$kind" in
        light|repo-light)
            echo "light"
            return 0
            ;;
        full|repo-full)
            echo "full"
            return 0
            ;;
    esac

    return 1
}

# Get all releases, sorted by version
get_all_releases() {
    local releases
    releases=$(fetch_releases) || return 1
    echo "$releases" | jq -r '.[].tag_name' | sed 's/^v//' | sort -V
}

# Set version
set_version() {
    local version="$1"
    # Every step must succeed: the caller advances the chain on exit 0, so a
    # swallowed sudo failure would report "updated" while the file still held
    # the old version, and every later run would replay the same migrations.
    sudo mkdir -p "$(dirname "$VERSION_FILE")" || return 1
    # The file is kept read-only between runs, so clear the write bit before
    # rewriting it instead of relying on `tee` running as root to bypass it.
    sudo chmod u+w "$VERSION_FILE" 2>/dev/null || true
    printf '%s\n' "$version" | sudo tee "$VERSION_FILE" > /dev/null || return 1
    sudo chmod 444 "$VERSION_FILE" || return 1
    log "✅ Version updated to $version"
}

# Version comparison (v1 > v2) - returns 0 (true) only when v1 is strictly greater than v2
version_gt() {
    # Return false if versions are equal
    [[ "$1" == "$2" ]] && return 1
    # Return true if v1 > v2 (sequence is already sorted)
    printf '%s\n%s\n' "$2" "$1" | sort -V -C
}

# Show migration file contents to user
show_migration_preview() {
    local migration_file="$1"
    local version="$2"
    local filename
    filename=$(basename "$migration_file")

    log "📋 Previewing migration file $filename"
    log "💡 Use arrows to navigate, 'q' to exit preview"
    echo "" >&2
    
    # Create temporary file with header for nice display
    local temp_preview="/tmp/migration-preview-$$"
    {
        echo "==================== MIGRATION PREVIEW ===================="
        echo "File: $filename"
        echo "Version: $version"
        echo "=========================================================="
        echo ""
        cat "$migration_file"
        echo ""
        echo "=========================================================="
    } > "$temp_preview"
    
    # Show file through less with paru-like settings
    if command -v less > /dev/null 2>&1; then
        # less settings:
        # -R: display ANSI colors
        # -S: don't wrap long lines
        # -F: automatically exit if content fits on screen
        # -X: don't clear screen on exit
        # +Gg: go to end of file and show line number
        export LESS="-R -S -F -X"
        
        # Show preview through less
        less "$temp_preview"
    else
        # Fallback for systems without less
        warn "less not found, showing content through cat"
        cat "$temp_preview" >&2
    fi
    
    # Remove temporary file
    rm -f "$temp_preview"
    
    echo "" >&2
    
    # Ask user about continuing
    while true; do
        echo -ne "${YELLOW}==> Continue with migration execution? [Y/n]: ${NC}" >&2
        if ! read -r response; then
            return 1
        fi
        case "$response" in
            ""|[Yy]|[Yy][Ee][Ss])
                return 0
                ;;
            [Nn]|[Nn][Oo])
                return 1
                ;;
            *)
                echo -e "${RED}Please enter Y (yes) or N (no)${NC}" >&2
                ;;
        esac
    done
}

# Compare a downloaded release asset against the digest the GitHub API reports.
#
# The asset is a script that runs with sudo inside it, so a truncated download
# or a swapped file must not reach python3. GitHub returns "sha256:<hex>" in
# assets[].digest; older API responses omit it, in which case the check is
# skipped with a warning instead of silently passing.
verify_asset_digest() {
    local file="$1"
    local expected="$2"
    local name="$3"

    if [[ -z "$expected" || "$expected" == "null" ]]; then
        warn "GitHub reported no digest for $name — skipping integrity check"
        return 0
    fi

    local actual
    actual="sha256:$(sha256sum "$file" | awk '{print $1}')"
    if [[ "$actual" != "$expected" ]]; then
        error "Checksum mismatch for $name — refusing to run it"
        error "  expected: $expected"
        error "  actual:   $actual"
        return 1
    fi

    log "🔐 sha256 verified for $name"
}

# Back up everything a full migration rewrites, before it runs.
#
# Full migrations replace large parts of ~/.config, so a failure halfway through
# used to leave the user with a half-applied system and no way back. The
# archive lands in $BACKUP_DIR and is also kept when the migration fails.
#
# Returns 1 when the backup could not be made: the caller must abort, because
# proceeding would break the guarantee this function exists to provide.
# MEOWRCH_SKIP_BACKUP=1 opts out explicitly.
create_pre_migration_backup() {
    local version="$1"
    local stamp archive rc
    local -a targets=()
    local -a excludes=(
        "--exclude=*/Cache"
        "--exclude=*/Cache/*"
        "--exclude=*/cache"
        "--exclude=*/cache/*"
        "--exclude=*/Code Cache"
        "--exclude=*/Code Cache/*"
        "--exclude=*/CachedData"
        "--exclude=*/CachedData/*"
        "--exclude=*/GPUCache"
        "--exclude=*/GPUCache/*"
        "--exclude=*/ShaderCache"
        "--exclude=*/ShaderCache/*"
        "--exclude=*.log"
    )

    PRE_MIGRATION_BACKUP=""

    if [[ -n "${MEOWRCH_SKIP_BACKUP:-}" ]]; then
        warn "MEOWRCH_SKIP_BACKUP is set — running without a pre-migration backup"
        return 0
    fi

    [[ -d "$HOME/.config" ]] && targets+=(".config")
    [[ -d "$HOME/.local/share/pawlette" ]] && targets+=(".local/share/pawlette")
    [[ -d "$HOME/.local/state/pawlette" ]] && targets+=(".local/state/pawlette")

    if [[ ${#targets[@]} -eq 0 ]]; then
        warn "Nothing to back up — $HOME/.config is missing"
        return 0
    fi

    if ! mkdir -p "$BACKUP_DIR"; then
        error "Could not create $BACKUP_DIR"
        return 1
    fi

    stamp=$(date +%Y%m%d-%H%M%S)
    log "📦 Backing up ${targets[*]} (this can take a minute)..."

    # tar exits 1 with "file changed as we read it" on a live config tree; that
    # is expected and the archive is still usable, so tolerate it. pipefail has
    # to be relaxed or the zstd stage would mask tar's real status.
    set +o pipefail
    if command -v zstd > /dev/null 2>&1; then
        archive="$BACKUP_DIR/pre-${version}-${stamp}.tar.zst"
        tar -C "$HOME" "${excludes[@]}" --warning=no-file-changed -cf - "${targets[@]}" 2>/dev/null \
            | zstd -q -T0 -3 -o "$archive"
        rc=$?
    else
        archive="$BACKUP_DIR/pre-${version}-${stamp}.tar.gz"
        tar -C "$HOME" "${excludes[@]}" --warning=no-file-changed -czf "$archive" "${targets[@]}" 2>/dev/null
        rc=$?
    fi
    set -o pipefail

    if [[ $rc -ne 0 && $rc -ne 1 ]]; then
        error "Backup failed (tar exit $rc)"
        return 1
    fi
    if [[ ! -s "$archive" ]]; then
        error "Backup archive $archive is missing or empty"
        return 1
    fi

    PRE_MIGRATION_BACKUP="$archive"
    log "📦 Backup: $archive ($(du -h "$archive" | cut -f1))"
    return 0
}

# Download a migration script into *dest*, from the release tag or the asset.
#
# $1 version, $2 kind (light|full|repo-light|repo-full), $3 release JSON, $4 dest
download_migration() {
    local version="$1"
    local kind="$2"
    local release_data="$3"
    local dest="$4"

    local filename url digest=""
    if [[ "$kind" == "light" || "$kind" == "repo-light" ]]; then
        filename="migrate_to_${version}_light.py"
    else
        filename="migrate_to_$version.py"
    fi

    if [[ "$kind" == repo-* ]]; then
        if ! url=$(resolve_repo_migration_url "$version" "${kind#repo-}"); then
            error "Could not find $filename in the $version tag"
            return 1
        fi
        log "📥 Downloading $filename from the release tag..."
    else
        url=$(echo "$release_data" | jq -r --arg f "$filename" '.assets[] | select(.name == $f) | .browser_download_url')
        digest=$(echo "$release_data" | jq -r --arg f "$filename" '.assets[] | select(.name == $f) | .digest // empty')
        log "📥 Downloading $filename..."
    fi

    if ! curl -fL -s --retry 3 --connect-timeout 15 "$url" -o "$dest"; then
        error "Failed to download $filename"
        return 1
    fi

    # A release asset carries a digest from the API; a file fetched from an
    # immutable tag does not, so fall back to a syntax check there. Either way
    # the file must compile before anything runs it.
    if [[ -n "$digest" ]]; then
        verify_asset_digest "$dest" "$digest" "$filename" || return 1
    fi

    if ! python3 -c 'import sys; compile(open(sys.argv[1], "rb").read(), sys.argv[1], "exec")' "$dest" 2>/dev/null; then
        error "$filename is not valid Python — refusing to run it"
        return 1
    fi

    return 0
}

# Download and execute migration
run_migration() {
    local version="$1"
    local migration_type="$2"  # "full" or "light"
    local temp_dir="/tmp/meowrch-update-$version"

    # Delete the old folder if it exists
    rm -rf "$temp_dir"
    mkdir -p "$temp_dir"

    log "🔄 Checking update to version $version (type: $migration_type)..."

    # Getting the release data
    local releases release_data
    if ! releases=$(fetch_releases); then
        error "Could not reach the GitHub API — check your network and retry"
        rm -rf "$temp_dir"
        return 1
    fi
    release_data=$(echo "$releases" | jq --arg version "v$version" --arg version_no_v "$version" '.[] | select(.tag_name == $version or .tag_name == $version_no_v)')

    if [[ -z "$release_data" || "$release_data" == "null" ]]; then
        error "Release version $version not found"
        rm -rf "$temp_dir"
        return 1
    fi

    local kind
    kind=$(migration_kind "$version")
    if [[ "$kind" == "none" ]]; then
        log "📝 No migration for version $version"
        log "⏭️ Skipping this version (version NOT updated)"
        rm -rf "$temp_dir"
        return 0
    fi

    local migration_file="" run_dir="" filename=""
    local is_full=0

    case "$kind" in
        full|repo-full)
            is_full=1
            filename="migrate_to_$version.py"

            # Getting the TAR.GZ URL of the release archive
            local tarball_url
            tarball_url=$(echo "$release_data" | jq -r '.tarball_url')

            if [[ -z "$tarball_url" || "$tarball_url" == "null" ]]; then
                error "TAR.GZ archive for version $version not found"
                rm -rf "$temp_dir"
                return 1
            fi

            log "📦 Downloading TAR.GZ archive of release $version..."
            local tar_file="$temp_dir/release.tar.gz"

            # Download from the progress bar if supported
            if [[ -t 2 ]]; then
                if ! curl -fL --progress-bar --retry 3 --connect-timeout 15 "$tarball_url" -o "$tar_file"; then
                    error "Failed to download TAR.GZ archive of release"
                    rm -rf "$temp_dir"
                    return 1
                fi
            else
                if ! curl -fL -s --retry 3 --connect-timeout 15 "$tarball_url" -o "$tar_file"; then
                    error "Failed to download TAR.GZ archive of release"
                    rm -rf "$temp_dir"
                    return 1
                fi
            fi

            log "📂 Extracting archive..."
            if ! tar -xzf "$tar_file" -C "$temp_dir"; then
                error "Failed to extract TAR.GZ archive"
                rm -rf "$temp_dir"
                return 1
            fi

            # Find the extracted folder
            local extracted_dir
            extracted_dir=$(find "$temp_dir" -maxdepth 1 -type d -name "*meowrch*" ! -path "$temp_dir" | head -n1)

            if [[ -z "$extracted_dir" ]]; then
                error "Failed to find extracted release folder"
                ls -la "$temp_dir" >&2
                rm -rf "$temp_dir"
                return 1
            fi

            log "🔄 Found extracted folder: $(basename "$extracted_dir")"
            mv "$extracted_dir" "$temp_dir/meowrch"
            run_dir="$temp_dir/meowrch"
            migration_file="$run_dir/$filename"
            ;;
        *)
            filename="migrate_to_${version}_light.py"
            migration_file="$temp_dir/$filename"
            ;;
    esac

    if ! download_migration "$version" "$kind" "$release_data" "$migration_file"; then
        rm -rf "$temp_dir"
        return 1
    fi

    # Showing the migration content to the user
    if ! show_migration_preview "$migration_file" "$version"; then
        warn "Migration cancelled by user"
        rm -rf "$temp_dir"
        return 1
    fi

    # Both kinds rewrite files under ~/.config, so back it up before running.
    if ! create_pre_migration_backup "$version"; then
        error "Refusing to run a migration without a backup."
        error "Free some disk space, or set MEOWRCH_SKIP_BACKUP=1 to override."
        rm -rf "$temp_dir"
        return 1
    fi

    log "🔄 Executing $migration_type migration to version $version..."

    local migrated=1
    if [[ $is_full -eq 1 ]]; then
        # Full migrations expect the release tree as their working directory.
        (
            cd "$run_dir" && MEOWRCH_UPDATE_RUNNER=1 \
                MEOWRCH_UPDATE_BACKUP="$PRE_MIGRATION_BACKUP" MEOWRCH_UPDATE_CONFIRMED=1 \
                python3 "$filename"
        ) || migrated=0
    else
        MEOWRCH_UPDATE_RUNNER=1 \
            MEOWRCH_UPDATE_BACKUP="$PRE_MIGRATION_BACKUP" MEOWRCH_UPDATE_CONFIRMED=1 \
            python3 "$migration_file" || migrated=0
    fi

    if [[ $migrated -ne 1 ]]; then
        error "$migration_type migration to version $version failed"
        if [[ -n "$PRE_MIGRATION_BACKUP" ]]; then
            error "Restore point from before the migration: $PRE_MIGRATION_BACKUP"
        fi
        rm -rf "$temp_dir"
        return 1
    fi

    if [[ -n "$PRE_MIGRATION_BACKUP" ]]; then
        log "📦 Pre-migration backup kept at: $PRE_MIGRATION_BACKUP"
    fi

    rm -rf "$temp_dir"
    return 0
}

# Check if notification was shown for version
is_version_notified() {
    local version="$1"
    [[ -f "$NOTIFICATION_STATE" ]] && grep -q "^$version$" "$NOTIFICATION_STATE"
}

# Mark version as notified
mark_version_notified() {
    local version="$1"
    mkdir -p "$(dirname "$NOTIFICATION_STATE")"
    echo "$version" >> "$NOTIFICATION_STATE"
}

# Mark version as hidden (don't show notifications)
mark_version_hidden() {
    local version="$1"
    local hidden_file="$HOME/.local/state/meowrch-hidden"
    mkdir -p "$(dirname "$hidden_file")"
    echo "$version" >> "$hidden_file"
}

# Check if version is hidden by user
is_version_hidden() {
    local version="$1"
    local hidden_file="$HOME/.local/state/meowrch-hidden"
    [[ -f "$hidden_file" ]] && grep -q "^$version$" "$hidden_file"
}

# Start update in new terminal
open_update_terminal() {
    # Terminal list for Meowrch in order of preference
    local terminals=(
        "kitty"             # Main terminal in Meowrch
        "alacritty"         # Alternative modern
        "gnome-terminal"    # GNOME compatibility
        "xterm"             # Fallback
    )
    
    # Find available terminal
    local terminal_cmd=""
    local terminal_name=""
    for terminal in "${terminals[@]}"; do
        if command -v "$terminal" > /dev/null 2>&1; then
            terminal_name="$terminal"
            case "$terminal" in
                "kitty"|"alacritty")
                    terminal_cmd="$terminal -e"
                    ;;
                "gnome-terminal")
                    terminal_cmd="$terminal --"
                    ;;
                "xterm")
                    terminal_cmd="xterm -e"
                    ;;
            esac
            break
        fi
    done
    
    if [[ -z "$terminal_cmd" ]]; then
        error "No suitable terminal emulator found"
        log "💡 Run update manually: update-meowrch update"
        return 1
    fi
    
    log "🖥️ Opening terminal for update ($terminal_name)..."
    
    # Create temporary script for nice terminal output
    local temp_script="/tmp/meowrch-update-terminal-$$"
    local script_path
    script_path="$(command -v meowrch || echo "/usr/bin/meowrch")"
    
    # Escape script_path variable for use in heredoc
    local script_path_escaped="${script_path}"
    
    cat > "$temp_script" << 'EOF'
#!/bin/bash
set -e

# Update script path
SCRIPT_PATH="@SCRIPT_PATH@"

# Colors
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

echo -e "${BLUE}═══════════════════════════════════════════════════════════════${NC}"
echo -e "${CYAN}             🔄 MEOWRCH SYSTEM UPDATE 🔄${NC}"
echo -e "${BLUE}═══════════════════════════════════════════════════════════════${NC}"
echo ""
echo -e "${YELLOW}Starting update process...${NC}"
echo ""

# Run update
if "${SCRIPT_PATH}" update; then
    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
    echo -e "${GREEN}             ✅ UPDATE COMPLETED SUCCESSFULLY! ✅${NC}"
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${GREEN}🎉 Meowrch has been successfully updated!${NC}"
    echo -e "${YELLOW}💡 It's recommended to reboot the system to apply all changes${NC}"
else
    echo ""
    echo -e "${RED}═══════════════════════════════════════════════════════════════${NC}"
    echo -e "${RED}             ❌ UPDATE ERROR! ❌${NC}"
    echo -e "${RED}═══════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${RED}💥 An error occurred during update${NC}"
    echo -e "${YELLOW}💡 Check logs above or run '${SCRIPT_PATH} status' for diagnostics${NC}"
fi

echo ""
echo -e "${BLUE}Press Enter to close terminal...${NC}"
read

# Remove temporary script
rm -f "$0"
EOF
    
    # Replace @SCRIPT_PATH@ marker with real script path
    sed -i "s|@SCRIPT_PATH@|${script_path_escaped}|g" "$temp_script"
    
    chmod +x "$temp_script"
    
    # Run in background
    nohup $terminal_cmd bash "$temp_script" > /dev/null 2>&1 &
    
    log "✅ Terminal with update started"
}

notify_user() {
    local latest_version="$1"
    local current_version="$2"
    
    # Determine icon
    local icon_arg=""
    if [[ -f "/usr/share/pixmaps/meowrch-logo.png" ]]; then
        icon_arg="-i /usr/share/pixmaps/meowrch-logo.png"
    else
        icon_arg="-i software-update-available"
    fi
    
    # Desktop notification with buttons
    if command -v notify-send > /dev/null 2>&1; then
        # Check action support in notify-send
        if notify-send --help 2>/dev/null | grep -q -- "--action"; then
            # Modern version with button support
            local result
            result=$(notify-send \
                --app-name="Meowrch" \
                "New version available!" \
                "Version $latest_version is ready to install.\nTo update run: update-meowrch update" \
                $icon_arg \
                --urgency="critical" \
                --expire-time=0 \
                --action="update=Update now" \
                --action="hide=Don't show again" \
                --action="later=Remind later" 2>/dev/null || echo "")
            
            # Handle user response
            case "$result" in
                "update")
                    log "🚀 User started update from notification"
                    open_update_terminal
                    ;;
                "hide")
                    log "🔕 User hid notifications for version $latest_version"
                    mark_version_hidden "$latest_version"
                    ;;
                "later"|"")
                    log "⏰ User postponed update"
                    ;;
            esac
        else
            # Simple notification without buttons
            notify-send \
                --app-name="Meowrch" \
                "🔄 New Meowrch version!" \
                "Version $latest_version available (current: $current_version)\n\nTo update: update-meowrch update" \
                $icon_arg \
                --urgency="critical" \
                --expire-time=0
        fi
    fi
    
    log "🆕 New version available: $latest_version (current: $current_version)"
    log "💡 To update use: update-meowrch update"
}

check_update() {
    local current_version
    if ! current_version=$(get_current_version); then
        return 1
    fi
    
    log "Checking for updates... (current version: $current_version)"
    
    local latest_with_migration
    # A missed check (no network yet, GitHub down) is not a failure of the
    # system: the timer runs again on the next boot. Report it and exit cleanly
    # instead of leaving a broken unit behind.
    if ! latest_with_migration=$(get_latest_version_with_migration); then
        warn "Could not reach the GitHub API — skipping this update check"
        return 0
    fi
    
    if [[ -z "$latest_with_migration" ]]; then
        log "✅ No updates available (no versions with migration files)"
        return 0
    fi
    
    # Only notify if there's a newer version available
    if version_gt "$latest_with_migration" "$current_version"; then
        # Check if version is hidden by user
        if is_version_hidden "$latest_with_migration"; then
            log "ℹ️ Notifications for version $latest_with_migration are hidden by user"
            return 0
        fi
        
        # Check if notification was already shown (but only if not hidden)
        if is_version_notified "$latest_with_migration"; then
            # Show notification again, as user didn't hide it
            log "🔄 Showing repeated notification for version $latest_with_migration"
            notify_user "$latest_with_migration" "$current_version"
        else
            # First time showing notification
            log "🆕 Showing notification about new version $latest_with_migration"
            notify_user "$latest_with_migration" "$current_version"
            mark_version_notified "$latest_with_migration"
        fi
    else
        log "✅ You have the latest available version ($current_version)"
    fi
}

# Show current version status
show_status() {
    local current_version
    if ! current_version=$(get_current_version); then
        return 1
    fi
    local latest_version
    if ! latest_version=$(get_latest_version); then
        warn "Could not reach the GitHub API — showing local state only"
        log "📋 Current version: $current_version"
        return 1
    fi

    log "📋 Current version: $current_version"
    log "📋 Latest version on GitHub: $latest_version"
    
    # Showing the available migrations
    local -a available_versions=()
    local available_list
    if ! available_list=$(get_versions_with_migrations "$current_version"); then
        warn "Could not reach the GitHub API — showing local state only"
        return 1
    fi
    if [[ -n "$available_list" ]]; then
        mapfile -t available_versions <<< "$available_list"
    fi
    
    if [[ ${#available_versions[@]} -gt 0 ]]; then
        log "🔄 Available migrations:"
        for version in "${available_versions[@]}"; do
            local migration_type
            migration_type=$(get_migration_type "$version")
            log "   - $version ($migration_type)"
        done
        log "💡 To update use: update-meowrch update [version]"
    elif version_gt "$latest_version" "$current_version"; then
        # The release exists but carries no migration asset: `update` would have
        # nothing to run, so say so plainly instead of claiming we are current.
        warn "Version $latest_version is published without a migration script"
        warn "There is nothing for update-meowrch to run — check the release notes"
    else
        log "✅ You have the latest version"
    fi
    
    # Showing the update chain to the latest version
    local -a update_chain=()
    local chain_list
    if chain_list=$(get_versions_with_migrations "$current_version" "$latest_version") \
        && [[ -n "$chain_list" ]]; then
        mapfile -t update_chain <<< "$chain_list"
        local chain="$current_version"
        for version in "${update_chain[@]}"; do
            chain+=" → $version"
        done
        log "📈 Update path to latest: $chain"
    fi
}

# Perform update
perform_update() {
    if [[ "$EUID" -eq 0 ]]; then
        error "This command cannot be run as root or with sudo privileges."
        error "Please run without sudo to update for your user account."
        exit 1
    fi

    while true; do
        echo -ne "${YELLOW}==> Are you sure you want to update? [Y/n]: ${NC}" >&2
        if ! read -r response; then
            echo -e "${RED}No input available; update cancelled${NC}" >&2
            return 1
        fi
        case "$response" in
            ""|[Yy]|[Yy][Ee][Ss])
                break
                ;;
            [Nn]|[Nn][Oo])
                echo -e "${RED}Update cancelled${NC}" >&2
                return 0
                ;;
            *)
                echo -e "${RED}Please enter Y (yes) or N (no)${NC}" >&2
                ;;
        esac
    done

    local target_version="${1:-}"  # Optional target version
    
    local current_version
    if ! current_version=$(get_current_version); then
        return 1
    fi

    # Lock file management
    local lock_file="/tmp/meowrch-update.lock"
    if [[ -f "$lock_file" ]]; then
        local existing_pid
        existing_pid=$(jq -r '.pid' "$lock_file" 2>/dev/null || echo "")
        if [[ -n "$existing_pid" ]] && kill -0 "$existing_pid" 2>/dev/null; then
            error "Update is already running (PID: $existing_pid)"
            return 1
        fi
        warn "Stale lock file found, cleaning up"
        rm -f "$lock_file"
    fi

    printf '{"pid":%d,"from":"%s","target":"%s","start":"%s"}\n' \
        "$$" "$current_version" "${target_version:-latest}" "$(date -Iseconds)" \
        > "$lock_file"
    # Expand the path now, not when the trap fires: lock_file is local to this
    # function and is gone by the time the EXIT trap runs.
    # shellcheck disable=SC2064
    trap "rm -f '$lock_file'" EXIT
    trap "exit 130" INT TERM

    local -a versions_to_update=()
    local chain
    # Network trouble here is a hard stop: without the release list there is no
    # way to tell "already current" from "cannot reach GitHub".
    if ! chain=$(get_versions_with_migrations "$current_version" "$target_version"); then
        error "Could not reach the GitHub API — update aborted"
        return 1
    fi
    if [[ -n "$chain" ]]; then
        mapfile -t versions_to_update <<< "$chain"
    fi
    
    if [[ ${#versions_to_update[@]} -eq 0 ]]; then
        if [[ -n "$target_version" ]]; then
            warn "No available migrations from $current_version to $target_version"
        else
            warn "No available migrations from current version $current_version"
        fi
        return 0
    fi
    
    if [[ -n "$target_version" ]]; then
        log "🔄 Updating from $current_version to $target_version via ${#versions_to_update[@]} step(s)"
    else
        log "🔄 Updating from $current_version to latest version via ${#versions_to_update[@]} step(s)"
    fi
    
    log "📋 Update chain: ${versions_to_update[*]}"
    
    # We perform migrations in order
    for version in "${versions_to_update[@]}"; do
        local migration_type
        migration_type=$(get_migration_type "$version")
        
        if [[ -z "$migration_type" ]]; then
            error "No migration found for version $version"
            return 1
        fi
        
        log "🔜 Next: $current_version → $version ($migration_type migration)"
        
        if ! run_migration "$version" "$migration_type"; then
            error "❌ Migration to $version failed"
            return 1
        fi

        if ! set_version "$version"; then
            error "Could not record version $version; stopping here so the next run retries it"
            return 1
        fi
        current_version="$version"
    done
}

# ──────────────────────────────────────────────────────────────────────────────
# Dispatcher interface (sourced by /usr/bin/meowrch)
# ──────────────────────────────────────────────────────────────────────────────

meowrch_update_usage() {
    cat <<'USAGE'
Usage: meowrch update [version]
       meowrch update check
       meowrch update status

  update [version]   Update to the latest release, or to <version>
  update check       Check for updates and notify if one is available
  update status      Show the installed version and the update chain

Environment:
  MEOWRCH_SKIP_BACKUP=1   Skip the snapshot taken before an update
USAGE
}

meowrch_update_update() {
    local target="${1:-}"
    case "$target" in
        "")             perform_update "" ;;
        check)          check_update ;;
        status)         show_status ;;
        open-terminal)  open_update_terminal ;;
        -h|--help|help) meowrch_update_usage; return 0 ;;
        *)
            # Anything else must look like a version. Passing an arbitrary word
            # through would leave the chain unbounded, because every version
            # sorts below a non-numeric string.
            if [[ ! "$target" =~ ^v?[0-9]+(\.[0-9]+)*$ ]]; then
                error "Not a Meowrch version: $target"
                meowrch_update_usage >&2
                return 2
            fi
            perform_update "${target#v}"
            ;;
    esac
}

meowrch_update_check() {
    check_update
}

meowrch_update_status() {
    show_status
}

meowrch_update_open-terminal() {
    open_update_terminal
}
