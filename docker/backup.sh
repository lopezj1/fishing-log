#!/usr/bin/env bash
# =============================================================================
# fishing-log Backup Script (#64)
# =============================================================================
# Backs up everything needed for a full fishing-log restore to a NAS via
# rsync/SSH. Safe to run while the bot is running: nothing is stopped.
#
# What gets backed up:
#   - SQLite database: consistent online copy (Python sqlite3 backup API) of
#     the bind-mounted DB, checked with PRAGMA integrity_check, gzip'd
#   - Data files (tar.gz of the data dir without the DB and cache/):
#     photos/, fits/, spots.json, glossary.json, eval/, ...
#   - Config files: docker/compose.yml, .env (and docker/.env if present)
#   - SHA-256 manifest of all backup files
#
# Usage:
#   bash docker/backup.sh [OPTIONS]
#
# Options:
#   --data-dir PATH     Host data directory holding fishing_log.db
#                       (default: FISHING_LOG_HOST_DATA_DIR from the shell or
#                       docker/.env (absolute path), else <repo>/data: the same
#                       directory docker/compose.yml mounts at /data)
#   --dest-ip IP        NAS IP address (default: 172.16.60.177)
#   --dest-path PATH    Remote destination path (default: backups/fishing-log)
#                       Relative paths are relative to the SSH user's home directory.
#   --ssh-user USER     SSH username on the NAS (default: jlopez)
#   --ssh-key PATH      Path to SSH private key (default: ~/.ssh/vikunja_backup_ed25519)
#   --ssh-port PORT     SSH port (default: 22)
#   --keep N            Number of backups to keep on the NAS (default: 7).
#                       Older ones are pruned only after the current backup is
#                       verified on the NAS (rsync checksum comparison).
#   --local-dir DIR     Write the backup to DIR/TIMESTAMP instead of the NAS
#                       (no SSH, no prune). For testing.
#   -h, --help          Show this help message
#
# Prerequisites:
#   - python3 (with the sqlite3 module), gzip, tar, sha256sum, rsync, ssh
#   - SSH key-based auth configured on the NAS for the SSH user
#
# Cron (nightly at 03:30):
#   30 3 * * * bash /home/lopezj1/coding_projects/fishing-log/docker/backup.sh >> ~/fishing-log-backup.log 2>&1
#
# Restore test (pull the latest backup, verify it, open it read-only):
#   bash docker/restore-test.sh
#
# Restore procedure (see docs/deploy.md), from the repo root, TIMESTAMP being
# a folder under backups/fishing-log on the NAS:
#   1. Stop the bot:
#      docker compose -f docker/compose.yml stop bot
#
#   2. Pull and verify the backup:
#      mkdir -p /tmp/fl-restore
#      rsync -avz -e "ssh -i ~/.ssh/vikunja_backup_ed25519" \
#        jlopez@172.16.60.177:backups/fishing-log/TIMESTAMP/ /tmp/fl-restore/
#      (cd /tmp/fl-restore && sed '1,/^## SHA-256/d' MANIFEST.txt | sha256sum -c)
#
#   3. Database (keep the old one aside; remove a stale rollback journal):
#      mv data/fishing_log.db data/fishing_log.db.before-restore
#      rm -f data/fishing_log.db-journal data/fishing_log.db-wal data/fishing_log.db-shm
#      gunzip -c /tmp/fl-restore/fishing_log_TIMESTAMP.db.gz > data/fishing_log.db
#
#   4. Data files (photos, spots.json, FIT files, ...):
#      tar -xzf /tmp/fl-restore/data_files_TIMESTAMP.tar.gz -C data/
#
#   5. Config, if lost: copy /tmp/fl-restore/config/.env to the repo root
#      (chmod 600) and compare config/compose.yml with docker/compose.yml.
#
#   6. Start the bot and check it:
#      docker compose -f docker/compose.yml up -d
#      docker compose -f docker/compose.yml logs -f bot
# =============================================================================

# Remote paths are meant to expand locally into the ssh command line.
# shellcheck disable=SC2029
set -euo pipefail
IFS=$'\n\t'

# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
readonly REPO_DIR="${SCRIPT_DIR%/*}"

# Same lookup as docker/compose.yml: shell, then docker/.env, then <repo>/data.
if [[ -z "${FISHING_LOG_HOST_DATA_DIR:-}" && -f "${SCRIPT_DIR}/.env" ]]; then
    FISHING_LOG_HOST_DATA_DIR="$(sed -n 's/^FISHING_LOG_HOST_DATA_DIR=//p' "${SCRIPT_DIR}/.env" | tail -n 1)"
fi
readonly DEFAULT_DATA_DIR="${FISHING_LOG_HOST_DATA_DIR:-${REPO_DIR}/data}"
readonly DEFAULT_DEST_IP="172.16.60.177"
readonly DEFAULT_DEST_PATH="backups/fishing-log"
readonly DEFAULT_SSH_USER="jlopez"
readonly DEFAULT_SSH_KEY="${HOME}/.ssh/vikunja_backup_ed25519"
readonly DEFAULT_SSH_PORT="22"
readonly DEFAULT_KEEP="7"

readonly DB_NAME="fishing_log.db"
readonly BOT_CONTAINER="fishing-log-bot-1"

TIMESTAMP="$(date '+%Y-%m-%d_%H-%M-%S')"
readonly TIMESTAMP
TEMP_DIR="$(mktemp -d /tmp/fishing-log-backup-XXXXXX)"
readonly TEMP_DIR
readonly STAGE_DIR="${TEMP_DIR}/stage"
readonly DB_BACKUP="fishing_log_${TIMESTAMP}.db.gz"
readonly FILES_BACKUP="data_files_${TIMESTAMP}.tar.gz"

# -----------------------------------------------------------------------------
# Logging
# -----------------------------------------------------------------------------
log() {
    local level="$1"; shift
    printf '[%s] [%-5s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "${level}" "$*" >&2
}
info()  { log "INFO"  "$@"; }
warn()  { log "WARN"  "$@"; }
error() { log "ERROR" "$@"; exit 1; }

# -----------------------------------------------------------------------------
# Cleanup (registered as trap)
# -----------------------------------------------------------------------------
STARTED=0

cleanup() {
    local exit_code=$?

    if [[ -d "${TEMP_DIR}" ]]; then
        rm -rf "${TEMP_DIR}"
        (( STARTED )) && info "Removed temp directory"
    fi

    if (( ! STARTED )); then
        return
    elif [[ $exit_code -ne 0 ]]; then
        warn "Backup FAILED with exit code ${exit_code}"
    else
        info "Backup completed successfully"
    fi
}

trap cleanup EXIT INT TERM

# -----------------------------------------------------------------------------
# Usage
# -----------------------------------------------------------------------------
usage() {
    sed -n '/^# Usage:/,/^# =====/p' "${BASH_SOURCE[0]}" \
        | grep '^#' \
        | sed 's/^# \{0,1\}//'
}

# -----------------------------------------------------------------------------
# Argument parsing
# -----------------------------------------------------------------------------
DATA_DIR="${DEFAULT_DATA_DIR}"
DEST_IP="${DEFAULT_DEST_IP}"
DEST_PATH="${DEFAULT_DEST_PATH}"
SSH_USER="${DEFAULT_SSH_USER}"
SSH_KEY="${DEFAULT_SSH_KEY}"
SSH_PORT="${DEFAULT_SSH_PORT}"
KEEP="${DEFAULT_KEEP}"
LOCAL_DIR=""

need_arg() { [[ $# -ge 2 && -n "$2" ]] || error "$1 needs a value (use --help for usage)"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --data-dir)  need_arg "$@"; DATA_DIR="$2";  shift 2 ;;
        --dest-ip)   need_arg "$@"; DEST_IP="$2";   shift 2 ;;
        --dest-path) need_arg "$@"; DEST_PATH="$2"; shift 2 ;;
        --ssh-user)  need_arg "$@"; SSH_USER="$2";  shift 2 ;;
        --ssh-key)   need_arg "$@"; SSH_KEY="$2";   shift 2 ;;
        --ssh-port)  need_arg "$@"; SSH_PORT="$2";  shift 2 ;;
        --keep)      need_arg "$@"; KEEP="$2";      shift 2 ;;
        --local-dir) need_arg "$@"; LOCAL_DIR="$2"; shift 2 ;;
        -h|--help)   usage; exit 0 ;;
        *) error "Unknown argument: $1  (use --help for usage)" ;;
    esac
done

[[ "${KEEP}" =~ ^[1-9][0-9]*$ ]] || error "--keep must be a positive integer (got: ${KEEP})"

readonly DB_PATH="${DATA_DIR}/${DB_NAME}"
readonly REMOTE_BACKUP_DIR="${DEST_PATH}/${TIMESTAMP}"
readonly SSH_DEST="${SSH_USER}@${DEST_IP}"
# Array avoids IFS=$'\n\t' breaking word-splitting of a plain string variable
SSH_OPTS=(-i "${SSH_KEY}" -p "${SSH_PORT}" -o BatchMode=yes -o StrictHostKeyChecking=accept-new)
# rsync's --rsh is a plain string; SSH key paths won't contain spaces.
readonly RSH_CMD="ssh -i ${SSH_KEY} -p ${SSH_PORT} -o BatchMode=yes -o StrictHostKeyChecking=accept-new"

human_size() { numfmt --to=iec --suffix=B "$(stat -c %s "$1")"; }

# -----------------------------------------------------------------------------
# Dependency checks
# -----------------------------------------------------------------------------
check_deps() {
    local missing=()

    for cmd in python3 rsync ssh sha256sum gzip tar numfmt; do
        command -v "$cmd" &>/dev/null || missing+=("$cmd")
    done

    if [[ ${#missing[@]} -gt 0 ]]; then
        error "Missing required commands: ${missing[*]}
       Install with: apt install python3 rsync openssh-client"
    fi

    python3 -c 'import sqlite3' 2>/dev/null \
        || error "python3 has no sqlite3 module"

    [[ -f "${DB_PATH}" ]] \
        || error "Database not found: ${DB_PATH} (use --data-dir or FISHING_LOG_HOST_DATA_DIR)"

    # Verify SSH key exists
    if [[ -z "${LOCAL_DIR}" && ! -f "${SSH_KEY}" ]]; then
        error "SSH key not found: ${SSH_KEY}
       Specify a key with --ssh-key, or generate one with: ssh-keygen -t ed25519"
    fi

    # Informational only: the online copy works whether or not the bot runs,
    # and a stopped bot should not stop the backups.
    local state
    state=$(docker inspect --format '{{.State.Status}}' "${BOT_CONTAINER}" 2>/dev/null || true)
    if [[ "${state}" != "running" ]]; then
        warn "Bot container ${BOT_CONTAINER} is not running (state: ${state:-not found}); backing up anyway"
    fi

    info "Dependency checks passed"
}

# -----------------------------------------------------------------------------
# SSH connectivity check and remote directory creation
# -----------------------------------------------------------------------------
prepare_remote() {
    if [[ -n "${LOCAL_DIR}" ]]; then
        mkdir -p "${LOCAL_DIR}/${TIMESTAMP}" || error "Cannot create ${LOCAL_DIR}/${TIMESTAMP}"
        info "Local destination ready: ${LOCAL_DIR}/${TIMESTAMP}"
        return
    fi

    info "Testing SSH connectivity to ${SSH_DEST}:${SSH_PORT}"

    ssh "${SSH_OPTS[@]}" "${SSH_DEST}" "mkdir -p '${REMOTE_BACKUP_DIR}/config'" \
        || error "Cannot connect to ${SSH_DEST} or create remote directory '${REMOTE_BACKUP_DIR}'.
       Check: NAS is reachable (ping ${DEST_IP}), SSH key is authorized on NAS,
              SSH user '${SSH_USER}' exists, destination path is writable."

    info "Remote directory ready: ${SSH_DEST}:${REMOTE_BACKUP_DIR}"
}

# -----------------------------------------------------------------------------
# SQLite online backup + integrity check
# -----------------------------------------------------------------------------
DB_STATS=""

backup_sqlite() {
    local copy="${TEMP_DIR}/${DB_NAME}"
    local gz="${STAGE_DIR}/${DB_BACKUP}"
    info "Copying ${DB_PATH} with the SQLite online backup API"

    # The backup API copies a consistent snapshot while the bot keeps running
    # (it retries if a writer holds the lock). Then check the copy, not the source.
    DB_STATS=$(python3 - "${DB_PATH}" "${copy}" <<'PY'
import sqlite3
import sys
from pathlib import Path

src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(Path(src_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
dst = sqlite3.connect(dst_path)
src.backup(dst)
src.close()

result = [row[0] for row in dst.execute("PRAGMA integrity_check")]
if result != ["ok"]:
    sys.exit("integrity_check failed: " + "; ".join(result[:20]))
version = dst.execute("PRAGMA user_version").fetchone()[0]
trips = dst.execute("SELECT count(*) FROM trips").fetchone()[0]
obs = dst.execute("SELECT count(*) FROM observations").fetchone()[0]
dst.close()
print(f"schema version {version}, {trips} trips, {obs} observations, integrity_check ok")
PY
    ) || error "SQLite backup or integrity check failed"
    info "Database copy verified: ${DB_STATS}"

    gzip -9 -c "${copy}" > "${gz}" || error "gzip of the database copy failed"
    gzip -t "${gz}" || error "gzip test of ${DB_BACKUP} failed"
    rm -f "${copy}"

    info "Database backup complete ($(human_size "${gz}"))"
}

# -----------------------------------------------------------------------------
# Data files archive (everything but the DB and the re-fetchable cache)
# -----------------------------------------------------------------------------
backup_data_files() {
    local tar_file="${STAGE_DIR}/${FILES_BACKUP}"
    info "Archiving data files from ${DATA_DIR}"

    # Exit code 1 means a file changed while being read (e.g. a photo arriving);
    # the archive is still usable, and the next night catches up.
    local rc=0
    tar -czf "${tar_file}" -C "${DATA_DIR}" \
        --exclude="./${DB_NAME}" --exclude="./${DB_NAME}-*" --exclude="./cache" \
        --warning=no-file-changed . \
        || rc=$?
    if (( rc == 1 )); then
        warn "Some data files changed while archiving"
    elif (( rc != 0 )); then
        error "Failed to archive ${DATA_DIR}"
    fi

    info "Data files archive complete ($(human_size "${tar_file}"))"
}

# -----------------------------------------------------------------------------
# Config files
# -----------------------------------------------------------------------------
backup_configs() {
    info "Copying configuration files"
    local config_dir="${STAGE_DIR}/config"
    local src dest

    for pair in "docker/compose.yml:compose.yml" ".env:.env" "docker/.env:docker.env"; do
        src="${REPO_DIR}/${pair%%:*}"
        dest="${config_dir}/${pair##*:}"
        if [[ -f "${src}" ]]; then
            cp "${src}" "${dest}" || error "Failed to stage ${pair%%:*}"
            info "Staged ${pair%%:*}"
        elif [[ "${pair}" != docker/.env:* ]]; then
            warn "Config file not found, skipping: ${pair%%:*}"
        fi
    done
    # .env holds the bot token and API key
    chmod 600 "${config_dir}/.env" "${config_dir}/docker.env" 2>/dev/null || true
}

# -----------------------------------------------------------------------------
# Manifest and checksums
# -----------------------------------------------------------------------------
write_manifest() {
    local manifest="${STAGE_DIR}/MANIFEST.txt"
    info "Writing manifest and SHA-256 checksums"

    {
        printf '# fishing-log Backup Manifest\n'
        printf 'Timestamp:     %s\n' "${TIMESTAMP}"
        printf 'Host:          %s\n' "$(hostname)"
        printf 'Database:      %s\n' "${DB_PATH}"
        printf 'DB check:      %s\n' "${DB_STATS}"
        if [[ -n "${LOCAL_DIR}" ]]; then
            printf 'Destination:   %s\n\n' "${LOCAL_DIR}/${TIMESTAMP}"
        else
            printf 'Destination:   %s:%s\n\n' "${SSH_DEST}" "${REMOTE_BACKUP_DIR}"
        fi
        printf '## SHA-256 Checksums\n'
        find "${STAGE_DIR}" -type f ! -name 'MANIFEST.txt' \
            | sort \
            | xargs sha256sum \
            | sed "s|${STAGE_DIR}/||"
    } > "${manifest}"

    info "Manifest written"
}

# -----------------------------------------------------------------------------
# Rsync staged files to NAS
# -----------------------------------------------------------------------------
copy_to_nas() {
    if [[ -n "${LOCAL_DIR}" ]]; then
        rsync -a "${STAGE_DIR}/" "${LOCAL_DIR}/${TIMESTAMP}/" || error "Local copy failed"
        info "Copied backup to ${LOCAL_DIR}/${TIMESTAMP}"
        return
    fi

    info "Transferring backup to ${SSH_DEST}:${REMOTE_BACKUP_DIR}"

    rsync -avz --rsh="${RSH_CMD}" \
        "${STAGE_DIR}/" \
        "${SSH_DEST}:${REMOTE_BACKUP_DIR}/" \
    || error "rsync transfer failed"

    info "Transfer complete"
}

# -----------------------------------------------------------------------------
# Verify the NAS copy: an rsync checksum dry run lists any file that differs
# -----------------------------------------------------------------------------
verify_remote() {
    [[ -n "${LOCAL_DIR}" ]] && return

    info "Verifying the backup on the NAS (checksums)"

    ssh "${SSH_OPTS[@]}" "${SSH_DEST}" \
        "test -s '${REMOTE_BACKUP_DIR}/${DB_BACKUP}' && test -s '${REMOTE_BACKUP_DIR}/MANIFEST.txt'" \
        || error "Current backup not found on NAS, skipping prune"

    local differ
    differ=$(rsync -rc --dry-run --out-format='%n' --rsh="${RSH_CMD}" \
        "${STAGE_DIR}/" "${SSH_DEST}:${REMOTE_BACKUP_DIR}/" | grep -v '/$' || true)
    [[ -z "${differ}" ]] || error "Files differ on the NAS, skipping prune: ${differ}"

    info "NAS copy verified"
}

# -----------------------------------------------------------------------------
# Prune old backups on the NAS, keeping the newest ${KEEP}
# -----------------------------------------------------------------------------
prune_remote() {
    if [[ -n "${LOCAL_DIR}" ]]; then
        info "Local mode: not pruning"
        return
    fi

    info "Pruning old backups on NAS (keeping newest ${KEEP})"

    # Only touch directories named like our timestamps
    local dirs
    dirs=$(ssh "${SSH_OPTS[@]}" "${SSH_DEST}" "ls -1 '${DEST_PATH}'" \
        | grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}$' \
        | sort) || error "Could not list ${DEST_PATH} on NAS"

    local total
    total=$(printf '%s\n' "${dirs}" | grep -c . || true)
    if (( total <= KEEP )); then
        info "Nothing to prune (${total} backups on NAS)"
        return
    fi

    local d
    for d in $(printf '%s\n' "${dirs}" | head -n "$(( total - KEEP ))"); do
        [[ "${d}" == "${TIMESTAMP}" ]] && continue
        ssh "${SSH_OPTS[@]}" "${SSH_DEST}" "rm -rf -- '${DEST_PATH}/${d}'" \
            || error "Failed to remove ${DEST_PATH}/${d}"
        info "Removed old backup ${d}"
    done

    info "Prune complete ($(( total - KEEP )) removed, ${KEEP} kept)"
}

# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------
main() {
    STARTED=1
    info "=== fishing-log Backup Starting: ${TIMESTAMP} ==="
    info "Source: ${DATA_DIR}"
    if [[ -n "${LOCAL_DIR}" ]]; then
        info "Destination: ${LOCAL_DIR}/${TIMESTAMP} (local)"
    else
        info "Destination: ${SSH_DEST}:${REMOTE_BACKUP_DIR}"
    fi

    mkdir -p "${STAGE_DIR}/config"

    check_deps
    prepare_remote
    backup_sqlite
    backup_data_files
    backup_configs
    write_manifest
    copy_to_nas
    verify_remote
    prune_remote

    info "=== fishing-log Backup Complete ==="
}

main "$@"
