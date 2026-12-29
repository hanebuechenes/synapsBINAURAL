#!/usr/bin/env bash
set -euo pipefail

ID="${1:?Usage: publish_release.sh <render_id> [free|paid] [price_cents] [title]}"
MODE="${2:-free}"
PRICE_CENTS="${3:-0}"
TITLE="${4:-$ID}"

WAVES="/opt/synapsBINAURAL/waves"
STAGE="/opt/synapsBINAURAL/releases/${ID}"
ZIP_PATH="/opt/synapsBINAURAL/releases/${ID}_release.zip"

BRAIN_URL="${SYNAPS_BRAIN_URL:-http://127.0.0.1:8777}"
PUBLISH_TOKEN="${SYNAPS_BRAIN_TOKEN:-}"
MAIL_HOST="${SYNAPS_MAIL_HOST:-159.69.192.3}"
MAIL_RELEASE_DIR="${SYNAPS_MAIL_RELEASE_DIR:-/srv/synapslabs/releases}"
ENABLE_RSYNC="${SYNAPS_ENABLE_RSYNC:-1}"

mkdir -p "$STAGE"
cp -f "$WAVES/${ID}_master.flac" "$STAGE/" 2>/dev/null || true
cp -f "$WAVES/${ID}_demo_60s.mp3" "$STAGE/" 2>/dev/null || true
cp -f "$WAVES/${ID}_preview.wav" "$STAGE/" 2>/dev/null || true
cp -f "$WAVES/${ID}.manifest.json" "$STAGE/" 2>/dev/null || true

rm -f "$ZIP_PATH"
(cd "$STAGE" && zip -q -r "$ZIP_PATH" .)
SHA256="$(sha256sum "$ZIP_PATH" | awk '{print $1}')"
SIZE_BYTES="$(stat -c%s "$ZIP_PATH")"
ARCHIVE_NAME="$(basename "$ZIP_PATH")"

MANIFEST_JSON=$(cat <<JSON
{
  "id": "${ID}",
  "slug": "${ID}",
  "title": "${TITLE}",
  "kind": "binaural_mix",
  "category": "binaural",
  "access": "${MODE}",
  "price_cents": ${PRICE_CENTS},
  "currency": "EUR",
  "archive_name": "${ARCHIVE_NAME}",
  "sha256": "${SHA256}",
  "size_bytes": ${SIZE_BYTES},
  "published": false,
  "status": "staged"
}
JSON
)
printf '%s\n' "$MANIFEST_JSON" > "${STAGE}/release.json"

echo "[PACK] $ZIP_PATH ($SIZE_BYTES bytes, sha256=$SHA256)"

if [ "$ENABLE_RSYNC" = "1" ]; then
  if ssh -o BatchMode=yes -o ConnectTimeout=5 "$MAIL_HOST" "mkdir -p '$MAIL_RELEASE_DIR'" >/dev/null 2>&1; then
    rsync -az --checksum "$ZIP_PATH" "${MAIL_HOST}:${MAIL_RELEASE_DIR}/"
    rsync -az --checksum "${STAGE}/release.json" "${MAIL_HOST}:${MAIL_RELEASE_DIR}/${ID}_release.json"
    echo "[SYNC] Hochgeladen nach ${MAIL_HOST}:${MAIL_RELEASE_DIR}/"
  else
    echo "[SYNC] SSH/rsync zu ${MAIL_HOST} nicht ohne Passwort möglich – Paket bleibt in ${STAGE}"
  fi
fi

if curl -fsS -m 5 -X POST \
  -H "Content-Type: application/json" \
  ${PUBLISH_TOKEN:+-H "Authorization: Bearer ${PUBLISH_TOKEN}"} \
  -d "$MANIFEST_JSON" \
  "${BRAIN_URL}/v1/releases/ingest" >/dev/null 2>&1; then
  echo "[BRAIN] Release registriert: ${ID}"
else
  echo "[BRAIN] Ingest nicht erreichbar (${BRAIN_URL}) – lokal gespeichert."
fi

# Direkter Postgres-Upsert in synaps_brain (products + product_assets)
if command -v psql >/dev/null 2>&1 || su - postgres -c "command -v psql" >/dev/null 2>&1; then
  SLUG="${ID//_/-}"
  SKU_BASE="$(printf '%s' "$ID" | tr '[:lower:]' '[:upper:]' | tr -c 'A-Z0-9' '-' | sed 's/-*$//')"
  SKU_HASH="$(printf '%s' "$ID" | sha256sum | cut -c1-6 | tr '[:lower:]' '[:upper:]')"
  SKU="SL-BNR-${SKU_BASE}-${SKU_HASH}"
  STORAGE_PATH="${MAIL_RELEASE_DIR}/${ARCHIVE_NAME}"
  IS_PUBLISHED="true"
  if [ "$MODE" = "draft" ]; then
    IS_PUBLISHED="false"
  fi
  SQL_FILE="$(mktemp /tmp/synaps_pg_ingest.XXXXXX.sql)"
  cat >"$SQL_FILE" <<SQL
INSERT INTO products (slug, sku, title, category, summary, price_cents, currency, is_published, sort_order)
VALUES (
  '${SLUG//\'/\'\'}',
  '${SKU//\'/\'\'}',
  '${TITLE//\'/\'\'}',
  'binaural',
  'Binaurales Release aus synaps_binaural_render (${ID}).',
  ${PRICE_CENTS:-0},
  'EUR',
  ${IS_PUBLISHED},
  30
)
ON CONFLICT (slug) DO UPDATE SET
  title = EXCLUDED.title,
  category = EXCLUDED.category,
  price_cents = EXCLUDED.price_cents,
  is_published = EXCLUDED.is_published,
  updated_at = now();

WITH prod AS (
  SELECT id FROM products WHERE slug = '${SLUG//\'/\'\'}'
),
upd AS (
  UPDATE product_assets pa
  SET storage_path = '${STORAGE_PATH//\'/\'\'}',
      sha256 = '${SHA256}',
      size_bytes = ${SIZE_BYTES:-0}
  FROM prod
  WHERE pa.product_id = prod.id AND pa.kind = 'pack_archive'
  RETURNING pa.id
)
INSERT INTO product_assets (product_id, kind, storage_path, sha256, size_bytes, is_public_demo)
SELECT prod.id, 'pack_archive', '${STORAGE_PATH//\'/\'\'}', '${SHA256}', ${SIZE_BYTES:-0}, false
FROM prod
WHERE NOT EXISTS (SELECT 1 FROM upd);
SQL
  chmod 644 "$SQL_FILE"
  if su - postgres -c "psql -d synaps_brain -v ON_ERROR_STOP=1 -f '$SQL_FILE'"; then
    echo "[PG] products & product_assets aktualisiert: ${SLUG}"
  else
    echo "[PG] Warnung: Upsert für ${SLUG} fehlgeschlagen (SQL: $SQL_FILE)"
  fi
  rm -f "$SQL_FILE"
fi

