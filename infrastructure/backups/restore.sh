#!/usr/bin/env bash
# Restore an authenticated backup created by backup.sh (Track 4 H3).
#
# v2 backups are HMAC-verified before decryption and restored into a scratch
# database first; only a verified archive is applied to the target with
# pg_restore --clean --single-transaction --exit-on-error. Set
# RESTORE_SKIP_TARGET=1 for a verification-only drill. Legacy v1 backups
# (AES-256-CBC gzip SQL, *.sql.gz.enc) are still readable, now with
# ON_ERROR_STOP so a partial restore can no longer report success.
set -euo pipefail

BACKUP_FILE="${1:?Usage: restore.sh <path-to-encrypted-backup>}"
: "${POSTGRES_USER:?POSTGRES_USER required}"
: "${POSTGRES_DB:?POSTGRES_DB required}"
: "${BACKUP_ENCRYPTION_PASSPHRASE:?BACKUP_ENCRYPTION_PASSPHRASE required}"
export PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD:-}}"
PGHOST="${POSTGRES_HOST:-postgres}"
SCRATCH_DB="${POSTGRES_DB}_restore_check"

TMP_DIR="$(mktemp -d)"
cleanup() {
  dropdb -h "${PGHOST}" -U "${POSTGRES_USER}" --if-exists "${SCRATCH_DB}" >/dev/null 2>&1 || true
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

HEADER="$(head -n 1 "${BACKUP_FILE}")"
if [[ "${HEADER}" == AIOI-BACKUP-V2* ]]; then
  SALT="$(sed -n 's/.*salt=\([0-9a-f]*\).*/\1/p' <<<"${HEADER}")"
  IV="$(sed -n 's/.*iv=\([0-9a-f]*\).*/\1/p' <<<"${HEADER}")"
  EXPECTED_HMAC="$(sed -n 's/.*hmac=\([0-9a-f]*\).*/\1/p' <<<"${HEADER}")"
  EXPECTED_SHA256="$(sed -n 's/.*plain_sha256=\([0-9a-f]*\).*/\1/p' <<<"${HEADER}")"
  if [ -z "${SALT}" ] || [ -z "${IV}" ] || [ -z "${EXPECTED_HMAC}" ] || [ -z "${EXPECTED_SHA256}" ]; then
    echo "ERROR: malformed AIOI-BACKUP-V2 header" >&2
    exit 1
  fi

  OFFSET="$(head -n 1 "${BACKUP_FILE}" | wc -c)"
  tail -c "+$((OFFSET + 1))" "${BACKUP_FILE}" > "${TMP_DIR}/ciphertext"

  KEYS="$(openssl kdf -keylen 64 -kdfopt digest:SHA256 \
    -kdfopt pass:"${BACKUP_ENCRYPTION_PASSPHRASE}" -kdfopt hexsalt:"${SALT}" \
    -kdfopt iter:600000 PBKDF2 | tr -d ':\n')"
  ENC_KEY="${KEYS:0:64}"
  MAC_KEY="${KEYS:64:64}"

  ACTUAL_HMAC="$(openssl dgst -sha256 -mac HMAC -macopt hexkey:"${MAC_KEY}" "${TMP_DIR}/ciphertext" | awk '{print $NF}')"
  if [ "${ACTUAL_HMAC}" != "${EXPECTED_HMAC}" ]; then
    echo "ERROR: backup HMAC verification failed (tampered, truncated, or wrong passphrase)" >&2
    exit 1
  fi

  openssl enc -d -aes-256-cbc -K "${ENC_KEY}" -iv "${IV}" \
    -in "${TMP_DIR}/ciphertext" -out "${TMP_DIR}/backup.dump"

  ACTUAL_SHA256="$(sha256sum "${TMP_DIR}/backup.dump" | awk '{print $1}')"
  if [ "${ACTUAL_SHA256}" != "${EXPECTED_SHA256}" ]; then
    echo "ERROR: decrypted backup checksum mismatch" >&2
    exit 1
  fi

  echo "Backup integrity verified (HMAC + sha256). Restoring into scratch DB ${SCRATCH_DB}..."
  dropdb -h "${PGHOST}" -U "${POSTGRES_USER}" --if-exists "${SCRATCH_DB}"
  createdb -h "${PGHOST}" -U "${POSTGRES_USER}" "${SCRATCH_DB}"
  pg_restore -h "${PGHOST}" -U "${POSTGRES_USER}" -d "${SCRATCH_DB}" \
    --no-owner --exit-on-error --single-transaction "${TMP_DIR}/backup.dump"
  TABLE_COUNT="$(psql -h "${PGHOST}" -U "${POSTGRES_USER}" -d "${SCRATCH_DB}" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")"
  if [ "${TABLE_COUNT}" -lt 1 ]; then
    echo "ERROR: scratch restore produced no tables" >&2
    exit 1
  fi
  echo "Scratch restore verified: ${TABLE_COUNT} public tables."

  if [ "${RESTORE_SKIP_TARGET:-0}" = "1" ]; then
    echo "RESTORE_SKIP_TARGET=1: verification drill only, target database untouched."
    exit 0
  fi

  echo "Restoring verified backup into ${POSTGRES_DB}..."
  pg_restore -h "${PGHOST}" -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
    --no-owner --clean --if-exists --exit-on-error --single-transaction "${TMP_DIR}/backup.dump"
  echo "Restore completed from: ${BACKUP_FILE}"
else
  echo "Legacy v1 backup detected; restoring with ON_ERROR_STOP (no integrity MAC available)."
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -pass env:BACKUP_ENCRYPTION_PASSPHRASE -in "${BACKUP_FILE}" \
    | gunzip \
    | psql -h "${PGHOST}" -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -v ON_ERROR_STOP=1 --single-transaction
  echo "Restore completed from: ${BACKUP_FILE}"
fi
