# Deploying fishing-log on the home server

The Telegram bot runs on the home server as **one Docker Compose service** (#63), next to
the SQLite database on local disk. A cron job backs the database up to the NAS every
night (#64).

| File | What |
|---|---|
| `docker/Dockerfile` | Python 3.11 slim + the repo in `/app`, installed with `uv sync --locked --no-dev` |
| `docker/compose.yml` | Service `bot` (project `fishing-log`): runs `fishing-log bot` |
| `docker/backup.sh` | Nightly backup to the NAS (rsync over SSH) |
| `docker/restore-test.sh` | Pulls a backup from the NAS and checks that it restores |

## Layout

| In the container | From the host | What |
|---|---|---|
| `/data` | `FISHING_LOG_HOST_DATA_DIR`, default `data/` in the repo | `fishing_log.db`, `photos/`, `spots.json`, `glossary.json`, `fits/`, `cache/` |
| environment | `.env` in the repo root (`env_file`) | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `ANTHROPIC_API_KEY`, settings |

- The container runs as UID:GID 1000:1000, so the files it writes belong to the host's
  first user (check with `id -u`).
- Compose sets `FISHING_LOG_DATA_DIR=/data`. That beats any `FISHING_LOG_DATA_DIR` in
  `.env`, which is a host path for running the CLI natively.
- Keep the data directory on **local disk**, not on a network share: SQLite locking is
  unreliable over NFS/SMB. The NAS only receives backups.
- The bot uses long polling, so there are no ports and no public URL.
- `.env` is gitignored (any `.env`, including `docker/.env`) and excluded from the image
  by `.dockerignore`. Keep it `chmod 600`.

To mount another directory, set `FISHING_LOG_HOST_DATA_DIR` to an absolute path in your
shell or in `docker/.env` (Compose reads `docker/.env` for `${...}` substitution;
`docker/backup.sh` reads it too):

```sh
echo 'FISHING_LOG_HOST_DATA_DIR=/srv/fishing-log' >> docker/.env
```

## First run

```sh
cd ~/coding_projects/fishing-log
git pull --ff-only
cp -n .env.example .env && chmod 600 .env   # fill in the token, chat id and API key
mkdir -p data                               # as your user, or Docker creates it as root

# Chat id, if you don't have it yet (the bot must not be running):
docker compose -f docker/compose.yml run --rm bot fishing-log bot --whoami

docker compose -f docker/compose.yml up -d --build
docker compose -f docker/compose.yml ps              # (healthy) after about a minute
docker compose -f docker/compose.yml logs -f bot     # "Fishing-log bot polling; ..."
```

Then send the bot `/status` from Telegram.

Other CLI commands run in a throwaway container against the same data:

```sh
docker compose -f docker/compose.yml run --rm bot fishing-log spots load
docker compose -f docker/compose.yml run --rm bot fishing-log enrich --all
```

## Restarts

`restart: unless-stopped` restarts the bot when it crashes and when the server boots, as long
as the Docker daemon starts at boot:

```sh
systemctl is-enabled docker        # should print "enabled"
```

`docker compose stop` (or `down`) keeps it stopped until the next `up`. Drafts live in the
database, so a restart loses nothing.

The healthcheck opens the database read-only and counts trips every 5 minutes. It catches a
missing or unreadable data mount. It cannot see whether Telegram polling works: check the logs
for that.

## Update

```sh
git pull --ff-only
docker compose -f docker/compose.yml up -d --build
docker image prune -f        # drop the previous image's dangling layers
```

Migrations run when the bot starts, so a schema change needs nothing else.

## Backups

`docker/backup.sh` mirrors the Vikunja backup script. Each run:

1. copies the live database with the SQLite online backup API (Python's `sqlite3`), so the bot
   keeps running;
2. runs `PRAGMA integrity_check` on the copy, then gzips it (`fishing_log_<ts>.db.gz`);
3. archives the rest of the data directory, without the database and `cache/`
   (`data_files_<ts>.tar.gz`: photos, FIT files, `spots.json`, ...);
4. stages `docker/compose.yml` and `.env` (plus `docker/.env` if present) under `config/`;
5. writes `MANIFEST.txt` with SHA-256 checksums of every file;
6. rsyncs everything to `jlopez@172.16.60.177:backups/fishing-log/<ts>/`;
7. checks the NAS copy against the local one with an rsync checksum dry run, and only then
   prunes old backups, keeping the newest 7.

The `.env` copy holds the bot token and API key. The NAS backup folder must stay private.

Defaults: NAS 172.16.60.177, user `jlopez`, path `backups/fishing-log`, key
`~/.ssh/vikunja_backup_ed25519` (already authorized on the NAS), keep 7. See
`bash docker/backup.sh --help` for the options. `--local-dir DIR` writes the backup to a local
folder instead, for testing.

Host requirements: `python3`, `rsync`, `ssh`, `gzip`, `tar`, `sha256sum`. The `sqlite3` CLI is
not needed.

### Schedule

Run the first backup by hand, then install the cron job (`crontab -e`):

```sh
bash ~/coding_projects/fishing-log/docker/backup.sh

# m  h dom mon dow  command
30 3 * * * bash /home/lopezj1/coding_projects/fishing-log/docker/backup.sh >> ~/fishing-log-backup.log 2>&1
```

Each run ends with `Backup completed successfully` or `Backup FAILED with exit code N` in
`~/fishing-log-backup.log`.

### Restore test

`docker/restore-test.sh` pulls the newest backup (or `--timestamp TS`) from the NAS into a
temp directory. It touches neither the live data nor the bot. It then:

- verifies every file against the SHA-256 checksums in `MANIFEST.txt`;
- decompresses the database and lists the data files archive;
- opens the database read-only and runs `PRAGMA integrity_check`;
- prints the schema version, trip count and date range, and observation count.

```sh
bash docker/restore-test.sh                 # newest backup on the NAS
bash docker/restore-test.sh --keep-files    # keep the restored files to inspect them
```

Compare the trip count with the live database:

```sh
python3 -c "import sqlite3; print(sqlite3.connect('file:data/fishing_log.db?mode=ro', uri=True).execute('SELECT count(*) FROM trips').fetchone()[0])"
```

Run it after the first real backup. That run is the "restore tested once" check of #64.
Repeat it after changes to the backup script.

### Restore

From the repo root, with `TS` the backup folder to restore:

```sh
TS=2026-12-11_03-30-00
docker compose -f docker/compose.yml stop bot

mkdir -p /tmp/fl-restore
rsync -avz -e "ssh -i ~/.ssh/vikunja_backup_ed25519" \
  jlopez@172.16.60.177:backups/fishing-log/$TS/ /tmp/fl-restore/
(cd /tmp/fl-restore && sed '1,/^## SHA-256/d' MANIFEST.txt | sha256sum -c)

# Database: keep the current one aside, drop a stale rollback journal
mv data/fishing_log.db data/fishing_log.db.before-restore
rm -f data/fishing_log.db-journal data/fishing_log.db-wal data/fishing_log.db-shm
gunzip -c /tmp/fl-restore/fishing_log_$TS.db.gz > data/fishing_log.db

# Photos, FIT files, spots.json, ... (overwrites same-named files)
tar -xzf /tmp/fl-restore/data_files_$TS.tar.gz -C data/

# Config, only if lost
cp -n /tmp/fl-restore/config/.env .env && chmod 600 .env

docker compose -f docker/compose.yml up -d
docker compose -f docker/compose.yml logs -f bot
rm -rf /tmp/fl-restore
```

On a new server, clone the repo first, restore into `data/`, then follow
[First run](#first-run).
