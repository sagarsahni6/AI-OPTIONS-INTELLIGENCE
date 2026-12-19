"""Purged Walk-Forward LightGBM trainer, recorded option-chain label builder, shadow evaluator & promotion gate."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.model_selection import TimeSeriesSplit
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import calculate_option_trade_charges
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.ml.features import (
    DELIVERY_FEATURE_NAMES,
    OPTIONS_FEATURE_NAMES,
    build_indicator_context_from_ohlcv,
    build_options_feature_vector,
    build_training_matrix_daily,
    compute_chain_feature_context,
)
from app.ml.models import (
    brier_skill_from_metadata,
    compute_file_sha256,
    current_ml_library_versions,
    evaluate_promotion_gate,
    get_delivery_meta_model,
    get_options_meta_model,
    sign_artifact_metadata,
)
from app.models.market import Instrument, MarketCandle, OptionChainSnapshot
from app.models.ml import MLShadowPrediction

logger = get_logger(__name__)


def _extract_atm_leg(chain_payload: dict[str, Any], atm_strike: float, opt_type: str) -> dict[str, Any] | None:
    strikes = chain_payload.get("strikes") or []
    best_leg: dict[str, Any] | None = None
    best_dist: float | None = None
    for row in strikes:
        try:
            k = float(row.get("strike_price") or 0)
        except (TypeError, ValueError):
            continue
        leg = row.get(opt_type)
        if not isinstance(leg, dict):
            continue
        dist = abs(k - atm_strike)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_leg = leg
    return best_leg


def _find_strike_leg(chain_payload: dict[str, Any], strike_str: Any, opt_type: str) -> dict[str, Any] | None:
    target = str(strike_str)
    for row in chain_payload.get("strikes") or []:
        if str(row.get("strike_price")) == target and isinstance(row.get(opt_type), dict):
            return dict(row[opt_type])
    return None


def _mid_or_ltp(leg: dict[str, Any] | None) -> float:
    if not leg:
        return 0.0
    try:
        bid = float(leg.get("bid_price") or 0)
        ask = float(leg.get("ask_price") or 0)
        if bid > 0 and ask > 0 and ask >= bid:
            return 0.5 * (bid + ask)
        return float(leg.get("ltp") or 0)
    except (TypeError, ValueError):
        return 0.0


def _leg_price(leg: dict[str, Any] | None, side: str, *, entry: bool) -> float | None:
    """Executable price: buys pay ask, sells receive bid (entry and exit).

    No LTP fallback (E1): a leg without the required side of the quote has
    no executable market, so the candidate/label is skipped rather than
    priced at a fabricated tight market.
    """
    if not leg:
        return None
    if side == "BUY":
        raw = leg.get("ask_price") if entry else leg.get("bid_price")
    else:
        raw = leg.get("bid_price") if entry else leg.get("ask_price")
    if raw is None:
        return None
    try:
        price = float(raw or 0.0)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _strike_rows(chain_payload: dict[str, Any]) -> list[tuple[float, dict[str, Any]]]:
    rows: list[tuple[float, dict[str, Any]]] = []
    for row in chain_payload.get("strikes") or []:
        if not isinstance(row, dict):
            continue
        try:
            strike = float(row.get("strike_price") or 0.0)
        except (TypeError, ValueError):
            continue
        if strike > 0:
            rows.append((strike, row))
    return sorted(rows, key=lambda item: item[0])


def _leg_at(rows: list[tuple[float, dict[str, Any]]], strike: float, opt_type: str) -> dict[str, Any] | None:
    for k, row in rows:
        if abs(k - strike) < 1e-9 and isinstance(row.get(opt_type), dict):
            return dict(row[opt_type])
    return None


def _nearest_strike(rows: list[tuple[float, dict[str, Any]]], target: float) -> float | None:
    if not rows:
        return None
    return min((k for k, _row in rows), key=lambda k: abs(k - target))


def _candidate_structures(
    rows: list[tuple[float, dict[str, Any]]],
    *,
    spot: float,
    atm_strike: float,
) -> list[dict[str, Any]]:
    """Defined-risk candidate structures constructible from one recorded chain."""
    strikes = [k for k, _row in rows]
    if not strikes:
        return []
    atm = _nearest_strike(rows, atm_strike or spot)
    if atm is None:
        return []
    above = [k for k in strikes if k > atm]
    below = [k for k in strikes if k < atm]
    candidates: list[dict[str, Any]] = []

    def add(name: str, direction: str, category: str, legs: list[tuple[str, float, str]]) -> None:
        built: list[dict[str, Any]] = []
        for opt_type, strike, side in legs:
            leg = _leg_at(rows, strike, opt_type)
            price = _leg_price(leg, side, entry=True)
            if leg is None or price is None:
                return
            built.append({"option_type": opt_type, "strike": strike, "side": side, "entry_price": price})
        candidates.append(
            {"name": name, "direction": direction, "category": category, "legs": built}
        )

    add("LONG_ATM_CALL", "BULLISH", "BUYING", [("CE", atm, "BUY")])
    add("LONG_ATM_PUT", "BEARISH", "BUYING", [("PE", atm, "BUY")])
    if above:
        add("BULL_CALL_SPREAD", "BULLISH", "BUYING", [("CE", atm, "BUY"), ("CE", above[0], "SELL")])
    if below:
        add("BEAR_PUT_SPREAD", "BEARISH", "BUYING", [("PE", atm, "BUY"), ("PE", below[-1], "SELL")])
    if len(below) >= 2:
        add(
            "BULL_PUT_CREDIT_SPREAD",
            "BULLISH",
            "DEFINED_RISK_SELLING",
            [("PE", below[-1], "SELL"), ("PE", below[-2], "BUY")],
        )
    if len(above) >= 2:
        add(
            "BEAR_CALL_CREDIT_SPREAD",
            "BEARISH",
            "DEFINED_RISK_SELLING",
            [("CE", above[0], "SELL"), ("CE", above[1], "BUY")],
        )
    if len(below) >= 2 and len(above) >= 2:
        add(
            "IRON_CONDOR",
            "NEUTRAL",
            "DEFINED_RISK_SELLING",
            [
                ("PE", below[-1], "SELL"),
                ("PE", below[-2], "BUY"),
                ("CE", above[0], "SELL"),
                ("CE", above[1], "BUY"),
            ],
        )
    return candidates


def _structure_economics(candidate: dict[str, Any], *, lot_size: int) -> dict[str, float] | None:
    legs = candidate["legs"]
    net_entry = 0.0  # positive = debit paid, negative = credit received
    entry_charges = 0.0
    for leg in legs:
        price = float(leg["entry_price"])
        charges = calculate_option_trade_charges(
            side=leg["side"], price=Decimal(str(price)), quantity=lot_size
        ).total_charges_inr
        entry_charges += float(charges)
        net_entry += price if leg["side"] == "BUY" else -price
    strikes = [float(leg["strike"]) for leg in legs]
    width = (max(strikes) - min(strikes)) if len(strikes) > 1 else 0.0
    if net_entry >= 0:
        max_loss = net_entry * lot_size + entry_charges
        max_profit = (width - net_entry) * lot_size - entry_charges if width > 0 else net_entry * lot_size
    else:
        credit = abs(net_entry)
        max_loss = (width - credit) * lot_size + entry_charges if width > credit else entry_charges
        max_profit = credit * lot_size - entry_charges
    if max_loss <= 0:
        return None
    return {
        "net_entry": net_entry,
        "entry_charges": entry_charges,
        "max_loss_inr": max_loss,
        "max_profit_inr": max_profit,
        "width": width,
    }


def _exit_value_inr(
    candidate: dict[str, Any],
    fut_rows: list[tuple[float, dict[str, Any]]],
    *,
    lot_size: int,
) -> tuple[float, float] | None:
    """Net P&L and exit charges if the structure is closed on a future chain."""
    pnl = 0.0
    exit_charges = 0.0
    for leg in candidate["legs"]:
        fut_leg = _leg_at(fut_rows, float(leg["strike"]), str(leg["option_type"]))
        exit_price = _leg_price(fut_leg, str(leg["side"]), entry=False)
        if exit_price is None:
            return None
        entry_price = float(leg["entry_price"])
        if leg["side"] == "BUY":
            pnl += (exit_price - entry_price) * lot_size
            exit_side = "SELL"
        else:
            pnl += (entry_price - exit_price) * lot_size
            exit_side = "BUY"
        exit_charges += float(
            calculate_option_trade_charges(
                side=exit_side, price=Decimal(str(exit_price)), quantity=lot_size
            ).total_charges_inr
        )
    return pnl, exit_charges


def _managed_exit(
    candidate: dict[str, Any],
    economics: dict[str, float],
    future_snaps: list[OptionChainSnapshot],
    *,
    lot_size: int,
) -> tuple[float, str] | None:
    """Walk future snapshots applying 50% TP / 1x-credit stop / strike-touch / time exits."""
    net_entry = economics["net_entry"]
    is_credit = net_entry < 0
    credit = abs(net_entry)
    last_result: tuple[float, float] | None = None
    for snap in future_snaps:
        payload = snap.chain_payload if isinstance(snap.chain_payload, dict) else {}
        fut_rows = _strike_rows(payload)
        result = _exit_value_inr(candidate, fut_rows, lot_size=lot_size)
        if result is None:
            continue
        gross_pnl, exit_charges = result
        net_pnl = gross_pnl - economics["entry_charges"] - exit_charges
        last_result = (net_pnl, exit_charges)
        spot = float(snap.spot_price)
        if is_credit:
            # Position value (buyback cost) per share implied by gross P&L.
            value = credit - gross_pnl / lot_size
            if value <= 0.5 * credit:
                return net_pnl, "TAKE_PROFIT_50PCT_CREDIT"
            if value >= 2.0 * credit:
                return net_pnl, "STOP_1X_CREDIT"
            crossed = any(
                (spot <= float(leg["strike"]) if leg["option_type"] == "PE" else spot >= float(leg["strike"]))
                for leg in candidate["legs"]
                if leg["side"] == "SELL"
            )
            if crossed:
                return net_pnl, "SHORT_STRIKE_TOUCH"
        else:
            debit = net_entry
            target = 0.5 * economics["max_profit_inr"] if economics["width"] > 0 else 0.5 * debit * lot_size
            if net_pnl >= target:
                return net_pnl, "TAKE_PROFIT_50PCT_MAX_PROFIT"
            if net_pnl <= -0.5 * debit * lot_size:
                return net_pnl, "STOP_50PCT_DEBIT"
    if last_result is None:
        return None
    return last_result[0], "TIME_EXIT"


async def build_option_chain_outcome_dataset(
    db: AsyncSession,
    *,
    horizon_minutes: int = 30,
    target_return_pct: float = 12.0,
    slippage_bps: float = 15.0,
    start_date: date | None = None,
    end_date: date | None = None,
    include_paper: bool = False,
    page_size: int = 2000,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict[str, Any]]:
    """Labeled dataset from recorded-chain strategy-leg outcomes with managed exits.

    Labels are net R-multiples after bid/ask fills and full statutory costs.
    Features come from the shared serving builder fed with real chain features
    (GEX/flip/PCR/skew/walls from strikes, IVP/VRP from prior snapshots) and
    causal candle indicators. No PCR-direction rule and no proxy features.

    Provenance is enforced (E6): only LIVE snapshots train by default.
    Snapshots load by date range with keyset pagination (E7) instead of a
    full-table select.
    """
    del target_return_pct, slippage_bps  # superseded by bid/ask + full-cost accounting
    allowed_provenance = ("LIVE", "PAPER") if include_paper else ("LIVE",)
    provenance_mix: dict[str, int] = {}
    snaps: list[OptionChainSnapshot] = []
    last_key: tuple[str, Any, datetime] | None = None
    while True:
        query = select(OptionChainSnapshot).where(
            OptionChainSnapshot.provenance.in_(allowed_provenance)
        )
        if start_date is not None:
            query = query.where(
                OptionChainSnapshot.snapshot_ts
                >= to_utc(datetime.combine(start_date, time(9, 15), tzinfo=IST))
            )
        if end_date is not None:
            query = query.where(
                OptionChainSnapshot.snapshot_ts
                <= to_utc(datetime.combine(end_date, time(15, 45), tzinfo=IST))
            )
        if last_key is not None:
            from sqlalchemy import tuple_

            query = query.where(
                tuple_(
                    OptionChainSnapshot.underlying_name,
                    OptionChainSnapshot.expiry_date,
                    OptionChainSnapshot.snapshot_ts,
                )
                > tuple_(*last_key)
            )
        query = query.order_by(
            OptionChainSnapshot.underlying_name.asc(),
            OptionChainSnapshot.expiry_date.asc(),
            OptionChainSnapshot.snapshot_ts.asc(),
        ).limit(max(1, int(page_size)))
        page = list((await db.scalars(query)).all())
        if not page:
            break
        snaps.extend(page)
        tail = page[-1]
        last_key = (tail.underlying_name, tail.expiry_date, to_utc(tail.snapshot_ts))
        if len(page) < max(1, int(page_size)):
            break
    for s in snaps:
        key = str(s.provenance or "LIVE")
        provenance_mix[key] = provenance_mix.get(key, 0) + 1

    by_series: dict[tuple[str, Any], list[OptionChainSnapshot]] = {}
    for s in snaps:
        by_series.setdefault((s.underlying_name, s.expiry_date), []).append(s)

    lot_by_instrument: dict[Any, int] = {}
    inst_ids = {s.underlying_instrument_id for s in snaps}
    if inst_ids:
        for inst in (await db.scalars(select(Instrument).where(Instrument.id.in_(inst_ids)))).all():
            lot_by_instrument[inst.id] = int(inst.lot_size or 1)

    candles_by_symbol = await _load_candles_by_symbol(db, timeframe="5m", limit_per_symbol=5000)

    x_rows: list[np.ndarray] = []
    y_rows: list[int] = []
    t_rows: list[int] = []
    r_rows: list[float] = []
    min_ts: str | None = None
    max_ts: str | None = None
    exit_reasons: dict[str, int] = {}

    horizon_delta = timedelta(minutes=max(1, horizon_minutes))

    for (u_name, exp_dt), series in by_series.items():
        if len(series) < 2:
            continue
        series_ts = [to_utc(s.snapshot_ts) for s in series]
        # Causal IV history (prior snapshots only) for IVP; spot history for VRP.
        atm_iv_history: list[float] = []
        spot_history: list[float] = []
        for idx, cur in enumerate(series):
            cur_ts = series_ts[idx]
            payload = cur.chain_payload if isinstance(cur.chain_payload, dict) else {}
            spot = float(cur.spot_price)
            chain_ctx = compute_chain_feature_context(payload, spot_price=spot)
            atm_iv = chain_ctx.get("atm_iv_pct")

            future = [
                series[j]
                for j in range(idx + 1, len(series))
                if series_ts[j] <= cur_ts + horizon_delta
            ]
            if future:
                rows = _strike_rows(payload)
                candidates = _candidate_structures(rows, spot=spot, atm_strike=float(cur.atm_strike))
                lot_size = lot_by_instrument.get(cur.underlying_instrument_id, 65)

                # IVP from prior ATM IV observations only (min 20).
                ivp: float | None = None
                payload_ivp = payload.get("iv_percentile")
                if payload_ivp is not None:
                    ivp = float(payload_ivp)
                elif atm_iv is not None and len(atm_iv_history) >= 20:
                    ivp = round(100.0 * sum(1 for v in atm_iv_history if v <= float(atm_iv)) / len(atm_iv_history), 2)
                # VRP: ATM IV minus realized vol from prior snapshot spots.
                vrp: float | None = None
                payload_vrp = payload.get("vrp_pct")
                if payload_vrp is not None:
                    vrp = float(payload_vrp)
                elif atm_iv is not None and len(spot_history) >= 20:
                    rets = [
                        math.log(spot_history[i] / spot_history[i - 1])
                        for i in range(1, len(spot_history))
                        if spot_history[i - 1] > 0
                    ]
                    if len(rets) >= 10:
                        mean_r = sum(rets) / len(rets)
                        var = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
                        realized = math.sqrt(var) * math.sqrt(252 * 75) * 100.0
                        vrp = round(float(atm_iv) - realized, 2)

                ind_ctx = build_indicator_context_from_ohlcv(
                    candles_by_symbol.get(u_name.upper(), pd.DataFrame()),
                    as_of_epoch=float(cur_ts.timestamp()),
                )
                dte_days = max(0, (exp_dt - to_ist(cur_ts).date()).days)
                remaining_em = payload.get("expected_move_points")
                if remaining_em is None and atm_iv is not None:
                    remaining_em = spot * float(atm_iv) / 100.0 * math.sqrt(max(dte_days, 1) / 365.0)

                for candidate in candidates:
                    economics = _structure_economics(candidate, lot_size=lot_size)
                    if economics is None:
                        continue
                    managed = _managed_exit(candidate, economics, future, lot_size=lot_size)
                    if managed is None:
                        continue
                    net_pnl, exit_reason = managed
                    net_r = net_pnl / economics["max_loss_inr"]
                    label = 1 if net_r > 0 else 0
                    exit_reasons[exit_reason] = exit_reasons.get(exit_reason, 0) + 1

                    be_dist: float | None = None
                    if economics["net_entry"] < 0:
                        credit = abs(economics["net_entry"])
                        bes = []
                        for leg in candidate["legs"]:
                            if leg["side"] == "SELL":
                                strike = float(leg["strike"])
                                bes.append(strike - credit if leg["option_type"] == "PE" else strike + credit)
                        if bes:
                            be_dist = min(abs(be - spot) for be in bes)
                    else:
                        be_dist = economics["net_entry"]
                    rr = (
                        economics["max_profit_inr"] / economics["max_loss_inr"]
                        if economics["max_loss_inr"] > 0
                        else 1.5
                    )
                    feat_vec, _ = build_options_feature_vector(
                        {
                            "spot_price": spot,
                            "direction": candidate["direction"],
                            "strategy_category": candidate["category"],
                            "leg_count": len(candidate["legs"]),
                            "reward_to_risk": rr,
                            "chain_payload": payload,
                            "pcr_oi": float(cur.pcr_oi) if cur.pcr_oi is not None else chain_ctx.get("pcr_oi"),
                            "iv_percentile": ivp,
                            "vrp_pct": vrp,
                            "dte_days": dte_days,
                            "breakeven_dist_pts": be_dist,
                            "remaining_em_pts": float(remaining_em) if remaining_em is not None else None,
                            **ind_ctx,
                        }
                    )
                    x_rows.append(feat_vec)
                    y_rows.append(label)
                    t_rows.append(int(cur_ts.timestamp()))
                    r_rows.append(float(max(-2.0, min(4.0, net_r))))
                    iso = cur_ts.isoformat()
                    if min_ts is None or iso < min_ts:
                        min_ts = iso
                    if max_ts is None or iso > max_ts:
                        max_ts = iso

            if atm_iv is not None:
                atm_iv_history.append(float(atm_iv))
            spot_history.append(spot)

    label_definition = (
        f"Recorded-chain defined-risk strategy-leg outcomes over {horizon_minutes}m with managed exits "
        "(50% credit TP / 1x-credit stop / short-strike touch / time), bid/ask fills, full statutory costs; "
        "label = net R > 0"
    )
    if not x_rows:
        return (
            np.empty((0, len(OPTIONS_FEATURE_NAMES)), dtype=np.float32),
            np.empty((0,), dtype=np.int32),
            np.empty((0,), dtype=np.int64),
            np.empty((0,), dtype=np.float32),
            {
                "label_source": "option_chain_snapshots",
                "source": "option_chain_snapshots",
                "date_range": "empty",
                "label_definition": label_definition,
                "provenance_mix": provenance_mix,
                "snapshots_loaded": len(snaps),
            },
        )

    return (
        np.vstack(x_rows).astype(np.float32),
        np.asarray(y_rows, dtype=np.int32),
        np.asarray(t_rows, dtype=np.int64),
        np.asarray(r_rows, dtype=np.float32),
        {
            "label_source": "option_chain_snapshots",
            "source": "option_chain_snapshots",
            "date_range": f"{min_ts}..{max_ts}",
            "label_definition": label_definition,
            "exit_reasons": exit_reasons,
            "provenance_mix": provenance_mix,
            "snapshots_loaded": len(snaps),
        },
    )



async def evaluate_shadow_model_performance(
    db: AsyncSession,
    *,
    artifact_name: str = "options_meta_lgbm",
    horizon_minutes: int = 30,
) -> dict[str, Any]:
    """Settle & compute shadow-mode duration (days) and expectancy delta vs baseline."""
    rows = (
        await db.scalars(
            select(MLShadowPrediction)
            .where(MLShadowPrediction.artifact_name == artifact_name)
            .order_by(MLShadowPrediction.feature_ts.asc())
        )
    ).all()
    if not rows:
        return {
            "artifact_name": artifact_name,
            "total_predictions": 0,
            "evaluated_predictions": 0,
            "shadow_days": 0,
            "baseline_expectancy_inr": 0.0,
            "filtered_expectancy_inr": 0.0,
            "expectancy_delta_inr": 0.0,
            "promotion_eligible": False,
        }

    # Attempt settlement against recorded OptionChainSnapshot rows for unevaluated rows
    horizon_delta = timedelta(minutes=horizon_minutes)
    settled_new = 0
    for r in rows:
        if r.outcome_evaluated:
            continue
        ts_utc = to_utc(r.feature_ts)
        entry_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == r.underlying_name,
                OptionChainSnapshot.snapshot_ts >= ts_utc - timedelta(minutes=2),
                OptionChainSnapshot.snapshot_ts <= ts_utc + timedelta(minutes=2),
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(1)
        )
        exit_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == r.underlying_name,
                OptionChainSnapshot.snapshot_ts >= ts_utc + horizon_delta,
                OptionChainSnapshot.snapshot_ts <= ts_utc + horizon_delta + timedelta(minutes=60),
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(1)
        )
        if entry_snap and exit_snap:
            opt_t = "PE" if r.direction == "BEARISH" else "CE"
            e_leg = _extract_atm_leg(entry_snap.chain_payload, float(entry_snap.atm_strike), opt_t)
            x_leg = _find_strike_leg(
                exit_snap.chain_payload,
                (e_leg or {}).get("strike_price", entry_snap.atm_strike),
                opt_t,
            ) or _extract_atm_leg(exit_snap.chain_payload, float(exit_snap.atm_strike), opt_t)
            # Long-option shadow settlement at executable bid/ask with full costs.
            entry_px = _leg_price(e_leg, "BUY", entry=True)
            exit_px = _leg_price(x_leg, "BUY", entry=False)
            if entry_px is not None and exit_px is not None:
                lot_size = int((e_leg or {}).get("lot_size") or 65)
                inst = await db.get(Instrument, entry_snap.underlying_instrument_id)
                if inst is not None and inst.lot_size:
                    lot_size = int(inst.lot_size)
                entry_charges = float(
                    calculate_option_trade_charges(
                        side="BUY", price=Decimal(str(entry_px)), quantity=lot_size
                    ).total_charges_inr
                )
                exit_charges = float(
                    calculate_option_trade_charges(
                        side="SELL", price=Decimal(str(exit_px)), quantity=lot_size
                    ).total_charges_inr
                )
                net_pnl = (exit_px - entry_px) * lot_size - entry_charges - exit_charges
                ret_pct = (net_pnl / max(1.0, entry_px * lot_size)) * 100.0
                r.realized_return_pct = round(ret_pct, 4)  # type: ignore[assignment]
                r.realized_pnl_inr = round(net_pnl, 2)  # type: ignore[assignment]
                r.realized_label = 1 if net_pnl > 0 else 0
                r.outcome_evaluated = True
                r.evaluated_at = utc_now()
                settled_new += 1

    if settled_new > 0:
        await db.commit()

    evaluated = [r for r in rows if r.outcome_evaluated and r.realized_pnl_inr is not None]
    first_ts = to_utc(rows[0].feature_ts)
    last_ts = to_utc(rows[-1].feature_ts)
    shadow_days = max(0, (last_ts - first_ts).days)

    if not evaluated:
        return {
            "artifact_name": artifact_name,
            "total_predictions": len(rows),
            "evaluated_predictions": 0,
            "shadow_days": shadow_days,
            "baseline_expectancy_inr": 0.0,
            "filtered_expectancy_inr": 0.0,
            "expectancy_delta_inr": 0.0,
            "promotion_eligible": False,
        }

    all_pnls = [float(r.realized_pnl_inr) for r in evaluated]
    min_prob = float(get_settings().ml_min_win_prob_pct)
    filt_pnls = [float(r.realized_pnl_inr) for r in evaluated if float(r.predicted_prob_pct) >= min_prob]
    base_exp = sum(all_pnls) / len(all_pnls)
    filt_exp = (sum(filt_pnls) / len(filt_pnls)) if filt_pnls else base_exp
    delta_exp = filt_exp - base_exp
    min_days = int(get_settings().ml_min_shadow_days)
    return {
        "artifact_name": artifact_name,
        "total_predictions": len(rows),
        "evaluated_predictions": len(evaluated),
        "shadow_days": shadow_days,
        "baseline_expectancy_inr": round(base_exp, 2),
        "filtered_expectancy_inr": round(filt_exp, 2),
        "expectancy_delta_inr": round(delta_exp, 2),
        "promotion_eligible": shadow_days >= min_days
        and delta_exp > 0.0
        and len(evaluated) >= int(get_settings().ml_min_evaluated_predictions),
    }


def _ist_day(epoch_seconds: float) -> Any:
    return to_ist(datetime.fromtimestamp(float(epoch_seconds), tz=to_utc(utc_now()).tzinfo)).date()


def _day_groups(ts: np.ndarray) -> tuple[np.ndarray, list[Any]]:
    days = np.asarray([_ist_day(float(v)) for v in ts], dtype=object)
    return days, sorted(set(days.tolist()))


def _fit_lgbm(x: np.ndarray, y: np.ndarray, params: dict[str, Any]) -> Any:
    clf = lgb.LGBMClassifier(**params)
    clf.fit(x, y)
    return clf


def _raw_scores(clf: Any, x: np.ndarray) -> np.ndarray:
    return np.asarray(clf.booster_.predict(x, raw_score=True), dtype=np.float64)


def _fit_calibrator(raw: np.ndarray, y: np.ndarray) -> LogisticRegression:
    calibrator = LogisticRegression(C=1.0, max_iter=500)
    calibrator.fit(raw.reshape(-1, 1), y)
    return calibrator


def _calibrated_probs(calibrator: LogisticRegression, raw: np.ndarray) -> np.ndarray:
    return np.clip(calibrator.predict_proba(raw.reshape(-1, 1))[:, 1], 0.01, 0.99)


def _select_threshold(probs: np.ndarray, y: np.ndarray, r: np.ndarray) -> float:
    """Pick the profit-factor-best threshold on the inner calibration fold only."""
    best_thresh = 0.54
    best_pf = -1.0
    for thresh in (0.50, 0.54, 0.58, 0.62, 0.66, 0.70):
        mask = probs >= thresh
        if int(np.sum(mask)) < 20:
            continue
        sel_r = r[mask]
        gross_win = float(np.sum(sel_r[sel_r > 0]))
        gross_loss = abs(float(np.sum(sel_r[sel_r < 0])))
        pf = gross_win / gross_loss if gross_loss > 0 else (2.0 if gross_win > 0 else 0.0)
        if pf > best_pf:
            best_pf = pf
            best_thresh = float(thresh)
    return best_thresh


def _purged_walk_forward_train(
    *,
    x: np.ndarray,
    y: np.ndarray,
    ts: np.ndarray,
    net_r: np.ndarray,
    feature_names: tuple[str, ...],
    artifact_name: str,
    model_dir: Path,
    purge_gap_samples: int = 30,
    min_roc_auc: float = 0.55,
    min_profit_factor: float = 1.10,
    min_shadow_days: int = 28,
    label_source: str = "underlying_candle_proxy",
    provenance_source: str = "market_candles",
    date_range: str | None = None,
    label_definition: str = "Triple-barrier candle return label",
    shadow_eval: dict[str, Any] | None = None,
    label_horizon_days: int = 1,
) -> dict[str, Any]:
    """Day-grouped purged CV with nested calibration; metrics on untouched outer folds."""
    del purge_gap_samples  # superseded by day-grouped purge + embargo
    n = len(y)
    if n < 250 or len(np.unique(y)) < 2:
        return {
            "artifact": artifact_name,
            "promoted": False,
            "shadow_only": True,
            "sample_count": int(n),
            "reason": "INSUFFICIENT_SAMPLES_OR_SINGLE_CLASS",
        }

    order = np.argsort(ts, kind="mergesort")
    x_s = x[order]
    y_s = y[order]
    r_s = net_r[order]
    ts_s = ts[order]
    days, unique_days = _day_groups(ts_s)
    embargo_days = max(1, int(label_horizon_days))
    if len(unique_days) < 6:
        return {
            "artifact": artifact_name,
            "promoted": False,
            "shadow_only": True,
            "sample_count": int(n),
            "reason": "INSUFFICIENT_TRADING_DAYS_FOR_DAY_GROUPED_CV",
            "trading_days": len(unique_days),
        }

    lgb_params: dict[str, Any] = {
        "n_estimators": 140,
        "learning_rate": 0.04,
        "max_depth": 4,
        "num_leaves": 12,
        "min_child_samples": max(20, min(60, n // 25)),
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "reg_alpha": 1.0,
        "reg_lambda": 2.0,
        "random_state": 42,
        "verbosity": -1,
    }

    day_index = {day: idx for idx, day in enumerate(unique_days)}
    day_pos = np.asarray([day_index[d] for d in days], dtype=int)

    def _mask_for_days(day_positions: list[int]) -> np.ndarray:
        return np.isin(day_pos, np.asarray(day_positions, dtype=int))

    n_outer = min(5, max(2, len(unique_days) // 3))
    splitter = TimeSeriesSplit(n_splits=n_outer)
    outer_probs: list[float] = []
    outer_raw: list[float] = []
    outer_y: list[int] = []
    outer_r: list[float] = []
    outer_selected: list[bool] = []
    fold_thresholds: list[float] = []

    for train_day_idx, test_day_idx in splitter.split(np.asarray(unique_days, dtype=object)):
        test_start_pos = int(test_day_idx[0])
        # Purge + embargo: drop train days whose label horizon can reach the test window.
        outer_train_days = [int(d) for d in train_day_idx if int(d) < test_start_pos - embargo_days + 1]
        outer_train_days = [d for d in outer_train_days if d <= test_start_pos - embargo_days]
        if len(outer_train_days) < 3:
            continue
        cal_count = max(1, len(outer_train_days) // 4)
        fit_end = len(outer_train_days) - cal_count - embargo_days
        fit_days = outer_train_days[:fit_end] if fit_end > 0 else []
        cal_days = outer_train_days[-cal_count:]
        if len(fit_days) < 2 or not cal_days:
            continue
        fit_mask = _mask_for_days(fit_days)
        cal_mask = _mask_for_days(cal_days)
        test_mask = _mask_for_days([int(d) for d in test_day_idx])
        if len(np.unique(y_s[fit_mask])) < 2 or len(np.unique(y_s[cal_mask])) < 2:
            continue
        if len(np.unique(y_s[test_mask])) < 1 or int(np.sum(test_mask)) < 10:
            continue

        inner_clf = _fit_lgbm(x_s[fit_mask], y_s[fit_mask], lgb_params)
        cal_raw = _raw_scores(inner_clf, x_s[cal_mask])
        calibrator = _fit_calibrator(cal_raw, y_s[cal_mask])
        cal_probs = _calibrated_probs(calibrator, cal_raw)
        thresh = _select_threshold(cal_probs, y_s[cal_mask], r_s[cal_mask])
        fold_thresholds.append(thresh)

        test_raw = _raw_scores(inner_clf, x_s[test_mask])
        test_probs = _calibrated_probs(calibrator, test_raw)
        outer_probs.extend(float(v) for v in test_probs)
        outer_raw.extend(float(v) for v in test_raw)
        outer_y.extend(int(v) for v in y_s[test_mask])
        outer_r.extend(float(v) for v in r_s[test_mask])
        outer_selected.extend(bool(v) for v in (test_probs >= thresh))

    if len(outer_y) < 100 or len(set(outer_y)) < 2 or not fold_thresholds:
        return {
            "artifact": artifact_name,
            "promoted": False,
            "shadow_only": True,
            "sample_count": int(n),
            "reason": "INSUFFICIENT_OUTER_FOLDS",
            "trading_days": len(unique_days),
        }

    outer_probs_arr = np.asarray(outer_probs, dtype=np.float64)
    outer_y_arr = np.asarray(outer_y, dtype=int)
    outer_r_arr = np.asarray(outer_r, dtype=float)
    selected_mask = np.asarray(outer_selected, dtype=bool)
    if int(np.sum(selected_mask)) < 25:
        selected_mask = outer_probs_arr >= float(np.quantile(outer_probs_arr, 0.60))

    oos_auc = float(roc_auc_score(outer_y_arr, outer_probs_arr))
    oos_brier = float(brier_score_loss(outer_y_arr, outer_probs_arr))
    base_wr = float(np.mean(outer_y_arr) * 100.0)
    sel_r = outer_r_arr[selected_mask]
    sel_y = outer_y_arr[selected_mask]
    gross_win = float(np.sum(sel_r[sel_r > 0]))
    gross_loss = abs(float(np.sum(sel_r[sel_r < 0])))
    oos_pf = round(gross_win / gross_loss, 3) if gross_loss > 0 else round(max(1.0, gross_win), 3)
    sel_wr = round(float(np.mean(sel_y) * 100.0), 2) if len(sel_y) > 0 else base_wr
    final_threshold = round(float(np.median(np.asarray(fold_thresholds))), 4)

    final_clf = _fit_lgbm(x_s, y_s, lgb_params)
    # Final calibrator is fit on outer-fold raw scores after metrics are fixed;
    # reported metrics above come only from nested-calibrated outer folds.
    final_calibrator = _fit_calibrator(np.asarray(outer_raw, dtype=np.float64), outer_y_arr)

    importances = [
        {"feature": fname, "importance": int(imp)}
        for fname, imp in sorted(
            zip(feature_names, final_clf.booster_.feature_importance(importance_type="gain"), strict=False),
            key=lambda kv: kv[1],
            reverse=True,
        )[:8]
    ]

    lib_versions = current_ml_library_versions()
    eff_range = date_range or f"epoch:{int(ts.min())}..{int(ts.max())}"
    eff_shadow_eval = shadow_eval if isinstance(shadow_eval, dict) else {
        "shadow_days": 0,
        "evaluated_predictions": 0,
        "expectancy_delta_inr": 0.0,
    }

    metadata: dict[str, Any] = {
        "artifact": artifact_name,
        "version": f"lgbm-{utc_now().strftime('%Y%m%d%H%M')}",
        "trained_at_utc": utc_now().isoformat(),
        "promoted": True,
        "shadow_only": False,
        "label_source": label_source,
        "library_versions": lib_versions,
        "provenance": {
            "source": provenance_source,
            "date_range": eff_range,
            "label_definition": label_definition,
            "label_source": label_source,
            "library_versions": lib_versions,
        },
        "shadow_eval": eff_shadow_eval,
        "sample_count": int(n),
        "oof_samples": int(len(outer_y_arr)),
        "oos_roc_auc": round(oos_auc, 4),
        "oos_brier_score": round(oos_brier, 4),
        "baseline_win_rate_pct": round(base_wr, 2),
        "filtered_win_rate_pct": sel_wr,
        "oos_profit_factor": oos_pf,
        "filtered_trades_count": int(len(sel_r)),
        "decision_threshold": final_threshold,
        "cv_method": "day_grouped_purged_nested_calibration",
        "cv_trading_days": len(unique_days),
        "cv_outer_folds": len(fold_thresholds),
        "cv_embargo_days": embargo_days,
        "top_features": importances,
        "gate_thresholds": {
            "min_roc_auc": min_roc_auc,
            "min_profit_factor": min_profit_factor,
            "min_shadow_days": min_shadow_days,
            "min_evaluated_predictions": int(get_settings().ml_min_evaluated_predictions),
            "required_label_source": "option_chain_snapshots",
        },
    }
    metadata["brier_skill"] = brier_skill_from_metadata(metadata)

    model_dir.mkdir(parents=True, exist_ok=True)
    joblib_path = model_dir / f"{artifact_name}.joblib"
    meta_path = model_dir / f"{artifact_name}.meta.json"

    joblib.dump(
        {
            "booster": final_clf.booster_,
            "calibrator": final_calibrator,
            "feature_names": list(feature_names),
            "metadata": metadata,
        },
        joblib_path,
        compress=3,
    )
    metadata["sha256"] = compute_file_sha256(joblib_path)
    metadata = sign_artifact_metadata(metadata)

    gate_ok, blockers = evaluate_promotion_gate(
        metadata,
        min_roc_auc=min_roc_auc,
        min_shadow_days=min_shadow_days,
        min_profit_factor=min_profit_factor,
    )
    metadata["promoted"] = gate_ok
    metadata["shadow_only"] = not gate_ok
    metadata["promotion_blockers"] = blockers
    meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return metadata



async def _load_candles_by_symbol(
    db: AsyncSession,
    *,
    timeframe: str,
    limit_per_symbol: int = 1200,
) -> dict[str, pd.DataFrame]:
    rows = (
        await db.execute(
            select(
                Instrument.underlying_name,
                MarketCandle.candle_ts,
                MarketCandle.open_price,
                MarketCandle.high_price,
                MarketCandle.low_price,
                MarketCandle.close_price,
                MarketCandle.volume,
            )
            .join(Instrument, MarketCandle.instrument_id == Instrument.id)
            .where(MarketCandle.timeframe == timeframe)
            .order_by(Instrument.underlying_name, MarketCandle.candle_ts.asc())
        )
    ).all()

    grouped: dict[str, list[dict[str, Any]]] = {}
    for sym, ts, o_px, h_px, l_px, c_px, vol in rows:
        key = str(sym or "").upper()
        grouped.setdefault(key, []).append(
            {
                "ts": int(ts.timestamp()),
                "open": float(o_px),
                "high": float(h_px),
                "low": float(l_px),
                "close": float(c_px),
                "volume": int(vol or 0),
            }
        )
    return {
        sym: pd.DataFrame(items[-limit_per_symbol:])
        for sym, items in grouped.items()
        if len(items) >= 75
    }


async def train_options_model_from_recorded_chains(
    db: AsyncSession,
    *,
    model_dir: str | None = None,
) -> dict[str, Any]:
    """Train Options Meta-Model strictly from recorded OptionChainSnapshot outcomes + shadow gate."""
    settings = get_settings()
    out_dir = Path(model_dir or settings.ml_model_dir)
    x, y, ts, net_r, prov_info = await build_option_chain_outcome_dataset(db)
    shadow_eval = await evaluate_shadow_model_performance(db, artifact_name="options_meta_lgbm")

    if len(y) == 0:
        return {
            "artifact": "options_meta_lgbm",
            "promoted": False,
            "shadow_only": True,
            "sample_count": 0,
            "reason": "NO_RECORDED_OPTION_CHAIN_OUTCOMES",
            "shadow_eval": shadow_eval,
        }

    meta = _purged_walk_forward_train(
        x=x,
        y=y,
        ts=ts,
        net_r=net_r,
        feature_names=OPTIONS_FEATURE_NAMES,
        artifact_name="options_meta_lgbm",
        model_dir=out_dir,
        purge_gap_samples=20,
        min_roc_auc=float(settings.ml_min_oos_auc),
        min_shadow_days=int(settings.ml_min_shadow_days),
        label_source="option_chain_snapshots",
        provenance_source=str(prov_info["source"]),
        date_range=str(prov_info["date_range"]),
        label_definition=str(prov_info["label_definition"]),
        shadow_eval=shadow_eval,
        label_horizon_days=1,
    )
    get_options_meta_model().invalidate()
    return meta


async def train_and_validate_meta_models(
    db: AsyncSession,
    *,
    model_dir: str | None = None,
) -> dict[str, Any]:
    """Train & validate meta-models from recorded outcomes only (no candle-proxy options labels)."""
    settings = get_settings()
    out_dir = Path(model_dir or settings.ml_model_dir)

    # Options meta-model: recorded-chain strategy-leg outcomes only. With too
    # few recorded outcomes it stays shadow-only instead of falling back to
    # underlying-candle proxy labels.
    chain_meta = await train_options_model_from_recorded_chains(db, model_dir=str(out_dir))
    if chain_meta.get("sample_count", 0) >= 250:
        opt_meta = chain_meta
    else:
        opt_meta = {
            "artifact": "options_meta_lgbm",
            "promoted": False,
            "shadow_only": True,
            "sample_count": int(chain_meta.get("sample_count") or 0),
            "reason": chain_meta.get("reason") or "INSUFFICIENT_RECORDED_CHAIN_OUTCOMES",
            "shadow_eval": chain_meta.get("shadow_eval"),
        }

    # Equity Delivery 1D Meta-Model (candle proxy -> shadow until promoted)
    bars_1d = await _load_candles_by_symbol(db, timeframe="1D", limit_per_symbol=400)
    x1_list, y1_list, t1_list, r1_list = [], [], [], []
    for _sym, df in bars_1d.items():
        x_m, y_m, t_m, r_m = build_training_matrix_daily(df)
        if len(y_m) > 0:
            x1_list.append(x_m)
            y1_list.append(y_m)
            t1_list.append(t_m)
            r1_list.append(r_m)

    if x1_list:
        del_shadow = await evaluate_shadow_model_performance(db, artifact_name="delivery_meta_lgbm")
        del_meta = _purged_walk_forward_train(
            x=np.vstack(x1_list),
            y=np.concatenate(y1_list),
            ts=np.concatenate(t1_list),
            net_r=np.concatenate(r1_list),
            feature_names=DELIVERY_FEATURE_NAMES,
            artifact_name="delivery_meta_lgbm",
            model_dir=out_dir,
            purge_gap_samples=15,
            min_roc_auc=float(settings.ml_min_oos_auc),
            min_shadow_days=int(settings.ml_min_shadow_days),
            label_source="underlying_candle_proxy",
            provenance_source="market_candles_1d",
            label_definition="1D equity triple-barrier forward return proxy (shadow-only)",
            shadow_eval=del_shadow,
            label_horizon_days=12,
        )
    else:
        del_meta = {
            "artifact": "delivery_meta_lgbm",
            "promoted": False,
            "shadow_only": True,
            "sample_count": 0,
            "reason": "NO_1D_CANDLES",
        }

    get_options_meta_model().invalidate()
    get_delivery_meta_model().invalidate()
    return {
        "status": "COMPLETED",
        "model_dir": str(out_dir),
        "options_meta_model": opt_meta,
        "delivery_meta_model": del_meta,
    }


def get_ml_status_summary() -> dict[str, Any]:
    settings = get_settings()
    return {
        "ml_meta_filter_enabled": settings.ml_meta_filter_enabled,
        "ml_min_win_prob_pct": settings.ml_min_win_prob_pct,
        "ml_enforce_promotion_gate": settings.ml_enforce_promotion_gate,
        "ml_min_oos_auc": settings.ml_min_oos_auc,
        "ml_min_shadow_days": settings.ml_min_shadow_days,
        "model_dir": settings.ml_model_dir,
        "runtime_library_versions": current_ml_library_versions(),
        "options_meta_model": get_options_meta_model().get_metadata(),
        "delivery_meta_model": get_delivery_meta_model().get_metadata(),
    }


async def get_ml_shadow_report(db: AsyncSession) -> dict[str, Any]:
    recent = (
        await db.scalars(select(MLShadowPrediction).order_by(desc(MLShadowPrediction.feature_ts)).limit(25))
    ).all()
    return {
        "options_shadow_eval": await evaluate_shadow_model_performance(db, artifact_name="options_meta_lgbm"),
        "delivery_shadow_eval": await evaluate_shadow_model_performance(db, artifact_name="delivery_meta_lgbm"),
        "recent_predictions": [
            {
                "id": str(r.id),
                "artifact_name": r.artifact_name,
                "model_version": r.model_version,
                "underlying_name": r.underlying_name,
                "strategy_code": r.strategy_code,
                "direction": r.direction,
                "predicted_prob_pct": str(r.predicted_prob_pct),
                "shadow_only": r.shadow_only,
                "model_active": r.model_active,
                "outcome_evaluated": r.outcome_evaluated,
                "realized_pnl_inr": str(r.realized_pnl_inr) if r.realized_pnl_inr is not None else None,
                "feature_ts": to_utc(r.feature_ts).isoformat(),
            }
            for r in recent
        ],
    }
