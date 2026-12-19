#!/usr/bin/env bash
# Authenticated encrypted PostgreSQL backup (Track 4 H3).
#
# Format v2: one header line, then AES-256-CBC ciphertext.
#   AIOI-BACKUP-V2 salt=<hex> iv=<hex> hmac=<hex> plain_sha256=<hex> created=<ts>
# Keys are derived from BACKUP_ENCRYPTION_PASSPHRASE with PBKDF2-HMAC-SHA256
# (600k iterations, random 128-bit salt): first 32 bytes encrypt, last 32
# bytes HMAC-SHA256 the ciphertext (encrypt-then-MAC), so tampering or
# truncation is detected before decryption. The plaintext is a pg_dump
# custom-format archive, restorable with pg_restore --clean --single-transaction.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/backups}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/ai_options_${TIMESTAMP}.dump.enc"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"

: "${POSTGRES_USER:?POSTGRES_USER required}"
: "${POSTGRES_DB:?POSTGRES_DB required}"
: "${BACKUP_ENCRYPTION_PASSPHRASE:?BACKUP_ENCRYPTION_PASSPHRASE required}"
export PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD:-}}"

mkdir -p "${BACKUP_DIR}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

pg_dump -h "${POSTGRES_HOST:-postgres}" -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
  --format=custom --no-owner --file="${TMP_DIR}/backup.dump"

PLAIN_SHA256="$(sha256sum "${TMP_DIR}/backup.dump" | awk '{print $1}')"
SALT="$(openssl rand -hex 16)"
IV="$(openssl rand -hex 16)"
KEYS="$(openssl kdf -keylen 64 -kdfopt digest:SHA256 \
  -kdfopt pass:"${BACKUP_ENCRYPTION_PASSPHRASE}" -kdfopt hexsalt:"${SALT}" \
  -kdfopt iter:600000 PBKDF2 | tr -d ':\n')"
ENC_KEY="${KEYS:0:64}"
MAC_KEY="${KEYS:64:64}"

openssl enc -aes-256-cbc -K "${ENC_KEY}" -iv "${IV}" \
  -in "${TMP_DIR}/backup.dump" -out "${TMP_DIR}/ciphertext"

HMAC="$(openssl dgst -sha256 -mac HMAC -macopt hexkey:"${MAC_KEY}" "${TMP_DIR}/ciphertext" | awk '{print $NF}')"

{
  printf 'AIOI-BACKUP-V2 salt=%s iv=%s hmac=%s plain_sha256=%s created=%s\n' \
    "${SALT}" "${IV}" "${HMAC}" "${PLAIN_SHA256}" "${TIMESTAMP}"
  cat "${TMP_DIR}/ciphertext"
} > "${OUT_FILE}.tmp"
mv "${OUT_FILE}.tmp" "${OUT_FILE}"
sha256sum "${OUT_FILE}" > "${OUT_FILE}.sha256"

echo "Authenticated encrypted backup created: ${OUT_FILE}"

# Retention pruning (local copies only; offsite retention is the remote's job).
if [[ "${RETENTION_DAYS}" =~ ^[0-9]+$ ]] && [ "${RETENTION_DAYS}" -gt 0 ]; then
  find "${BACKUP_DIR}" -name 'ai_options_*.dump.enc' -mtime +"${RETENTION_DAYS}" -delete
  find "${BACKUP_DIR}" -name 'ai_options_*.dump.enc.sha256' -mtime +"${RETENTION_DAYS}" -delete
fi

# Optional offsite copy: BACKUP_OFFSITE_CMD receives the backup path as $1,
# e.g. BACKUP_OFFSITE_CMD='rclone copy "$1" oci:ai-options-backups/'
if [ -n "${BACKUP_OFFSITE_CMD:-}" ]; then
  sh -c "${BACKUP_OFFSITE_CMD}" sh "${OUT_FILE}"
  echo "Offsite copy completed via BACKUP_OFFSITE_CMD"
fi
