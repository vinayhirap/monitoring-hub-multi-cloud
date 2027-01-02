#!/usr/bin/env bash
# Nightly backup of the CloudOps database. Reads the DB login from .env; changes nothing in the DB.
#
#   bash scripts/db_backup.sh                  take one backup now
#   bash scripts/db_backup.sh --install-cron   run it every night at 20:30 UTC (02:00 IST)
#
# Optional, in .env: BACKUP_DIR (default: ../backups, outside the app folder), BACKUP_KEEP (default 7),
# BACKUP_S3_URI (e.g. s3://my-private-bucket/cloudops; needs the aws CLI and upload permission).
#
# Restore (into an EMPTY database first, to check it):
#   gunzip -c FILE.sql.gz | mysql -u USER -p TARGET_DB
# The backup does NOT contain .env. Without CREDENTIAL_ENCRYPTION_KEY from .env,
# the stored cloud credentials in a restored database cannot be decrypted.
set -euo pipefail
umask 077

APP_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$APP_ROOT/.env}"

env_get() {  # value of KEY in .env, without CR or surrounding quotes; empty if absent
    local v
    v="$(grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2- || true)"
    v="${v%$'\r'}"
    case "$v" in \"*\") v="${v:1:${#v}-2}" ;; \'*\') v="${v:1:${#v}-2}" ;; esac
    printf '%s' "$v"
}
log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S') db_backup: $*"; }

[ -f "$ENV_FILE" ] || { log "FAILED: $ENV_FILE not found"; exit 1; }
BACKUP_DIR="$(env_get BACKUP_DIR)"; BACKUP_DIR="${BACKUP_DIR:-$(dirname "$APP_ROOT")/backups}"
KEEP="$(env_get BACKUP_KEEP)"; KEEP="${KEEP:-7}"
S3_URI="$(env_get BACKUP_S3_URI)"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || { log "FAILED: BACKUP_KEEP must be a number of 1 or more"; exit 1; }
mkdir -p "$BACKUP_DIR"

if [ "${1:-}" = "--install-cron" ]; then
    LINE="30 20 * * * bash $APP_ROOT/scripts/db_backup.sh >> $BACKUP_DIR/backup.log 2>&1"
    { crontab -l 2>/dev/null | grep -vF "scripts/db_backup.sh" || true; echo "$LINE"; } | crontab -
    log "cron installed: $LINE"
    exit 0
fi

exec 9>"$BACKUP_DIR/.lock"
flock -n 9 || { log "another backup is already running"; exit 0; }

FREE_MB=$(df -Pm "$BACKUP_DIR" | awk 'NR==2{print $4}')
[ "$FREE_MB" -ge 2048 ] || { log "FAILED: only ${FREE_MB}MB free, need 2048MB"; exit 1; }

DB_NAME="$(env_get DB_NAME)"; DB_NAME="${DB_NAME:-monitoring_hub}"
OUT="$BACKUP_DIR/${DB_NAME}_$(date -u +%Y%m%d_%H%M%S).sql.gz"
CNF="$(mktemp)"
trap 'rc=$?; rm -f "$CNF" "$OUT.partial"; [ "$rc" -eq 0 ] || log "FAILED (exit $rc): see the error above"' EXIT
# Password goes in a private temp file, not on the command line (visible to other users in ps).
PW="$(env_get DB_PASSWORD)"; PW="${PW//\\/\\\\}"; PW="${PW//\"/\\\"}"
cat > "$CNF" <<CNF_EOF
[client]
host=$(env_get DB_HOST)
port=$(p="$(env_get DB_PORT)"; echo "${p:-3306}")
user=$(env_get DB_USER)
password="$PW"
CNF_EOF

# --single-transaction: consistent copy without locking the tables the app writes to.
mysqldump --defaults-extra-file="$CNF" --single-transaction --quick --no-tablespaces \
    --set-gtid-purged=OFF --hex-blob --triggers "$DB_NAME" | gzip > "$OUT.partial"

gzip -t "$OUT.partial"
gzip -dc "$OUT.partial" | tail -n 1 | grep -q "Dump completed" || { log "FAILED: dump is incomplete"; exit 1; }
mv "$OUT.partial" "$OUT"
log "OK: $OUT ($(du -h "$OUT" | cut -f1))"

# Delete old backups only after a good new one exists.
ls -1t "$BACKUP_DIR/${DB_NAME}"_*.sql.gz | tail -n +"$((KEEP + 1))" | xargs -r rm -f

if [ -n "$S3_URI" ]; then
    aws s3 cp --only-show-errors "$OUT" "${S3_URI%/}/$(basename "$OUT")" \
        && log "OK: copied to S3" || { log "FAILED: S3 upload (local backup is fine)"; exit 1; }
fi
