from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.backtesting.calibration import calibrate_gamma_blast_parameters
from app.backtesting.data_loader import (
    build_dataset_from_underlying_candles,
    generate_synthetic_historical_dataset,
    load_dataset_from_csv,
    load_dataset_from_recorded_history,
)
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError, ValidationError
from app.core.time_utils import to_ist
from app.database.session import get_db_session
from app.market_data.ingestion.service import MarketDataService
from app.models.backtest import (
    BacktestMetric,
    BacktestReport,
    BacktestRun,
    BacktestTrade,
    HistoricalDatasetRecord,
)
from app.models.user import User

router = APIRouter(prefix="/backtests", tags=["Backtesting"])


class RunBacktestRequest(BaseModel):
    strategy_code: str = Field(default="LONG_CALL_MOMENTUM")
    underlying_name: str = Field(default="NIFTY")
    start_date: date = Field(default=date(2026, 11, 2))
    end_date: date = Field(default=date(2026, 11, 13))
    initial_capital_inr: Decimal = Field(default=Decimal("50000.00"), gt=Decimal("0"))
    stop_loss_pct: Decimal = Field(default=Decimal("0.25"), gt=Decimal("0"), lt=Decimal("1"))
    target_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), lt=Decimal("5"))
    slippage_bps: Decimal = Field(default=Decimal("15.0"), ge=Decimal("0"))
    trailing_sl_pct: Decimal | None = Field(default=None, gt=Decimal("0"), lt=Decimal("1"))
    holding_mode: str = Field(default="INTRADAY", pattern=r"^(INTRADAY|SWING)$")
    asset_class: str = Field(default="OPTIONS", pattern=r"^(OPTIONS|FUTURES|EQUITY)$")
    enable_quant_filters: bool = True
    data_source_mode: str = Field(default="RECORDED_HISTORY", pattern=r"^(RECORDED_HISTORY|SYNTHETIC|CSV|AUTO)$")
    allow_synthetic: bool = False
    dataset_id: uuid.UUID | None = None


class CompareBacktestsRequest(BaseModel):
    strategy_codes: list[str] = Field(
        default_factory=lambda: [
            "LONG_CALL_MOMENTUM",
            "BULL_CALL_SPREAD",
            "BULL_PUT_SPREAD",
            "IRON_CONDOR",
        ],
        min_length=1,
        max_length=10,
    )
    underlying_name: str = Field(default="NIFTY")
    start_date: date = Field(default=date(2026, 11, 2))
    end_date: date = Field(default=date(2026, 11, 13))
    initial_capital_inr: Decimal = Field(default=Decimal("50000.00"), gt=Decimal("0"))
    stop_loss_pct: Decimal = Field(default=Decimal("0.25"), gt=Decimal("0"), lt=Decimal("1"))
    target_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), lt=Decimal("5"))
    slippage_bps: Decimal = Field(default=Decimal("15.0"), ge=Decimal("0"))
    holding_mode: str = Field(default="INTRADAY", pattern=r"^(INTRADAY|SWING)$")
    enable_quant_filters: bool = True
    data_source_mode: str = Field(default="RECORDED_HISTORY", pattern=r"^(RECORDED_HISTORY|SYNTHETIC|CSV|AUTO)$")
    allow_synthetic: bool = False
    dataset_id: uuid.UUID | None = None


class UploadDatasetRequest(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    underlying_name: str = Field(default="NIFTY", min_length=2, max_length=64)
    lot_size: int = Field(default=75, ge=1)
    csv_text: str = Field(min_length=20)


class FetchCandleDatasetRequest(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    underlying_name: str = Field(default="NIFTY", min_length=2, max_length=64)
    timeframe: str = Field(default="5m")
    limit: int = Field(default=120, ge=30, le=500)


class CalibrateGammaBlastRequest(BaseModel):
    underlying_name: str = Field(default="NIFTY")
    start_date: date = Field(default=date(2026, 11, 2))
    end_date: date = Field(default=date(2026, 11, 13))
    initial_capital_inr: Decimal = Field(default=Decimal("50000.00"), gt=Decimal("0"))
    data_source_mode: str = Field(default="RECORDED_HISTORY", pattern=r"^(RECORDED_HISTORY|SYNTHETIC|CSV|AUTO)$")
    allow_synthetic: bool = False
    dataset_id: uuid.UUID | None = None
    limit: int = Field(default=200, ge=30, le=500)


async def _resolve_backtest_dataset(
    db: AsyncSession,
    *,
    underlying_name: str,
    start_date: date,
    end_date: date,
    data_source_mode: str,
    allow_synthetic: bool,
    dataset_id: uuid.UUID | None,
) -> Any:
    """Resolve point-in-time historical dataset, defaulting to recorded chains & blocking implicit synthetic."""
    u_name = underlying_name.strip().upper()
    if dataset_id is not None:
        rec = await db.scalar(select(HistoricalDatasetRecord).where(HistoricalDatasetRecord.id == dataset_id))
        if rec is None:
            raise NotFoundError("HistoricalDataset", str(dataset_id))
        return load_dataset_from_csv(
            rec.csv_payload,
            underlying_name=rec.underlying_name,
            dataset_version=rec.dataset_version,
            lot_size=rec.lot_size,
            data_source=rec.data_source,
        )

    if data_source_mode == "SYNTHETIC":
        if not allow_synthetic:
            raise ValidationError(
                "Synthetic BSM replay requires explicit allow_synthetic=true opt-in."
            )
        return generate_synthetic_historical_dataset(
            underlying_name=u_name,
            start_date=start_date,
            end_date=end_date,
        )

    if data_source_mode == "CSV":
        raise ValidationError("data_source_mode='CSV' requires a valid dataset_id.")

    dataset = await load_dataset_from_recorded_history(
        db,
        underlying_name=u_name,
        start_date=start_date,
        end_date=end_date,
    )
    if dataset is not None:
        return dataset

    if allow_synthetic:
        return generate_synthetic_historical_dataset(
            underlying_name=u_name,
            start_date=start_date,
            end_date=end_date,
        )

    raise ValidationError(
        "Insufficient recorded option-chain snapshots for that date range (< 25 bars); "
        "record snapshots first, upload CSV, or pass allow_synthetic=true explicitly."
    )


@router.get("/datasets")
async def list_datasets(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(HistoricalDatasetRecord)
            .where((HistoricalDatasetRecord.user_id == current_user.id) | (HistoricalDatasetRecord.user_id.is_(None)))
            .order_by(desc(HistoricalDatasetRecord.created_at))
            .limit(50)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "name": r.name,
            "underlying_name": r.underlying_name,
            "data_source": r.data_source,
            "dataset_version": r.dataset_version,
            "start_date": r.start_date.isoformat(),
            "end_date": r.end_date.isoformat(),
            "lot_size": r.lot_size,
            "row_count": r.row_count,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/datasets/upload")
async def upload_historical_dataset(
    payload: UploadDatasetRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    try:
        ds = load_dataset_from_csv(
            payload.csv_text,
            underlying_name=payload.underlying_name,
            lot_size=payload.lot_size,
        )
    except Exception as exc:
        raise ValidationError(f"Invalid historical CSV dataset: {exc}") from exc

    start_dt = to_ist(ds.underlying_bars[0].candle_ts_utc).date()
    end_dt = to_ist(ds.underlying_bars[-1].candle_ts_utc).date()
    row_count = sum(len(v) for v in ds.option_bars_by_ts.values())
    rec = HistoricalDatasetRecord(
        user_id=current_user.id,
        name=payload.name,
        underlying_name=ds.underlying_name,
        data_source=ds.data_source,
        dataset_version=ds.dataset_version,
        start_date=start_dt,
        end_date=end_dt,
        lot_size=payload.lot_size,
        row_count=row_count,
        csv_payload=payload.csv_text,
        metadata_payload={"bar_count": len(ds.underlying_bars)},
    )
    db.add(rec)
    await db.commit()
    return {
        "id": str(rec.id),
        "name": rec.name,
        "underlying_name": rec.underlying_name,
        "data_source": rec.data_source,
        "start_date": rec.start_date.isoformat(),
        "end_date": rec.end_date.isoformat(),
        "row_count": rec.row_count,
    }


@router.post("/datasets/fetch-candles")
async def build_dataset_from_broker_candles(
    payload: FetchCandleDatasetRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    svc = MarketDataService(get_broker_adapter())
    inst, candles = await svc.get_candles(db, payload.underlying_name, timeframe=payload.timeframe, limit=payload.limit)
    if len(candles) < 25:
        raise ValidationError("Insufficient historical candles returned by broker for dataset")
    ds = build_dataset_from_underlying_candles(
        underlying_name=inst.underlying_name,
        candles=candles,
        lot_size=inst.lot_size if inst.lot_size > 1 else 75,
        data_source=f"BROKER_CANDLES_{svc.broker.adapter_name.upper()}",
    )
    csv_lines = [
        "bar_ts,trading_symbol,expiry_date,strike_price,option_type,"
        "open,high,low,close,bid,ask,volume,open_interest,spot_price"
    ]
    for bar in ds.underlying_bars:
        for opt in ds.option_bars_by_ts.get(bar.candle_ts_utc, []):
            csv_lines.append(
                f"{opt.bar_ts_utc.isoformat()},{opt.trading_symbol},{opt.expiry_date.isoformat()},"
                f"{opt.strike_price},{opt.option_type},{opt.open_price},{opt.high_price},{opt.low_price},"
                f"{opt.close_price},{opt.bid_price},{opt.ask_price},{opt.volume},{opt.open_interest},{bar.close_price}"
            )
    csv_payload = "\n".join(csv_lines)
    start_dt = to_ist(ds.underlying_bars[0].candle_ts_utc).date()
    end_dt = to_ist(ds.underlying_bars[-1].candle_ts_utc).date()
    rec = HistoricalDatasetRecord(
        user_id=current_user.id,
        name=payload.name,
        underlying_name=ds.underlying_name,
        data_source=ds.data_source,
        dataset_version=ds.dataset_version,
        start_date=start_dt,
        end_date=end_dt,
        lot_size=75,
        row_count=len(csv_lines) - 1,
        csv_payload=csv_payload,
        metadata_payload={"timeframe": payload.timeframe, "candle_count": len(candles)},
    )
    db.add(rec)
    await db.commit()
    return {
        "id": str(rec.id),
        "name": rec.name,
        "underlying_name": rec.underlying_name,
        "data_source": rec.data_source,
        "start_date": rec.start_date.isoformat(),
        "end_date": rec.end_date.isoformat(),
        "row_count": rec.row_count,
    }


@router.post("")
async def create_backtest(
    payload: RunBacktestRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    backtester = EventDrivenBacktester()
    dataset = await _resolve_backtest_dataset(
        db,
        underlying_name=payload.underlying_name,
        start_date=payload.start_date,
        end_date=payload.end_date,
        data_source_mode=payload.data_source_mode,
        allow_synthetic=payload.allow_synthetic,
        dataset_id=payload.dataset_id,
    )

    cfg = BacktestConfig(
        strategy_code=payload.strategy_code,
        underlying_name=payload.underlying_name.upper(),
        start_date=payload.start_date,
        end_date=payload.end_date,
        initial_capital_inr=payload.initial_capital_inr,
        stop_loss_pct=payload.stop_loss_pct,
        target_pct=payload.target_pct,
        slippage_bps=payload.slippage_bps,
        trailing_sl_pct=payload.trailing_sl_pct,
        holding_mode=payload.holding_mode,
        asset_class=payload.asset_class,
        enable_quant_filters=payload.enable_quant_filters,
    )
    return await backtester.run_and_persist(
        db,
        user_id=current_user.id,
        cfg=cfg,
        dataset=dataset,
        allow_synthetic=payload.allow_synthetic,
    )


@router.post("/calibrate-gamma-blast")
async def calibrate_gamma_blast_route(
    payload: CalibrateGammaBlastRequest,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Run walk-forward SL/target/trailing calibration for EXPIRY_GAMMA_BLAST."""
    dataset = await _resolve_backtest_dataset(
        db,
        underlying_name=payload.underlying_name,
        start_date=payload.start_date,
        end_date=payload.end_date,
        data_source_mode=payload.data_source_mode,
        allow_synthetic=payload.allow_synthetic,
        dataset_id=payload.dataset_id,
    )
    return calibrate_gamma_blast_parameters(
        underlying_name=payload.underlying_name.upper(),
        start_date=payload.start_date,
        end_date=payload.end_date,
        initial_capital_inr=payload.initial_capital_inr,
        dataset=dataset,
    )


@router.post("/compare")
async def compare_strategy_backtests(
    payload: CompareBacktestsRequest,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Compare expectancy, profit factor, drawdown, and net P&L across multiple strategies."""
    backtester = EventDrivenBacktester()
    dataset = await _resolve_backtest_dataset(
        db,
        underlying_name=payload.underlying_name,
        start_date=payload.start_date,
        end_date=payload.end_date,
        data_source_mode=payload.data_source_mode,
        allow_synthetic=payload.allow_synthetic,
        dataset_id=payload.dataset_id,
    )

    comparisons: list[dict[str, Any]] = []
    for code in payload.strategy_codes:
        asset_cls = "EQUITY" if code == "EQUITY_MOMENTUM" else ("FUTURES" if code == "FUTURES_MOMENTUM" else "OPTIONS")
        cfg = BacktestConfig(
            strategy_code=code,
            underlying_name=payload.underlying_name.upper(),
            start_date=payload.start_date,
            end_date=payload.end_date,
            initial_capital_inr=payload.initial_capital_inr,
            stop_loss_pct=payload.stop_loss_pct,
            target_pct=payload.target_pct,
            slippage_bps=payload.slippage_bps,
            holding_mode="SWING" if code.startswith("SWING_") or code == "EQUITY_MOMENTUM" else payload.holding_mode,
            asset_class=asset_cls,
            enable_quant_filters=payload.enable_quant_filters,
        )
        _, metrics, _ = backtester.simulate(dataset, cfg)
        comparisons.append(
            {
                "strategy_code": code,
                "holding_mode": cfg.holding_mode,
                "asset_class": asset_cls,
                **metrics,
            }
        )

    comparisons.sort(key=lambda item: float(item.get("expectancy_inr") or 0.0), reverse=True)
    return {
        "underlying_name": payload.underlying_name.upper(),
        "data_source": dataset.data_source,
        "is_synthetic": bool(dataset.is_synthetic),
        "synthetic_warning": (
            "SYNTHETIC_BSM_REPLAY — Not valid for live strategy promotion" if dataset.is_synthetic else None
        ),
        "count": len(comparisons),
        "results": comparisons,
    }


@router.get("")
async def list_backtests(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=20, ge=1, le=100),
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(BacktestRun)
            .where(BacktestRun.user_id == current_user.id)
            .order_by(desc(BacktestRun.started_at))
            .limit(limit)
        )
    ).all()
    out: list[dict[str, Any]] = []
    for r in rows:
        metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == r.id))
        out.append(
            {
                "id": str(r.id),
                "underlying_name": r.underlying_name,
                "data_source": r.data_source,
                "is_synthetic": r.is_synthetic,
                "dataset_version": r.dataset_version,
                "start_date": r.start_date.isoformat(),
                "end_date": r.end_date.isoformat(),
                "status": r.status,
                "net_pnl_inr": str(metric.net_pnl_inr) if metric else "0.00",
                "total_trades": metric.total_trades if metric else 0,
                "win_rate_pct": str(metric.win_rate_pct) if metric else "0.00",
            }
        )
    return out


@router.get("/{backtest_id}")
async def get_backtest_detail(
    backtest_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    run = await db.scalar(select(BacktestRun).where(BacktestRun.id == backtest_id))
    if run is None:
        raise NotFoundError("Backtest", str(backtest_id))
    metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == run.id))
    report = await db.scalar(select(BacktestReport).where(BacktestReport.backtest_run_id == run.id))
    return {
        "id": str(run.id),
        "underlying_name": run.underlying_name,
        "data_source": run.data_source,
        "is_synthetic": run.is_synthetic,
        "synthetic_warning": (
            "SYNTHETIC_BSM_REPLAY — Not valid for live strategy promotion" if run.is_synthetic else None
        ),
        "dataset_version": run.dataset_version,
        "software_version": run.software_version,
        "start_date": run.start_date.isoformat(),
        "end_date": run.end_date.isoformat(),
        "status": run.status,
        "metrics": {
            "total_trades": metric.total_trades,
            "net_pnl_inr": str(metric.net_pnl_inr),
            "win_rate_pct": str(metric.win_rate_pct),
            "profit_factor": str(metric.profit_factor),
            "expectancy_inr": str(metric.expectancy_inr),
            "max_drawdown_pct": str(metric.max_drawdown_pct),
            "sharpe_ratio": str(metric.sharpe_ratio),
            "deflated_sharpe_ratio": (
                str(metric.deflated_sharpe_ratio) if metric.deflated_sharpe_ratio is not None else None
            ),
            "sortino_ratio": str(metric.sortino_ratio),
            "regime_breakdown": metric.regime_breakdown,
        }
        if metric
        else None,
        "reports": {
            "walk_forward": report.walk_forward_summary,
            "monte_carlo": report.monte_carlo_summary,
            "sensitivity": report.sensitivity_summary,
            "benchmark_comparison": report.benchmark_comparison,
            "equity_curve": report.equity_curve,
        }
        if report
        else None,
    }


@router.get("/{backtest_id}/trades")
async def get_backtest_trades(
    backtest_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(BacktestTrade).where(BacktestTrade.backtest_run_id == backtest_id).order_by(BacktestTrade.entry_ts)
        )
    ).all()
    return [
        {
            "id": str(t.id),
            "trading_symbol": t.trading_symbol,
            "quantity": t.quantity,
            "entry_ts": t.entry_ts.isoformat(),
            "exit_ts": t.exit_ts.isoformat(),
            "entry_price": str(t.entry_price),
            "exit_price": str(t.exit_price),
            "gross_pnl_inr": str(t.gross_pnl_inr),
            "charges_inr": str(t.charges_inr),
            "slippage_inr": str(t.slippage_inr),
            "net_pnl_inr": str(t.net_pnl_inr),
            "market_regime": t.market_regime,
            "exit_reason": t.exit_reason,
        }
        for t in rows
    ]


@router.get("/{backtest_id}/metrics")
async def get_backtest_metrics(
    backtest_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    detail = await get_backtest_detail(backtest_id, _user, db)
    return detail["metrics"] or {}
