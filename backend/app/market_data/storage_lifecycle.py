"""Recorder storage lifecycle: archival of aged chain payloads (E7).

Chain-snapshot JSON payloads dominate disk growth (~8-15 GB/yr uncompressed).
Payloads older than ``recorder_archive_after_days`` are exported to
gzip-compressed JSONL files (one per underlying-month) with a manifest,
verified by re-reading the archive, and only then dropped from the
database. Typed history (contract bars, Greeks) is the ML asset and is
kept; on PostgreSQL/Timescale it is compressed by policy (migration 0017).

Restore: :func:`restore_archived_chain_payloads` re-imports an archive file
bit-identical (payload JSON round-trips through ``json`` with ``default=str``
on export and is stored back verbatim on restore).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.models.market import OptionChainSnapshot

logger = get_logger(__name__)

MANIFEST_NAME = "manifest.json"


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    return to_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _archive_root() -> Path:
    root = Path(get_settings().recorder_archive_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _load_manifest(root: Path) -> dict[str, Any]:
    path = root / MANIFEST_NAME
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            logger.warning("recorder_archive_manifest_unreadable", path=str(path))
    return {"archives": []}


def _save_manifest(root: Path, manifest: dict[str, Any]) -> None:
    (root / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")


def _snapshot_row(snap: OptionChainSnapshot) -> dict[str, Any]:
    return {
        "snapshot_ts": to_utc(snap.snapshot_ts).isoformat(),
        "underlying_instrument_id": str(snap.underlying_instrument_id),
        "underlying_name": snap.underlying_name,
        "expiry_date": snap.expiry_date.isoformat(),
        "spot_price": str(snap.spot_price),
        "atm_strike": str(snap.atm_strike),
        "pcr_oi": str(snap.pcr_oi) if snap.pcr_oi is not None else None,
        "pcr_volume": str(snap.pcr_volume) if snap.pcr_volume is not None else None,
        "chain_payload": snap.chain_payload,
        "provenance": snap.provenance,
        "build_started_ts": to_utc(snap.build_started_ts).isoformat() if snap.build_started_ts else None,
        "build_finished_ts": to_utc(snap.build_finished_ts).isoformat() if snap.build_finished_ts else None,
        "quotes_min_ts": to_utc(snap.quotes_min_ts).isoformat() if snap.quotes_min_ts else None,
        "quotes_max_ts": to_utc(snap.quotes_max_ts).isoformat() if snap.quotes_max_ts else None,
    }


async def archive_old_chain_payloads(
    db: AsyncSession,
    *,
    older_than_days: int | None = None,
    now_utc: datetime | None = None,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Export + verify + drop chain snapshots older than the retention horizon."""
    settings = get_settings()
    horizon_days = int(older_than_days if older_than_days is not None else settings.recorder_archive_after_days)
    now = to_utc(now_utc or utc_now())
    cutoff = now - timedelta(days=horizon_days)
    root = _archive_root()
    manifest = _load_manifest(root)

    archived = 0
    files_written: list[str] = []
    while True:
        rows = (
            await db.scalars(
                select(OptionChainSnapshot)
                .where(OptionChainSnapshot.snapshot_ts < cutoff)
                .order_by(OptionChainSnapshot.underlying_name, OptionChainSnapshot.snapshot_ts)
                .limit(max(1, int(batch_size)))
            )
        ).all()
        if not rows:
            break
        # Group by underlying-month so archives stay small and restorable.
        groups: dict[tuple[str, str], list[OptionChainSnapshot]] = {}
        for snap in rows:
            month = to_utc(snap.snapshot_ts).astimezone(IST).strftime("%Y-%m")
            groups.setdefault((snap.underlying_name, month), []).append(snap)
        for (u_name, month), group in groups.items():
            fname = f"chain_{u_name}_{month}.jsonl.gz"
            fpath = root / fname
            lines = [json.dumps(_snapshot_row(s), default=str) for s in group]
            with (
                gzip.open(fpath, "at", encoding="utf-8")
                if fpath.exists()
                else gzip.open(fpath, "wt", encoding="utf-8")
            ) as fh:
                for line in lines:
                    fh.write(line + "\n")
            # Verify: re-read and count lines for this group before deleting.
            with gzip.open(fpath, "rt", encoding="utf-8") as fh:
                total_lines = sum(1 for _ in fh)
            digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
            manifest["archives"] = [a for a in manifest["archives"] if a.get("file") != fname]
            manifest["archives"].append(
                {
                    "file": fname,
                    "underlying_name": u_name,
                    "month": month,
                    "rows_total": total_lines,
                    "sha256": digest,
                    "updated_at": now.isoformat(),
                }
            )
            if fname not in files_written:
                files_written.append(fname)
            for snap in group:
                await db.delete(snap)
            archived += len(group)
        _save_manifest(root, manifest)
        await db.commit()

    await record_audit_log(
        db,
        action="RECORDER_CHAIN_ARCHIVE",
        resource_type="option_chain_snapshots",
        actor_user_id=None,
        details={
            "cutoff_utc": cutoff.isoformat(),
            "archived_rows": archived,
            "files": files_written,
            "archive_dir": str(root),
        },
    )
    await db.commit()
    return {
        "status": "completed",
        "cutoff_utc": cutoff.isoformat(),
        "archived_rows": archived,
        "files": files_written,
        "archive_dir": str(root),
    }


async def restore_archived_chain_payloads(
    db: AsyncSession,
    *,
    file_name: str,
) -> dict[str, Any]:
    """Re-import one archive file; existing rows (same unique key) are skipped."""
    root = _archive_root()
    fpath = root / file_name
    if not fpath.exists():
        return {"status": "missing_file", "file": file_name, "restored_rows": 0}
    restored = 0
    skipped = 0
    with gzip.open(fpath, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            snapshot_ts = to_utc(datetime.fromisoformat(raw["snapshot_ts"]))
            exists = await db.scalar(
                select(OptionChainSnapshot.id).where(
                    OptionChainSnapshot.underlying_name == raw["underlying_name"],
                    OptionChainSnapshot.expiry_date == date.fromisoformat(raw["expiry_date"]),
                    OptionChainSnapshot.snapshot_ts == snapshot_ts,
                )
            )
            if exists is not None:
                skipped += 1
                continue
            db.add(
                OptionChainSnapshot(
                    snapshot_ts=snapshot_ts,
                    underlying_instrument_id=uuid.UUID(str(raw["underlying_instrument_id"])),
                    underlying_name=raw["underlying_name"],
                    expiry_date=date.fromisoformat(raw["expiry_date"]),
                    spot_price=Decimal(str(raw["spot_price"])),
                    atm_strike=Decimal(str(raw["atm_strike"])),
                    pcr_oi=Decimal(str(raw["pcr_oi"])) if raw.get("pcr_oi") is not None else None,
                    pcr_volume=Decimal(str(raw["pcr_volume"])) if raw.get("pcr_volume") is not None else None,
                    chain_payload=raw.get("chain_payload") or {},
                    provenance=raw.get("provenance") or "LIVE",
                    build_started_ts=_parse_ts(raw.get("build_started_ts")),
                    build_finished_ts=_parse_ts(raw.get("build_finished_ts")),
                    quotes_min_ts=_parse_ts(raw.get("quotes_min_ts")),
                    quotes_max_ts=_parse_ts(raw.get("quotes_max_ts")),
                )
            )
            restored += 1
    await db.commit()
    return {"status": "completed", "file": file_name, "restored_rows": restored, "skipped_rows": skipped}
