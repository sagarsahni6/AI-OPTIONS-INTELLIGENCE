"""Chain normalization and defined-risk structure enumeration for the POP generator.

Track A of the Advanced POP Strategy Generator (frozen design contract
2026-12-22). ``build_chain_view`` accepts the three chain shapes the platform
produces — the enriched live chain (``option_chain.analyzer``), a
recorded-payload wrapper around it, and the point-in-time backtest wrapper
(``backtesting.live_stack.build_pit_strikes`` rows, whose IV key is
``implied_volatility``) — and normalizes them into one ``ChainView`` with an
SVI surface fitted from OTM-side IVs exactly like the live analyzer.

Enumeration emits only structurally defined-risk families. Jade-lizard
templates are emitted only when the no-risk-side credit property holds at
executable bid/ask prices. The liquidity filter runs before any POP maths:
templates are built exclusively from ``liquid`` leg keys.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from app.greeks.bsm import time_to_expiry_years
from app.option_chain.analyzer import score_contract_liquidity
from app.volatility.svi import SVIFitResult, fit_svi_surface

if TYPE_CHECKING:
    from app.generator.pop_engine import DensityGrid

FAMILY_ORDER: tuple[str, ...] = (
    "VERTICAL",
    "IRON_CONDOR",
    "IRON_BUTTERFLY",
    "LONG_BUTTERFLY",
    "BWB",
    "RATIO",
    "JADE_LIZARD",
    "REVERSE_JADE_LIZARD",
)


@dataclass(slots=True)
class ChainLeg:
    strike: Decimal
    option_type: str  # CE/PE
    trading_symbol: str
    token: str
    bid: Decimal | None
    ask: Decimal | None
    ltp: Decimal | None
    open_interest: int
    volume: int
    lot_size: int
    iv_pct: Decimal | None
    liquidity_score: Decimal | None
    spread_pct: Decimal | None
    quote_ts_utc: str | None


@dataclass(slots=True)
class ChainView:
    underlying: str
    expiry_date: date
    spot: Decimal
    atm_strike: Decimal
    snapshot_ts_utc: datetime
    provenance: str
    forward: Decimal | None
    atm_iv_pct: Decimal | None
    legs: dict[tuple[Decimal, str], ChainLeg]
    strikes: list[Decimal]
    strike_step: Decimal
    svi: SVIFitResult | None
    surface_iv_by_strike: dict[Decimal, float]  # SVI if fit_ok else market IVs
    density: DensityGrid | None = None  # cached by pop_engine
    # Additive fields sanctioned by the design contract ("view may carry
    # max_pain optional"); density_cache memoizes sensitivity/physical
    # densities so 400 candidate evaluations share one density build.
    max_pain_strike: Decimal | None = None
    density_cache: dict[Any, Any] = field(default_factory=dict)


@dataclass(slots=True)
class StructureTemplate:
    family: str  # VERTICAL/IRON_CONDOR/IRON_BUTTERFLY/LONG_BUTTERFLY/BWB/RATIO/JADE_LIZARD/REVERSE_JADE_LIZARD
    catalog_code: str  # registry code
    direction: str  # BULLISH/BEARISH/NEUTRAL
    legs: list[tuple[Decimal, str, str, int]]  # (strike, CE/PE, BUY/SELL, ratio)
    label: str
    wing_steps: int = 0
    expiry_date: date | None = None

    def signature(self) -> tuple[tuple[Decimal, str, str, int], ...]:
        return tuple(sorted(self.legs))


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def _parse_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _unwrap_chain(chain: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Unwrap recorded-payload / PIT wrappers down to the chain body.

    Returns (body, inferred_provenance). A body is recognized by a ``strikes``
    list; wrappers nest it under ``payload`` (recorded snapshots) or ``chain``.
    """
    body = chain
    inferred: str | None = None
    for _ in range(3):
        if isinstance(body.get("strikes"), list):
            break
        nested = body.get("payload") or body.get("chain") or body.get("option_chain")
        if not isinstance(nested, dict):
            break
        inferred = "RECORDED"
        body = nested
    if isinstance(body.get("micro"), dict) or (
        isinstance(body.get("strikes"), list)
        and body["strikes"]
        and isinstance(body["strikes"][0], dict)
        and isinstance((body["strikes"][0].get("CE") or body["strikes"][0].get("PE") or {}), dict)
        and "implied_volatility" in (body["strikes"][0].get("CE") or body["strikes"][0].get("PE") or {})
        and "iv_status" not in (body["strikes"][0].get("CE") or body["strikes"][0].get("PE") or {})
    ):
        inferred = inferred or "BACKTEST_PIT"
    return body, inferred


def _leg_iv_pct(leg: dict[str, Any]) -> Decimal | None:
    raw = leg.get("iv")
    if raw is None:
        raw = leg.get("implied_volatility")
    iv = _dec(raw)
    if iv is None or iv <= Decimal("0") or iv > Decimal("250"):
        return None
    status = leg.get("iv_status")
    if status is not None and str(status).upper() != "VALID":
        return None
    return iv


def _spread_pct(bid: Decimal | None, ask: Decimal | None, stated: Any) -> Decimal | None:
    stated_dec = _dec(stated)
    if stated_dec is not None:
        return stated_dec
    if bid is not None and ask is not None and bid > Decimal("0") and ask >= bid:
        mid = (bid + ask) / Decimal("2")
        if mid > Decimal("0"):
            return ((ask - bid) / mid * Decimal("100")).quantize(Decimal("0.01"))
    return None


def build_chain_view(chain: dict[str, Any], *, as_of_utc: datetime) -> ChainView:
    """Normalize a live / recorded / PIT chain dict into a ``ChainView``.

    Fits SVI via ``fit_svi_surface`` from OTM-side IVs (puts below the
    forward, calls above — the live analyzer's convention); the surface map
    is the SVI map when the fit is accepted, else the market-IV map. Raises
    ``ValueError`` on an unusable chain (no spot/expiry/strikes, or no
    usable IV anywhere — POP maths without volatility would be fabricated).
    """
    if not isinstance(chain, dict):
        raise ValueError("CHAIN_UNUSABLE: chain payload is not a mapping")
    body, inferred_provenance = _unwrap_chain(chain)

    spot = _dec(body.get("spot_price") if body.get("spot_price") is not None else body.get("spot"))
    expiry = _parse_date(body.get("expiry_date") if body.get("expiry_date") is not None else body.get("expiry"))
    raw_strikes = body.get("strikes")
    if spot is None or spot <= Decimal("0"):
        raise ValueError("CHAIN_UNUSABLE: missing or non-positive spot price")
    if expiry is None:
        raise ValueError("CHAIN_UNUSABLE: missing expiry date")
    if not isinstance(raw_strikes, list) or not raw_strikes:
        raise ValueError("CHAIN_UNUSABLE: no strike rows")

    legs: dict[tuple[Decimal, str], ChainLeg] = {}
    for row in raw_strikes:
        if not isinstance(row, dict):
            continue
        strike = _dec(row.get("strike_price") if row.get("strike_price") is not None else row.get("strike"))
        if strike is None or strike <= Decimal("0"):
            continue
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type)
            if not isinstance(leg, dict):
                continue
            bid = _dec(leg.get("bid_price") if leg.get("bid_price") is not None else leg.get("bid"))
            ask = _dec(leg.get("ask_price") if leg.get("ask_price") is not None else leg.get("ask"))
            ltp = _dec(leg.get("ltp") if leg.get("ltp") is not None else leg.get("close_price"))
            legs[(strike, opt_type)] = ChainLeg(
                strike=strike,
                option_type=opt_type,
                trading_symbol=str(leg.get("trading_symbol") or leg.get("symbol") or ""),
                token=str(leg.get("token") or leg.get("symbol_token") or leg.get("trading_symbol") or ""),
                bid=bid,
                ask=ask,
                ltp=ltp,
                open_interest=_int(leg.get("open_interest")),
                volume=_int(leg.get("volume")),
                lot_size=max(1, _int(leg.get("lot_size"), 1)),
                iv_pct=_leg_iv_pct(leg),
                liquidity_score=_dec(leg.get("liquidity_score")),
                spread_pct=_spread_pct(bid, ask, leg.get("spread_pct")),
                quote_ts_utc=(
                    leg["quote_ts_utc"].isoformat()
                    if hasattr(leg.get("quote_ts_utc"), "isoformat")
                    else (str(leg["quote_ts_utc"]) if leg.get("quote_ts_utc") is not None else None)
                ),
            )
    if not legs:
        raise ValueError("CHAIN_UNUSABLE: no option legs in chain")

    strikes = sorted({k for k, _ in legs})
    diffs = [b - a for a, b in zip(strikes, strikes[1:], strict=False) if b > a]
    strike_step = min(diffs) if diffs else Decimal("50")

    atm_strike = _dec(body.get("atm_strike"))
    if atm_strike is None or atm_strike not in strikes:
        atm_strike = min(strikes, key=lambda k: abs(k - spot))

    forward = _dec(
        body.get("synthetic_forward_price")
        if body.get("synthetic_forward_price") is not None
        else (body.get("forward_price") if body.get("forward_price") is not None else body.get("forward"))
    )
    if forward is not None and forward <= Decimal("0"):
        forward = None

    atm_iv_pct = _dec(body.get("atm_iv") if body.get("atm_iv") is not None else body.get("atm_iv_pct"))
    if atm_iv_pct is None:
        atm_ivs: list[Decimal] = []
        for opt_t in ("CE", "PE"):
            atm_leg = legs.get((atm_strike, opt_t))
            if atm_leg is not None and atm_leg.iv_pct is not None:
                atm_ivs.append(atm_leg.iv_pct)
        if atm_ivs:
            atm_iv_pct = (sum(atm_ivs, Decimal("0")) / Decimal(len(atm_ivs))).quantize(Decimal("0.01"))

    snapshot_ts = (
        _parse_ts(body.get("snapshot_ts_utc"))
        or _parse_ts(chain.get("snapshot_ts_utc"))
        or _parse_ts(body.get("snapshot_ts"))
        or (as_of_utc if as_of_utc.tzinfo is not None else as_of_utc.replace(tzinfo=UTC))
    )
    provenance = str(body.get("provenance") or chain.get("provenance") or inferred_provenance or "LIVE")
    underlying = str(body.get("underlying_name") or body.get("underlying") or chain.get("underlying_name") or "NIFTY")
    max_pain = _dec(
        body.get("max_pain_strike") if body.get("max_pain_strike") is not None else body.get("max_pain")
    )

    # OTM-side IV pairs for the SVI fit (analyzer convention).
    fwd_for_svi = float(forward if forward is not None else spot)
    svi_pairs: list[tuple[Decimal, float]] = []
    market_map: dict[Decimal, float] = {}
    for strike in strikes:
        order = ("PE", "CE") if float(strike) < fwd_for_svi else ("CE", "PE")
        for opt_type in order:
            leg = legs.get((strike, opt_type))
            if leg is not None and leg.iv_pct is not None:
                svi_pairs.append((strike, float(leg.iv_pct)))
                market_map[strike] = float(leg.iv_pct)
                break

    if not svi_pairs and atm_iv_pct is None:
        raise ValueError("CHAIN_UNUSABLE: no usable implied volatility in chain")

    t_years = time_to_expiry_years(expiry, as_of_utc=snapshot_ts)
    svi: SVIFitResult | None = None
    if svi_pairs:
        svi = fit_svi_surface(
            svi_pairs,
            forward_price=fwd_for_svi,
            t_years=t_years,
            expiry_label=expiry.isoformat(),
        )
    surface_map = dict(svi.surface_iv_by_strike) if (svi is not None and svi.fit_ok) else dict(market_map)
    if not surface_map and atm_iv_pct is not None:
        surface_map = {atm_strike: float(atm_iv_pct)}

    return ChainView(
        underlying=underlying.strip().upper(),
        expiry_date=expiry,
        spot=spot,
        atm_strike=atm_strike,
        snapshot_ts_utc=snapshot_ts,
        provenance=provenance,
        forward=forward,
        atm_iv_pct=atm_iv_pct,
        legs=legs,
        strikes=strikes,
        strike_step=strike_step,
        svi=svi,
        surface_iv_by_strike=surface_map,
        max_pain_strike=max_pain,
    )


def liquid_leg_keys(
    view: ChainView,
    *,
    max_spread_pct: Decimal,
    min_open_interest: int,
    min_volume: int,
    min_liquidity_score: Decimal,
) -> set[tuple[Decimal, str]]:
    """Legs passing the pre-POP liquidity filter.

    A genuine two-sided quote (0 < bid <= ask) is required, plus spread,
    open-interest, volume and liquidity-score floors. Legs without a stated
    liquidity score are scored with the live analyzer's documented formula.
    """
    out: set[tuple[Decimal, str]] = set()
    for key, leg in view.legs.items():
        if leg.bid is None or leg.ask is None or leg.bid <= Decimal("0") or leg.ask < leg.bid:
            continue
        spread = leg.spread_pct if leg.spread_pct is not None else _spread_pct(leg.bid, leg.ask, None)
        if spread is None or spread > max_spread_pct:
            continue
        if leg.open_interest < min_open_interest or leg.volume < min_volume:
            continue
        score = leg.liquidity_score
        if score is None:
            score, _ = score_contract_liquidity(
                bid_price=leg.bid, ask_price=leg.ask, volume=leg.volume, open_interest=leg.open_interest
            )
        if score < min_liquidity_score:
            continue
        out.add(key)
    return out


def _expected_move_half_range(view: ChainView) -> float:
    spot_f = float(view.spot)
    atm_iv = view.atm_iv_pct
    if atm_iv is None and view.surface_iv_by_strike:
        nearest = min(view.surface_iv_by_strike, key=lambda k: abs(float(k) - spot_f))
        atm_iv = Decimal(str(view.surface_iv_by_strike[nearest]))
    if atm_iv is not None and atm_iv > Decimal("0"):
        t_years = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
        em = spot_f * (float(atm_iv) / 100.0) * math.sqrt(max(t_years, 1e-8))
        if em > 0:
            return 2.5 * em
    return 0.06 * spot_f


def _fmt_strike(strike: Decimal) -> str:
    return str(int(strike)) if strike == int(strike) else str(strike.normalize())


def _template_wing_steps(tpl: StructureTemplate, idx_of: dict[Decimal, int]) -> int:
    """Maximum adjacent strike-step gap within same-option-type legs of a template."""
    if tpl.wing_steps > 0:
        return tpl.wing_steps
    max_gap = 0
    for opt_type in ("CE", "PE"):
        idxs = sorted({idx_of[s] for s, t, _side, _r in tpl.legs if t == opt_type and s in idx_of})
        for a, b in zip(idxs, idxs[1:], strict=False):
            max_gap = max(max_gap, b - a)
    return max_gap


def enumerate_structures(
    view: ChainView,
    *,
    liquid: set[tuple[Decimal, str]],
    families: set[str] | None = None,
    direction: str | None = None,
    wing_width_min_steps: int | None = None,
    wing_width_max_steps: int | None = None,
    max_templates: int = 400,
) -> list[StructureTemplate]:
    """Enumerate defined-risk templates from liquid legs only.

    Deterministic order (family order, then strike geometry), deduplicated
    by leg signature, capped at ``max_templates`` with round-robin family
    interleaving so the cap never starves a whole family. ``families`` may
    name families (``VERTICAL``...) or catalog codes (``IRON_CONDOR``...).
    Defined-risk is structural here; the solver re-checks with real
    premiums via ``analyze_strategy_payoff``.
    """
    strikes = view.strikes
    idx_of = {k: i for i, k in enumerate(strikes)}
    atm_idx = idx_of.get(view.atm_strike, min(range(len(strikes)), key=lambda i: abs(strikes[i] - view.spot)))
    spot_f = float(view.spot)
    half_range = _expected_move_half_range(view)

    def in_range(idx: int) -> bool:
        return 0 <= idx < len(strikes) and abs(float(strikes[idx]) - spot_f) <= half_range

    def ok(idx: int, opt_type: str) -> bool:
        return 0 <= idx < len(strikes) and (strikes[idx], opt_type) in liquid

    def leg(idx: int, opt_type: str, side: str, ratio: int = 1) -> tuple[Decimal, str, str, int]:
        return (strikes[idx], opt_type, side, ratio)

    per_family: dict[str, list[StructureTemplate]] = {fam: [] for fam in FAMILY_ORDER}

    # --- Verticals (credit + debit, widths 1-4 steps) ---
    put_credit: list[tuple[int, int]] = []  # (short_idx, width)
    call_credit: list[tuple[int, int]] = []
    for s_idx in range(len(strikes)):
        if not in_range(s_idx):
            continue
        for width in (1, 2, 3, 4):
            l_idx = s_idx - width
            if ok(s_idx, "PE") and ok(l_idx, "PE"):
                per_family["VERTICAL"].append(
                    StructureTemplate(
                        family="VERTICAL",
                        catalog_code="BULL_PUT_SPREAD",
                        direction="BULLISH",
                        legs=[leg(s_idx, "PE", "SELL"), leg(l_idx, "PE", "BUY")],
                        label=f"Bull Put Spread {_fmt_strike(strikes[s_idx])}/{_fmt_strike(strikes[l_idx])} PE",
                    )
                )
                if s_idx < atm_idx and width <= 3:
                    put_credit.append((s_idx, width))
            if ok(s_idx, "PE") and ok(l_idx, "PE"):
                per_family["VERTICAL"].append(
                    StructureTemplate(
                        family="VERTICAL",
                        catalog_code="BEAR_PUT_SPREAD",
                        direction="BEARISH",
                        legs=[leg(s_idx, "PE", "BUY"), leg(l_idx, "PE", "SELL")],
                        label=f"Bear Put Spread {_fmt_strike(strikes[s_idx])}/{_fmt_strike(strikes[l_idx])} PE",
                    )
                )
            c_idx = s_idx + width
            if ok(s_idx, "CE") and ok(c_idx, "CE"):
                per_family["VERTICAL"].append(
                    StructureTemplate(
                        family="VERTICAL",
                        catalog_code="BEAR_CALL_SPREAD",
                        direction="BEARISH",
                        legs=[leg(s_idx, "CE", "SELL"), leg(c_idx, "CE", "BUY")],
                        label=f"Bear Call Spread {_fmt_strike(strikes[s_idx])}/{_fmt_strike(strikes[c_idx])} CE",
                    )
                )
                if s_idx > atm_idx and width <= 3:
                    call_credit.append((s_idx, width))
            if ok(s_idx, "CE") and ok(c_idx, "CE"):
                per_family["VERTICAL"].append(
                    StructureTemplate(
                        family="VERTICAL",
                        catalog_code="BULL_CALL_SPREAD",
                        direction="BULLISH",
                        legs=[leg(s_idx, "CE", "BUY"), leg(c_idx, "CE", "SELL")],
                        label=f"Bull Call Spread {_fmt_strike(strikes[s_idx])}/{_fmt_strike(strikes[c_idx])} CE",
                    )
                )

    # --- Iron condor: put-credit x call-credit combos ---
    for p_short, p_w in put_credit:
        for c_short, c_w in call_credit:
            per_family["IRON_CONDOR"].append(
                StructureTemplate(
                    family="IRON_CONDOR",
                    catalog_code="IRON_CONDOR",
                    direction="NEUTRAL",
                    legs=[
                        leg(p_short - p_w, "PE", "BUY"),
                        leg(p_short, "PE", "SELL"),
                        leg(c_short, "CE", "SELL"),
                        leg(c_short + c_w, "CE", "BUY"),
                    ],
                    label=(
                        f"Iron Condor {_fmt_strike(strikes[p_short - p_w])}/{_fmt_strike(strikes[p_short])} PE "
                        f"+ {_fmt_strike(strikes[c_short])}/{_fmt_strike(strikes[c_short + c_w])} CE"
                    ),
                )
            )

    # --- Iron butterfly: short ATM straddle, wings 1-4 steps ---
    if ok(atm_idx, "CE") and ok(atm_idx, "PE"):
        for w_put in (1, 2, 3, 4):
            for w_call in (1, 2, 3, 4):
                if ok(atm_idx - w_put, "PE") and ok(atm_idx + w_call, "CE"):
                    per_family["IRON_BUTTERFLY"].append(
                        StructureTemplate(
                            family="IRON_BUTTERFLY",
                            catalog_code="IRON_BUTTERFLY",
                            direction="NEUTRAL",
                            legs=[
                                leg(atm_idx - w_put, "PE", "BUY"),
                                leg(atm_idx, "PE", "SELL"),
                                leg(atm_idx, "CE", "SELL"),
                                leg(atm_idx + w_call, "CE", "BUY"),
                            ],
                            label=(
                                f"Iron Butterfly {_fmt_strike(strikes[atm_idx])} wings "
                                f"{_fmt_strike(strikes[atm_idx - w_put])}/{_fmt_strike(strikes[atm_idx + w_call])}"
                            ),
                        )
                    )

    # --- Long butterfly: centres ATM±2 (+ max pain), wings 1-3 ---
    centres = [atm_idx + d for d in (-2, -1, 0, 1, 2)]
    if view.max_pain_strike is not None and view.max_pain_strike in idx_of:
        mp_idx = idx_of[view.max_pain_strike]
        if mp_idx not in centres:
            centres.append(mp_idx)
    for c_idx in centres:
        for w in (1, 2, 3):
            if ok(c_idx - w, "CE") and ok(c_idx, "CE") and ok(c_idx + w, "CE"):
                per_family["LONG_BUTTERFLY"].append(
                    StructureTemplate(
                        family="LONG_BUTTERFLY",
                        catalog_code="LONG_BUTTERFLY",
                        direction="NEUTRAL",
                        legs=[leg(c_idx - w, "CE", "BUY"), leg(c_idx, "CE", "SELL", 2), leg(c_idx + w, "CE", "BUY")],
                        label=(
                            f"Long Call Butterfly {_fmt_strike(strikes[c_idx - w])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx + w])} CE"
                        ),
                    )
                )
            if ok(c_idx - w, "PE") and ok(c_idx, "PE") and ok(c_idx + w, "PE"):
                per_family["LONG_BUTTERFLY"].append(
                    StructureTemplate(
                        family="LONG_BUTTERFLY",
                        catalog_code="LONG_BUTTERFLY",
                        direction="NEUTRAL",
                        legs=[leg(c_idx + w, "PE", "BUY"), leg(c_idx, "PE", "SELL", 2), leg(c_idx - w, "PE", "BUY")],
                        label=(
                            f"Long Put Butterfly {_fmt_strike(strikes[c_idx + w])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx - w])} PE"
                        ),
                    )
                )

    # --- Broken-wing butterfly: near wing 1 step, far wing 2-4, both orientations ---
    for c_idx in range(atm_idx - 3, atm_idx + 4):
        for far in (2, 3, 4):
            # Put BWB, far wing below (bullish-leaning)
            if ok(c_idx + 1, "PE") and ok(c_idx, "PE") and ok(c_idx - far, "PE"):
                per_family["BWB"].append(
                    StructureTemplate(
                        family="BWB",
                        catalog_code="BROKEN_WING_BUTTERFLY",
                        direction="BULLISH",
                        legs=[leg(c_idx + 1, "PE", "BUY"), leg(c_idx, "PE", "SELL", 2), leg(c_idx - far, "PE", "BUY")],
                        label=(
                            f"Put Broken-Wing Butterfly {_fmt_strike(strikes[c_idx + 1])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx - far])} PE"
                        ),
                    )
                )
            # Put BWB, far wing above (bearish-leaning)
            if ok(c_idx + far, "PE") and ok(c_idx, "PE") and ok(c_idx - 1, "PE"):
                per_family["BWB"].append(
                    StructureTemplate(
                        family="BWB",
                        catalog_code="BROKEN_WING_BUTTERFLY",
                        direction="BEARISH",
                        legs=[leg(c_idx + far, "PE", "BUY"), leg(c_idx, "PE", "SELL", 2), leg(c_idx - 1, "PE", "BUY")],
                        label=(
                            f"Put Broken-Wing Butterfly {_fmt_strike(strikes[c_idx + far])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx - 1])} PE"
                        ),
                    )
                )
            # Call BWB, far wing above (bearish-leaning)
            if ok(c_idx - 1, "CE") and ok(c_idx, "CE") and ok(c_idx + far, "CE"):
                per_family["BWB"].append(
                    StructureTemplate(
                        family="BWB",
                        catalog_code="BROKEN_WING_BUTTERFLY",
                        direction="BEARISH",
                        legs=[leg(c_idx - 1, "CE", "BUY"), leg(c_idx, "CE", "SELL", 2), leg(c_idx + far, "CE", "BUY")],
                        label=(
                            f"Call Broken-Wing Butterfly {_fmt_strike(strikes[c_idx - 1])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx + far])} CE"
                        ),
                    )
                )
            # Call BWB, far wing below (bullish-leaning)
            if ok(c_idx - far, "CE") and ok(c_idx, "CE") and ok(c_idx + 1, "CE"):
                per_family["BWB"].append(
                    StructureTemplate(
                        family="BWB",
                        catalog_code="BROKEN_WING_BUTTERFLY",
                        direction="BULLISH",
                        legs=[leg(c_idx - far, "CE", "BUY"), leg(c_idx, "CE", "SELL", 2), leg(c_idx + 1, "CE", "BUY")],
                        label=(
                            f"Call Broken-Wing Butterfly {_fmt_strike(strikes[c_idx - far])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx + 1])} CE"
                        ),
                    )
                )

    # --- Defined-risk ratio spread: far wing = 2x near wing (near 1-2 steps) ---
    for c_idx in range(atm_idx - 3, atm_idx + 4):
        for near in (1, 2):
            far = 2 * near
            if ok(c_idx + near, "PE") and ok(c_idx, "PE") and ok(c_idx - far, "PE"):
                per_family["RATIO"].append(
                    StructureTemplate(
                        family="RATIO",
                        catalog_code="RATIO_SPREAD",
                        direction="BULLISH",
                        legs=[
                            leg(c_idx + near, "PE", "BUY"),
                            leg(c_idx, "PE", "SELL", 2),
                            leg(c_idx - far, "PE", "BUY"),
                        ],
                        label=(
                            f"Put Ratio Spread {_fmt_strike(strikes[c_idx + near])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx - far])} PE"
                        ),
                    )
                )
            if ok(c_idx + far, "PE") and ok(c_idx, "PE") and ok(c_idx - near, "PE"):
                per_family["RATIO"].append(
                    StructureTemplate(
                        family="RATIO",
                        catalog_code="RATIO_SPREAD",
                        direction="BEARISH",
                        legs=[
                            leg(c_idx + far, "PE", "BUY"),
                            leg(c_idx, "PE", "SELL", 2),
                            leg(c_idx - near, "PE", "BUY"),
                        ],
                        label=(
                            f"Put Ratio Spread {_fmt_strike(strikes[c_idx + far])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx - near])} PE"
                        ),
                    )
                )
            if ok(c_idx - near, "CE") and ok(c_idx, "CE") and ok(c_idx + far, "CE"):
                per_family["RATIO"].append(
                    StructureTemplate(
                        family="RATIO",
                        catalog_code="RATIO_SPREAD",
                        direction="BEARISH",
                        legs=[
                            leg(c_idx - near, "CE", "BUY"),
                            leg(c_idx, "CE", "SELL", 2),
                            leg(c_idx + far, "CE", "BUY"),
                        ],
                        label=(
                            f"Call Ratio Spread {_fmt_strike(strikes[c_idx - near])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx + far])} CE"
                        ),
                    )
                )
            if ok(c_idx - far, "CE") and ok(c_idx, "CE") and ok(c_idx + near, "CE"):
                per_family["RATIO"].append(
                    StructureTemplate(
                        family="RATIO",
                        catalog_code="RATIO_SPREAD",
                        direction="BULLISH",
                        legs=[
                            leg(c_idx - far, "CE", "BUY"),
                            leg(c_idx, "CE", "SELL", 2),
                            leg(c_idx + near, "CE", "BUY"),
                        ],
                        label=(
                            f"Call Ratio Spread {_fmt_strike(strikes[c_idx - far])}/"
                            f"{_fmt_strike(strikes[c_idx])}/{_fmt_strike(strikes[c_idx + near])} CE"
                        ),
                    )
                )

    # --- Jade lizard / reverse: emitted ONLY when the no-risk-side credit
    # property holds at executable prices (sell at bid, buy at ask), with
    # protective wings on both sides. ---
    def _bid(idx: int, opt_type: str) -> Decimal:
        return view.legs[(strikes[idx], opt_type)].bid or Decimal("0")

    def _ask(idx: int, opt_type: str) -> Decimal:
        return view.legs[(strikes[idx], opt_type)].ask or Decimal("0")

    for p_short in range(atm_idx - 6, atm_idx):
        if not ok(p_short, "PE"):
            continue
        for p_w in (1, 2, 3, 4):
            p_wing = p_short - p_w
            if not ok(p_wing, "PE"):
                continue
            put_width = strikes[p_short] - strikes[p_wing]
            put_spread_credit = _bid(p_short, "PE") - _ask(p_wing, "PE")
            for c_short in range(atm_idx + 1, atm_idx + 7):
                if not ok(c_short, "CE"):
                    continue
                for c_w in (1, 2, 3, 4):
                    c_wing = c_short + c_w
                    if not ok(c_wing, "CE"):
                        continue
                    call_width = strikes[c_wing] - strikes[c_short]
                    net_credit = put_spread_credit + (_bid(c_short, "CE") - _ask(c_wing, "CE"))
                    legs4 = [
                        leg(p_wing, "PE", "BUY"),
                        leg(p_short, "PE", "SELL"),
                        leg(c_short, "CE", "SELL"),
                        leg(c_wing, "CE", "BUY"),
                    ]
                    label4 = (
                        f"{_fmt_strike(strikes[p_wing])}/{_fmt_strike(strikes[p_short])} PE "
                        f"+ {_fmt_strike(strikes[c_short])}/{_fmt_strike(strikes[c_wing])} CE"
                    )
                    if net_credit >= call_width:
                        per_family["JADE_LIZARD"].append(
                            StructureTemplate(
                                family="JADE_LIZARD",
                                catalog_code="JADE_LIZARD",
                                direction="BULLISH",
                                legs=list(legs4),
                                label=f"Jade Lizard {label4}",
                            )
                        )
                    if net_credit >= put_width:
                        per_family["REVERSE_JADE_LIZARD"].append(
                            StructureTemplate(
                                family="REVERSE_JADE_LIZARD",
                                catalog_code="REVERSE_JADE_LIZARD",
                                direction="BEARISH",
                                legs=list(legs4),
                                label=f"Reverse Jade Lizard {label4}",
                            )
                        )

    # Dedupe by leg signature (first family in FAMILY_ORDER wins), apply the
    # family/catalog, direction, and wing-width filters, then round-robin merge.
    dir_filter = direction.strip().upper() if direction and direction.strip().upper() != "ALL" else None
    seen: set[tuple[tuple[Decimal, str, str, int], ...]] = set()
    filtered: dict[str, list[StructureTemplate]] = {}
    for fam in FAMILY_ORDER:
        kept: list[StructureTemplate] = []
        for tpl in per_family[fam]:
            sig = tpl.signature()
            if sig in seen:
                continue
            seen.add(sig)
            if families is not None and fam not in families and tpl.catalog_code not in families:
                continue
            if dir_filter is not None and tpl.direction.upper() != dir_filter:
                continue
            w_steps = _template_wing_steps(tpl, idx_of)
            tpl.wing_steps = w_steps
            tpl.expiry_date = view.expiry_date
            if wing_width_min_steps is not None and w_steps < wing_width_min_steps:
                continue
            if wing_width_max_steps is not None and w_steps > wing_width_max_steps:
                continue
            kept.append(tpl)
        filtered[fam] = kept

    out: list[StructureTemplate] = []
    positions = {fam: 0 for fam in FAMILY_ORDER}
    while len(out) < max_templates:
        progressed = False
        for fam in FAMILY_ORDER:
            if len(out) >= max_templates:
                break
            pos = positions[fam]
            if pos < len(filtered[fam]):
                out.append(filtered[fam][pos])
                positions[fam] = pos + 1
                progressed = True
        if not progressed:
            break
    return out
