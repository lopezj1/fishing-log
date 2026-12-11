#!/usr/bin/env bash
# =============================================================================
# fishing-log Restore Test (#64)
# =============================================================================
# Pulls a backup made by docker/backup.sh from the NAS into a temp directory
# and checks that it restores, without touching the live data or the bot:
#   - SHA-256 checksums against MANIFEST.txt
#   - gzip/tar archives readable
#   - PRAGMA integrity_check on the decompressed database
#   - opens the database read-only and counts trips and observations
#
# Usage:
#   bash docker/restore-test.sh [OPTIONS]
#
# Options:
#   --timestamp TS      Backup to test (folder name, e.g. 2026-12-11_03-30-00).
#                       Default: the newest one.
#   --from DIR          Test a local backup folder (DIR holds TIMESTAMP folders,
#                       e.g. backup.sh --local-dir) instead of pulling from the NAS
#   --dest-ip IP        NAS IP address (default: 172.16.60.177)
#   --dest-path PATH    Remote backup path (default: backups/fishing-log)
#   --ssh-user USER     SSH username on the NAS (default: jlopez)
#   --ssh-key PATH      Path to SSH private key (default: ~/.ssh/vikunja_backup_ed25519)
#   --ssh-port PORT     SSH port (default: 22)
#   --keep-files        Keep the restored files and print where they are
#   -h, --help          Show this help message
# =============================================================================

# Remote paths are meant to expand locally into the ssh command line.
# shellcheck disable=SC2029
set -euo pipefail
IFS=$'\n\t'

# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------
readonly DEFAULT_DEST_IP="172.16.60.177"
readonly DEFAULT_DEST_PATH="backups/fishing-log"
readonly DEFAULT_SSH_USER="jlopez"
readonly DEFAULT_SSH_KEY="${HOME}/.ssh/vikunja_backup_ed25519"
readonly DEFAULT_SSH_PORT="22"
readonly TS_PATTERN='^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}$'

TEMP_DIR="$(mktemp -d /tmp/fishing-log-restore-test-XXXXXX)"
readonly TEMP_DIR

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
KEEP_FILES=0
STARTED=0

cleanup() {
    local exit_code=$?

    if [[ -d "${TEMP_DIR}" ]]; then
        if (( KEEP_FILES && STARTED )); then
            info "Restored files kept in ${TEMP_DIR}"
        else
            rm -rf "${TEMP_DIR}"
            (( STARTED )) && info "Removed temp directory"
        fi
    fi

    if [[ $exit_code -ne 0 ]]; then
        warn "Restore test FAILED with exit code ${exit_code}"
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
TIMESTAMP=""
FROM_DIR=""
DEST_IP="${DEFAULT_DEST_IP}"
DEST_PATH="${DEFAULT_DEST_PATH}"
SSH_USER="${DEFAULT_SSH_USER}"
SSH_KEY="${DEFAULT_SSH_KEY}"
SSH_PORT="${DEFAULT_SSH_PORT}"

need_arg() { [[ $# -ge 2 && -n "$2" ]] || error "$1 needs a value (use --help for usage)"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --timestamp) need_arg "$@"; TIMESTAMP="$2"; shift 2 ;;
        --from)      need_arg "$@"; FROM_DIR="$2";  shift 2 ;;
        --dest-ip)   need_arg "$@"; DEST_IP="$2";   shift 2 ;;
        --dest-path) need_arg "$@"; DEST_PATH="$2"; shift 2 ;;
        --ssh-user)  need_arg "$@"; SSH_USER="$2";  shift 2 ;;
        --ssh-key)   need_arg "$@"; SSH_KEY="$2";   shift 2 ;;
        --ssh-port)  need_arg "$@"; SSH_PORT="$2";  shift 2 ;;
        --keep-files) KEEP_FILES=1; shift ;;
        -h|--help)   usage; exit 0 ;;
        *) error "Unknown argument: $1  (use --help for usage)" ;;
    esac
done

if [[ -n "${TIMESTAMP}" && ! "${TIMESTAMP}" =~ ${TS_PATTERN} ]]; then
    error "--timestamp must look like 2026-12-11_03-30-00 (got: ${TIMESTAMP})"
fi

readonly SSH_DEST="${SSH_USER}@${DEST_IP}"
SSH_OPTS=(-i "${SSH_KEY}" -p "${SSH_PORT}" -o BatchMode=yes -o StrictHostKeyChecking=accept-new)
readonly RSH_CMD="ssh -i ${SSH_KEY} -p ${SSH_PORT} -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
readonly RESTORE_DIR="${TEMP_DIR}/backup"

# -----------------------------------------------------------------------------
# Dependency checks
# -----------------------------------------------------------------------------
check_deps() {
    local missing=()

    for cmd in python3 rsync ssh sha256sum gzip tar; do
        command -v "$cmd" &>/dev/null || missing+=("$cmd")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        error "Missing required commands: ${missing[*]}"
    fi

    if [[ -z "${FROM_DIR}" && ! -f "${SSH_KEY}" ]]; then
        error "SSH key not found: ${SSH_KEY} (use --ssh-key)"
    fi
}

# -----------------------------------------------------------------------------
# Pick and fetch the backup
# -----------------------------------------------------------------------------
list_backups() {
    if [[ -n "${FROM_DIR}" ]]; then
        ls -1 "${FROM_DIR}"
    else
        ssh "${SSH_OPTS[@]}" "${SSH_DEST}" "ls -1 '${DEST_PATH}'"
    fi
}

fetch_backup() {
    if [[ -z "${TIMESTAMP}" ]]; then
        TIMESTAMP=$(list_backups | grep -E "${TS_PATTERN}" | sort | tail -n 1) \
            || error "No backups found in ${FROM_DIR:-${SSH_DEST}:${DEST_PATH}}"
    fi
    info "Testing backup ${TIMESTAMP}"

    if [[ -n "${FROM_DIR}" ]]; then
        [[ -d "${FROM_DIR}/${TIMESTAMP}" ]] || error "Not found: ${FROM_DIR}/${TIMESTAMP}"
        rsync -a "${FROM_DIR}/${TIMESTAMP}/" "${RESTORE_DIR}/" || error "Local copy failed"
    else
        rsync -az --rsh="${RSH_CMD}" \
            "${SSH_DEST}:${DEST_PATH}/${TIMESTAMP}/" "${RESTORE_DIR}/" \
            || error "rsync from ${SSH_DEST}:${DEST_PATH}/${TIMESTAMP} failed"
    fi
    info "Fetched backup into ${RESTORE_DIR}"
}

# -----------------------------------------------------------------------------
# Checks
# -----------------------------------------------------------------------------
verify_checksums() {
    [[ -f "${RESTORE_DIR}/MANIFEST.txt" ]] || error "MANIFEST.txt missing"
    info "Verifying SHA-256 checksums"
    (cd "${RESTORE_DIR}" && sed '1,/^## SHA-256/d' MANIFEST.txt | sha256sum --check --strict) \
        || error "Checksum mismatch"
}

verify_archives() {
    local db_gz="${RESTORE_DIR}/fishing_log_${TIMESTAMP}.db.gz"
    local files_tar="${RESTORE_DIR}/data_files_${TIMESTAMP}.tar.gz"

    [[ -s "${db_gz}" ]] || error "Database backup missing: ${db_gz##*/}"
    gunzip -c "${db_gz}" > "${TEMP_DIR}/fishing_log.db" || error "gunzip of ${db_gz##*/} failed"

    if [[ -f "${files_tar}" ]]; then
        local count
        count=$(tar -tzf "${files_tar}" | grep -vc '/$' || true)
        info "Data files archive readable (${count} files)"
    else
        warn "No data files archive in this backup"
    fi

    local cfg
    for cfg in compose.yml .env; do
        [[ -f "${RESTORE_DIR}/config/${cfg}" ]] || warn "config/${cfg} not in this backup"
    done
}

verify_database() {
    info "Opening the restored database read-only"
    python3 - "${TEMP_DIR}/fishing_log.db" <<'PY' || error "Database check failed"
import sqlite3
import sys
from pathlib import Path

uri = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro&immutable=1"
conn = sqlite3.connect(uri, uri=True)
result = [row[0] for row in conn.execute("PRAGMA integrity_check")]
if result != ["ok"]:
    sys.exit("integrity_check failed: " + "; ".join(result[:20]))
version = conn.execute("PRAGMA user_version").fetchone()[0]
trips, first, last = conn.execute(
    "SELECT count(*), min(trip_date), max(trip_date) FROM trips").fetchone()
obs = conn.execute("SELECT count(*) FROM observations").fetchone()[0]
print("  integrity_check: ok")
print(f"  schema version:  {version}")
print(f"  trips:           {trips} ({first or '-'} .. {last or '-'})")
print(f"  observations:    {obs}")
PY
}

# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------
main() {
    STARTED=1
    info "=== fishing-log Restore Test ==="
    check_deps
    fetch_backup
    verify_checksums
    verify_archives
    verify_database
    info "=== Restore test PASSED for ${TIMESTAMP} ==="
}

main "$@"
