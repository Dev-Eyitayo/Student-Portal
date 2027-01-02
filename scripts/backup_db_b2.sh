#!/usr/bin/env sh
# Encrypted PostgreSQL backup -> Backblaze B2 (S3-compatible)
# Works both on the host (via cron) and inside the docker/backup container.
set -eu
umask 077

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PROJECT_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"

# Safely load only backup/DB/B2/Discord vars from .env.prod when run from host cron
# (avoids choking on JSON-formatted app vars like CORS_ORIGINS=["..."]).
load_env_file() {
  ENV_FILE="$1"
  [ -f "$ENV_FILE" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      \#*|"") continue ;;
      BACKUP_*=*|B2_*=*|POSTGRES_*=*|MIGRATION_DATABASE_URL=*|DATABASE_SYNC_URL=*|DISCORD_*=*)
        key="${line%%=*}"
        val="${line#*=}"
        # Strip matching surrounding single or double quotes
        val="${val%\"}"
        val="${val#\"}"
        val="${val%\'}"
        val="${val#\'}"
        export "$key=$val"
        ;;
    esac
  done < "$ENV_FILE"
}

if [ -z "${B2_BUCKET:-}" ]; then
  load_env_file "$PROJECT_ROOT/.env.prod"
fi

notify_discord() {
  TITLE="$1"
  DESC="$2"
  COLOR="$3"
  WEBHOOK="${DISCORD_OPS_WEBHOOK_URL:-${DISCORD_SECURITY_WEBHOOK_URL:-}}"
  if [ -z "$WEBHOOK" ] || ! command -v curl >/dev/null 2>&1; then
    return 0
  fi
  SAFE_TITLE=$(printf '%s' "$TITLE" | tr -d '\n\r' | sed 's/"/\\"/g')
  SAFE_DESC=$(printf '%s' "$DESC" | tr -d '\n\r' | sed 's/"/\\"/g')
  PAYLOAD=$(printf '{"username":"Olive Backup","embeds":[{"title":"%s","description":"%s","color":%s}]}' \
    "$SAFE_TITLE" "$SAFE_DESC" "$COLOR")
  curl -fsS -m 5 -H "Content-Type: application/json" -d "$PAYLOAD" "$WEBHOOK" >/dev/null 2>&1 || true
}

TMP_DIR=""
BACKUP_COMPLETED="false"
FAILURE_REASON="Backup script exited unexpectedly."

cleanup_and_alert() {
  EXIT_CODE=$?
  if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
    rm -rf "$TMP_DIR"
  fi
  if [ "$EXIT_CODE" -ne 0 ] && [ "$BACKUP_COMPLETED" != "true" ]; then
    notify_discord "PostgreSQL Backup Failed" "${FAILURE_REASON} (host: $(hostname), exit: ${EXIT_CODE})" "14431557"
  fi
}
trap cleanup_and_alert EXIT INT TERM

# Resolve owner/admin Postgres URL (never use NOBYPASSRLS runtime role for pg_dump)
RAW_DB_URL="${BACKUP_DATABASE_URL:-${DATABASE_SYNC_URL:-${MIGRATION_DATABASE_URL:-}}}"
if [ -z "$RAW_DB_URL" ] && [ -n "${POSTGRES_USER:-}" ] && [ -n "${POSTGRES_DB:-}" ]; then
  PG_HOST="${POSTGRES_HOST:-db}"
  PG_PORT="${POSTGRES_PORT:-5432}"
  RAW_DB_URL="postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD:-}@${PG_HOST}:${PG_PORT}/${POSTGRES_DB}"
fi

if [ -z "$RAW_DB_URL" ]; then
  FAILURE_REASON="Missing database URL (set BACKUP_DATABASE_URL, DATABASE_SYNC_URL, or POSTGRES_*)."
  echo "ERROR: $FAILURE_REASON" >&2
  exit 1
fi

DUMP_URL=$(printf '%s' "$RAW_DB_URL" | sed 's|^postgresql+asyncpg://|postgresql://|')

if [ -z "${B2_BUCKET:-}" ] || [ -z "${B2_ENDPOINT_URL:-}" ] || [ -z "${B2_KEY_ID:-}" ] || [ -z "${B2_APPLICATION_KEY:-}" ]; then
  FAILURE_REASON="Missing Backblaze B2 credentials (B2_BUCKET, B2_ENDPOINT_URL, B2_KEY_ID, B2_APPLICATION_KEY)."
  echo "ERROR: $FAILURE_REASON" >&2
  exit 1
fi

if [ -z "${BACKUP_ENCRYPTION_KEY:-}" ]; then
  FAILURE_REASON="BACKUP_ENCRYPTION_KEY is missing; refusing to upload unencrypted PII."
  echo "ERROR: $FAILURE_REASON" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
YEAR_MONTH="$(date -u +%Y/%m)"
DUMP_FILE="$TMP_DIR/olivet-${STAMP}.dump"
ENC_FILE="$DUMP_FILE.enc"
S3_KEY="db-backups/${YEAR_MONTH}/olivet-${STAMP}.dump.enc"

echo "[$(date -u +%FT%TZ)] Starting pg_dump..."
FAILURE_REASON="pg_dump failed at ${STAMP}."
pg_dump "$DUMP_URL" --format=custom --no-owner --no-privileges --compress=9 --file="$DUMP_FILE"

if [ ! -s "$DUMP_FILE" ] || ! pg_restore --list "$DUMP_FILE" >/dev/null 2>&1; then
  FAILURE_REASON="pg_dump produced an empty or unreadable archive at ${STAMP}."
  echo "ERROR: $FAILURE_REASON" >&2
  exit 1
fi

echo "[$(date -u +%FT%TZ)] Encrypting dump..."
FAILURE_REASON="OpenSSL encryption failed at ${STAMP}."
export BACKUP_ENCRYPTION_KEY
openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -in "$DUMP_FILE" -out "$ENC_FILE" -pass env:BACKUP_ENCRYPTION_KEY
rm -f "$DUMP_FILE"

FILE_SIZE_BYTES=$(wc -c < "$ENC_FILE" | tr -d ' ')
echo "[$(date -u +%FT%TZ)] Uploading ${S3_KEY} (${FILE_SIZE_BYTES} bytes) to Backblaze B2..."

export AWS_ACCESS_KEY_ID="$B2_KEY_ID"
export AWS_SECRET_ACCESS_KEY="$B2_APPLICATION_KEY"
export AWS_DEFAULT_REGION="${B2_REGION:-us-west-004}"

FAILURE_REASON="Upload to Backblaze B2 (${B2_BUCKET}) failed at ${STAMP}."
aws --endpoint-url "$B2_ENDPOINT_URL" s3 cp "$ENC_FILE" "s3://${B2_BUCKET}/${S3_KEY}" --only-show-errors

# Confirm the new backup exists in B2 with matching byte size before pruning old dumps
FAILURE_REASON="Upload verification (head-object) failed for ${S3_KEY} at ${STAMP}."
REMOTE_BYTES=$(aws --endpoint-url "$B2_ENDPOINT_URL" s3api head-object \
  --bucket "$B2_BUCKET" \
  --key "$S3_KEY" \
  --query "ContentLength" \
  --output text)

if [ "$REMOTE_BYTES" != "$FILE_SIZE_BYTES" ]; then
  FAILURE_REASON="Uploaded size mismatch for ${S3_KEY}: expected ${FILE_SIZE_BYTES}, got ${REMOTE_BYTES}."
  echo "ERROR: $FAILURE_REASON" >&2
  exit 1
fi

BACKUP_COMPLETED="true"
echo "[$(date -u +%FT%TZ)] Verified upload: s3://${B2_BUCKET}/${S3_KEY} (${FILE_SIZE_BYTES} bytes)"

# Delete previous dump(s) only after the new backup is confirmed (default: keep 1 latest)
KEEP_LATEST="${BACKUP_KEEP_LATEST:-1}"
if [ "$KEEP_LATEST" -ge 1 ] 2>/dev/null; then
  ALL_KEYS=$(aws --endpoint-url "$B2_ENDPOINT_URL" s3api list-objects-v2 \
    --bucket "$B2_BUCKET" \
    --prefix "db-backups/" \
    --query "sort_by(Contents[?ends_with(Key, '.dump.enc')], &LastModified)[].Key" \
    --output text 2>/dev/null || true)

  if [ -n "$ALL_KEYS" ] && [ "$ALL_KEYS" != "None" ]; then
    TOTAL_COUNT=0
    for _k in $ALL_KEYS; do
      TOTAL_COUNT=$((TOTAL_COUNT + 1))
    done

    DELETE_COUNT=$((TOTAL_COUNT - KEEP_LATEST))
    if [ "$DELETE_COUNT" -gt 0 ]; then
      IDX=0
      for OLD_KEY in $ALL_KEYS; do
        if [ "$IDX" -lt "$DELETE_COUNT" ] && [ "$OLD_KEY" != "$S3_KEY" ]; then
          echo "[$(date -u +%FT%TZ)] Deleting previous backup: s3://${B2_BUCKET}/${OLD_KEY}"
          aws --endpoint-url "$B2_ENDPOINT_URL" s3 rm "s3://${B2_BUCKET}/${OLD_KEY}" --only-show-errors || true
        fi
        IDX=$((IDX + 1))
      done
    fi
  fi
fi

echo "[$(date -u +%FT%TZ)] Backup complete: s3://${B2_BUCKET}/${S3_KEY} (${FILE_SIZE_BYTES} bytes)"

if [ "${BACKUP_NOTIFY_ON_SUCCESS:-false}" = "true" ]; then
  notify_discord "PostgreSQL Backup Succeeded" "Uploaded ${S3_KEY} (${FILE_SIZE_BYTES} bytes) to Backblaze B2." "3066993"
fi
