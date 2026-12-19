"""Intraday institutional proxies derived from recorded option chains (E5).

These are *conditioners* for shadow measurement, not scoring inputs: the
engine tags candidates with them and the ledger settles outcomes per state
before any weight is assigned (same evidence gate as the scalp unlock).

- ΔOI build-up classification at ATM±2 strikes between the session's first
  recorded snapshot and the latest: long build-up / short build-up /
  short covering / long unwinding from spot direction × OI direction.
- Futures basis proxy: synthetic forward (put-call parity, recorded by the
  chain recorder) minus spot, in points, at the 09:30 / 13:00 snapshots
  and latest. Labelled honestly as a parity-derived proxy, not a traded
  futures quote.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import IST, to_ist, utc_now
from app.models.market import OptionChainSnapshot

_SESSION_ANCHORS: tuple[tuple[str, time], ...] = (
    ("0930", time(9, 30)),
    ("1300", time(13, 0)),
)


def _dec(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    try:
        return Decimal(str(raw))
    except Exception:
        return None


def _atm_band_oi(snapshot: OptionChainSnapshot) -> dict[str, int] | None:
    payload = snapshot.chain_payload or {}
    strikes = payload.get("strikes") or []
    if not strikes:
        return None
    atm = snapshot.atm_strike
    ordered = sorted(strikes, key=lambda r: abs(Decimal(str(r.get("strike_price") or 0)) - atm))
    band = ordered[:5]  # ATM ± 2 strikes
    call_oi = 0
    put_oi = 0
    seen = False
    for row in band:
        for opt, acc in (("CE", "call"), ("PE", "put")):
            leg = row.get(opt)
            if not isinstance(leg, dict):
                continue
            oi = leg.get("open_interest")
            if oi is None:
                oi = leg.get("oi")
            if oi is None:
                continue
            seen = True
            if acc == "call":
                call_oi += int(oi)
            else:
                put_oi += int(oi)
    if not seen:
        return None
    return {"call_oi": call_oi, "put_oi": put_oi, "total_oi": call_oi + put_oi}


def classify_oi_buildup(*, spot_change: Decimal, oi_change: int) -> str:
    if oi_change == 0 or spot_change == 0:
        return "FLAT"
    if spot_change > 0:
        return "LONG_BUILDUP" if oi_change > 0 else "SHORT_COVERING"
    return "SHORT_BUILDUP" if oi_change > 0 else "LONG_UNWINDING"


def _basis_pts(snapshot: OptionChainSnapshot) -> float | None:
    payload = snapshot.chain_payload or {}
    # A parity forward that was not measured from two-sided ATM quotes is
    # not a basis observation (audit M11): spot-substituted forwards used
    # to report a fabricated 0.00pt basis.
    source = payload.get("forward_source")
    if source is not None and source != "PARITY_TWO_SIDED":
        return None
    forward = _dec(payload.get("synthetic_forward_price"))
    if forward is None:
        return None
    return float((forward - snapshot.spot_price).quantize(Decimal("0.01")))


def _nearest_snapshot(
    snapshots: list[OptionChainSnapshot], anchor_ist: datetime
) -> OptionChainSnapshot | None:
    best: OptionChainSnapshot | None = None
    best_delta: timedelta | None = None
    for snap in snapshots:
        delta = abs(to_ist(snap.snapshot_ts) - anchor_ist)
        if best_delta is None or delta < best_delta:
            best, best_delta = snap, delta
    if best is None or (best_delta is not None and best_delta > timedelta(minutes=20)):
        return None
    return best


async def compute_intraday_institutional_proxies(
    db: AsyncSession,
    *,
    underlying_name: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Session ΔOI build-up + parity-basis proxies from recorded chains."""
    now_ist = to_ist(now_utc or utc_now())
    day_start_ist = datetime.combine(now_ist.date(), time(9, 15), tzinfo=IST)
    all_snapshots = list(
        (
            await db.scalars(
                select(OptionChainSnapshot)
                .where(
                    OptionChainSnapshot.underlying_name == underlying_name.strip().upper(),
                    OptionChainSnapshot.snapshot_ts >= day_start_ist,
                )
                .order_by(OptionChainSnapshot.snapshot_ts.asc(), OptionChainSnapshot.expiry_date.asc())
            )
        ).all()
    )
    # ΔOI must compare the same contracts (audit H6): the recorder writes
    # two expiries per minute, so scope everything to the front expiry
    # instead of pairing nearest-expiry open with next-expiry latest.
    front_expiry = min(
        (s.expiry_date for s in all_snapshots if s.expiry_date >= now_ist.date()),
        default=None,
    )
    snapshots = [s for s in all_snapshots if front_expiry is not None and s.expiry_date == front_expiry]
    if len(snapshots) < 2:
        return {
            "status": "UNAVAILABLE",
            "reason": "fewer than two recorded front-expiry chain snapshots this session",
            "snapshot_count": len(snapshots),
            "expiry_date": front_expiry.isoformat() if front_expiry else None,
            "oi_buildup": None,
            "futures_basis_pts": None,
        }

    first, latest = snapshots[0], snapshots[-1]
    first_oi = _atm_band_oi(first)
    latest_oi = _atm_band_oi(latest)
    if first_oi is None or latest_oi is None:
        return {
            "status": "UNAVAILABLE",
            "reason": "recorded snapshots lack ATM-band OI",
            "snapshot_count": len(snapshots),
            "oi_buildup": None,
            "futures_basis_pts": _basis_pts(latest),
        }

    spot_change = latest.spot_price - first.spot_price
    total_oi_change = latest_oi["total_oi"] - first_oi["total_oi"]
    buildup = classify_oi_buildup(spot_change=spot_change, oi_change=total_oi_change)

    anchors: dict[str, Any] = {}
    for label, anchor_time in _SESSION_ANCHORS:
        anchor_dt = datetime.combine(now_ist.date(), anchor_time, tzinfo=IST)
        snap = _nearest_snapshot(snapshots, anchor_dt)
        anchors[label] = (
            {"basis_pts": _basis_pts(snap), "snapshot_ts_ist": to_ist(snap.snapshot_ts).isoformat()}
            if snap is not None
            else None
        )

    return {
        "status": "AVAILABLE",
        "snapshot_count": len(snapshots),
        "expiry_date": front_expiry.isoformat() if front_expiry else None,
        "oi_buildup": buildup,
        "spot_change_pts": float(spot_change.quantize(Decimal("0.01"))),
        "atm_band_oi_change": total_oi_change,
        "atm_band_call_oi_change": latest_oi["call_oi"] - first_oi["call_oi"],
        "atm_band_put_oi_change": latest_oi["put_oi"] - first_oi["put_oi"],
        "futures_basis_pts": _basis_pts(latest),
        "basis_source": "SYNTHETIC_FORWARD_PARITY",
        "anchors": anchors,
        "first_snapshot_ts_ist": to_ist(first.snapshot_ts).isoformat(),
        "latest_snapshot_ts_ist": to_ist(latest.snapshot_ts).isoformat(),
    }
