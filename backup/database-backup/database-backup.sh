#!/bin/bash
# Dumps MySQL and PostgreSQL databases to BACKUP_DIR, one file per database,
# and deletes local dumps older than RETENTION_DAYS. Settings come from
# /etc/database-backup.conf (see database-backup.conf.example).
set -euo pipefail

CONFIG_FILE="${DB_BACKUP_CONFIG:-/etc/database-backup.conf}"

# Defaults, overridden by the config file.
BACKUP_DIR="/var/backups/db"
RETENTION_DAYS=7
MYSQL_USER="root"
MYSQL_DATABASES=""
POSTGRES_DATABASES=""
HEARTBEAT_URL=""

if [[ ! -r "$CONFIG_FILE" ]]; then
  echo "Missing or unreadable $CONFIG_FILE" >&2
  exit 1
fi
# shellcheck source=/dev/null
source "$CONFIG_FILE"

if [[ -z "$MYSQL_DATABASES" && -z "$POSTGRES_DATABASES" ]]; then
  echo "No databases set in $CONFIG_FILE" >&2
  exit 1
fi

# Dumps hold user data and password hashes: root only.
umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TIMESTAMP=$(date +"%F_%H-%M-%S")
failed=()

for db in $MYSQL_DATABASES; do
  out="$BACKUP_DIR/${db}_db_backup_${TIMESTAMP}.sql.gz"
  if mysqldump -u "$MYSQL_USER" --single-transaction --skip-column-statistics "$db" | gzip >"$out.tmp"; then
    mv "$out.tmp" "$out"
    echo "Backup created: $out"
  else
    rm -f "$out.tmp"
    echo "mysqldump failed: $db" >&2
    failed+=("$db")
  fi
done

for db in $POSTGRES_DATABASES; do
  out="$BACKUP_DIR/${db}_db_backup_${TIMESTAMP}.dump"
  # Custom format is compressed and restores with pg_restore.
  if runuser -u postgres -- pg_dump -Fc "$db" >"$out.tmp"; then
    mv "$out.tmp" "$out"
    echo "Backup created: $out"
  else
    rm -f "$out.tmp"
    echo "pg_dump failed: $db" >&2
    failed+=("$db")
  fi
done

find "$BACKUP_DIR" -maxdepth 1 -type f \
  \( -name "*_db_backup_*.sql.gz" -o -name "*_db_backup_*.dump" \) \
  -mtime +"$RETENTION_DAYS" -delete

if ((${#failed[@]})); then
  [[ -n "$HEARTBEAT_URL" ]] && curl -fsS -m 10 --retry 3 -o /dev/null "$HEARTBEAT_URL/fail" || true
  echo "Failed: ${failed[*]}" >&2
  exit 1
fi

[[ -n "$HEARTBEAT_URL" ]] && curl -fsS -m 10 --retry 3 -o /dev/null "$HEARTBEAT_URL" || true
echo "All dumps stored on server."
