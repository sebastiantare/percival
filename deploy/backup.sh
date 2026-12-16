#!/bin/sh
# Nightly encrypted off-site backup (design.md D10, task 1.11).
# Dumps Postgres (the system of record: transcripts, sessions, tenants,
# audit log), encrypts it symmetrically, and ships it off the VPS with
# rclone. Audio is NOT backed up: under the default non-retention policy the
# transient bucket only ever holds in-flight consultations (design.md D7).
#
# Host cron (as the user that owns the compose stack):
#   17 3 * * * /opt/percival/deploy/backup.sh >> /var/log/percival-backup.log 2>&1
#
# One-time setup:
#   - echo "<long random passphrase>" > /root/.percival-backup-passphrase && chmod 600 ...
#     (store a copy of the passphrase OFF the VPS -- a backup you cannot
#     decrypt after losing the host is not a backup)
#   - rclone config   (create a remote named `offsite`, e.g. B2/S3/Drive)
#
# Restore drill (run it at least once before trusting this):
#   gpg --batch --passphrase-file <passphrase> -d percival-<stamp>.sql.gz.gpg \
#     | gunzip \
#     | docker compose -f docker-compose.prod.yml exec -T postgres psql -U percival -d percival

set -eu

COMPOSE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE="docker compose -f $COMPOSE_DIR/docker-compose.prod.yml --env-file $COMPOSE_DIR/.env.prod"
PASSPHRASE_FILE="/root/.percival-backup-passphrase"
RCLONE_REMOTE="offsite:percival-backups"
LOCAL_DIR="/var/backups/percival"
KEEP_LOCAL_DAYS=7

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$LOCAL_DIR/percival-$STAMP.sql.gz.gpg"

mkdir -p "$LOCAL_DIR"

$COMPOSE exec -T postgres pg_dump -U percival -d percival \
    | gzip \
    | gpg --batch --yes --symmetric --cipher-algo AES256 \
          --passphrase-file "$PASSPHRASE_FILE" -o "$OUT"

rclone copy "$OUT" "$RCLONE_REMOTE"

find "$LOCAL_DIR" -name 'percival-*.sql.gz.gpg' -mtime "+$KEEP_LOCAL_DAYS" -delete

echo "backup ok: $OUT ($(du -h "$OUT" | cut -f1)) shipped to $RCLONE_REMOTE"
