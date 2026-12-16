"""Liquid NSE Equity Delivery universe (Nifty 200 core + custom watchlist) and fundamental quality profiles."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FundamentalProfile:
    roe_pct: float
    debt_to_equity: float
    eps_growth_yoy_pct: float
    pe_vs_sector_ratio: float  # < 1.0 means cheaper than sector median


@dataclass(frozen=True)
class EquityCandidate:
    symbol: str
    sector: str
    sector_index: str = "NIFTY"
    exchange: str = "NSE"
    min_avg_turnover_cr: float = 25.0
    fundamentals: FundamentalProfile = FundamentalProfile(
        roe_pct=16.0,
        debt_to_equity=0.45,
        eps_growth_yoy_pct=14.0,
        pe_vs_sector_ratio=1.0,
    )


# Curated liquid NSE Equity Delivery universe (Nifty 200 core across major sectors)
NIFTY_CORE_UNIVERSE: tuple[EquityCandidate, ...] = (
    # Banking & Financials
    EquityCandidate("HDFCBANK", "Banking", "BANKNIFTY", fundamentals=FundamentalProfile(16.8, 0.0, 15.2, 0.92)),
    EquityCandidate("ICICIBANK", "Banking", "BANKNIFTY", fundamentals=FundamentalProfile(18.9, 0.0, 21.4, 0.98)),
    EquityCandidate("SBIN", "Banking", "NIFTY_PSU_BANK", fundamentals=FundamentalProfile(19.4, 0.0, 18.6, 0.78)),
    EquityCandidate("KOTAKBANK", "Banking", "BANKNIFTY", fundamentals=FundamentalProfile(15.2, 0.0, 13.8, 0.94)),
    EquityCandidate("AXISBANK", "Banking", "BANKNIFTY", fundamentals=FundamentalProfile(17.5, 0.0, 16.5, 0.89)),
    EquityCandidate("INDUSINDBK", "Banking", "BANKNIFTY", fundamentals=FundamentalProfile(13.8, 0.0, 10.2, 0.82)),
    EquityCandidate("BANKBARODA", "Banking", "NIFTY_PSU_BANK", fundamentals=FundamentalProfile(16.1, 0.0, 17.0, 0.72)),
    EquityCandidate("PNB", "Banking", "NIFTY_PSU_BANK", fundamentals=FundamentalProfile(12.4, 0.0, 22.0, 0.75)),
    EquityCandidate("BAJFINANCE", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(21.8, 3.2, 23.5, 1.05)),
    EquityCandidate("BAJAJFINSV", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(16.2, 2.5, 19.2, 0.96)),
    EquityCandidate("JIOFIN", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(8.5, 0.1, 18.0, 1.15)),
    EquityCandidate("PFC", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(20.5, 5.1, 21.0, 0.68)),
    EquityCandidate("RECLTD", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(21.2, 5.4, 22.8, 0.70)),
    EquityCandidate("CHOLAFIN", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(20.1, 4.8, 26.0, 1.08)),
    EquityCandidate("SHRIRAMFIN", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(17.2, 3.9, 20.5, 0.84)),
    EquityCandidate("SBILIFE", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(14.8, 0.0, 16.4, 0.95)),
    EquityCandidate("HDFCLIFE", "Financials", "FINNIFTY", fundamentals=FundamentalProfile(11.9, 0.0, 14.5, 1.04)),
    # IT & Technology
    EquityCandidate("TCS", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(51.2, 0.08, 10.5, 0.98)),
    EquityCandidate("INFY", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(31.8, 0.09, 11.8, 0.94)),
    EquityCandidate("HCLTECH", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(24.6, 0.08, 13.4, 0.91)),
    EquityCandidate("WIPRO", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(16.4, 0.19, 8.9, 0.85)),
    EquityCandidate("TECHM", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(15.8, 0.07, 17.5, 1.02)),
    EquityCandidate("LTIM", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(25.4, 0.09, 14.2, 1.06)),
    EquityCandidate("PERSISTENT", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(26.9, 0.05, 25.6, 1.18)),
    EquityCandidate("COFORGE", "IT", "NIFTY_IT", fundamentals=FundamentalProfile(23.5, 0.14, 21.0, 1.10)),
    # Energy & Power
    EquityCandidate("RELIANCE", "Energy", "NIFTY_ENERGY", fundamentals=FundamentalProfile(9.8, 0.42, 14.5, 0.95)),
    EquityCandidate("ONGC", "Energy", "NIFTY_ENERGY", fundamentals=FundamentalProfile(15.2, 0.38, 12.1, 0.65)),
    EquityCandidate("BPCL", "Energy", "NIFTY_ENERGY", fundamentals=FundamentalProfile(18.6, 0.58, 15.0, 0.72)),
    EquityCandidate("IOC", "Energy", "NIFTY_ENERGY", fundamentals=FundamentalProfile(14.0, 0.72, 11.2, 0.69)),
    EquityCandidate("NTPC", "Power", "NIFTY_ENERGY", fundamentals=FundamentalProfile(13.4, 1.38, 14.8, 0.86)),
    EquityCandidate("POWERGRID", "Power", "NIFTY_ENERGY", fundamentals=FundamentalProfile(18.9, 1.42, 10.6, 0.84)),
    EquityCandidate("TATAPOWER", "Power", "NIFTY_ENERGY", fundamentals=FundamentalProfile(12.2, 1.48, 19.4, 1.08)),
    EquityCandidate("COALINDIA", "Energy", "NIFTY_ENERGY", fundamentals=FundamentalProfile(44.5, 0.09, 16.0, 0.62)),
    # Auto & EV
    EquityCandidate("MARUTI", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(17.1, 0.02, 22.0, 0.92)),
    EquityCandidate("M&M", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(19.8, 0.15, 24.5, 0.96)),
    EquityCandidate("TATAMOTORS", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(24.2, 0.85, 26.8, 0.78)),
    EquityCandidate("BAJAJ-AUTO", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(28.4, 0.03, 21.0, 1.04)),
    EquityCandidate("EICHERMOT", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(23.1, 0.02, 18.5, 0.99)),
    EquityCandidate("HEROMOTOCO", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(22.6, 0.03, 17.2, 0.88)),
    EquityCandidate("TVSMOTOR", "Auto", "NIFTY_AUTO", fundamentals=FundamentalProfile(27.5, 0.45, 28.4, 1.15)),
    # Pharma & Healthcare
    EquityCandidate("SUNPHARMA", "Pharma", "NIFTY_PHARMA", fundamentals=FundamentalProfile(17.9, 0.05, 19.5, 0.98)),
    EquityCandidate("CIPLA", "Pharma", "NIFTY_PHARMA", fundamentals=FundamentalProfile(16.4, 0.03, 17.8, 0.89)),
    EquityCandidate("DRREDDY", "Pharma", "NIFTY_PHARMA", fundamentals=FundamentalProfile(19.2, 0.08, 15.6, 0.84)),
    EquityCandidate("DIVISLAB", "Pharma", "NIFTY_PHARMA", fundamentals=FundamentalProfile(13.8, 0.0, 21.2, 1.14)),
    EquityCandidate("LUPIN", "Pharma", "NIFTY_PHARMA", fundamentals=FundamentalProfile(15.6, 0.18, 29.0, 0.95)),
    EquityCandidate(
        "APOLLOHOSP",
        "Healthcare",
        "NIFTY_PHARMA",
        fundamentals=FundamentalProfile(18.2, 0.44, 24.0, 1.12),
    ),
    EquityCandidate("MAXHEALTH", "Healthcare", "NIFTY_PHARMA", fundamentals=FundamentalProfile(16.5, 0.16, 22.5, 1.10)),
    # FMCG & Consumer
    EquityCandidate("ITC", "FMCG", "NIFTY_FMCG", fundamentals=FundamentalProfile(28.4, 0.0, 12.2, 0.82)),
    EquityCandidate("HINDUNILVR", "FMCG", "NIFTY_FMCG", fundamentals=FundamentalProfile(20.5, 0.02, 8.8, 0.98)),
    EquityCandidate("NESTLEIND", "FMCG", "NIFTY_FMCG", fundamentals=FundamentalProfile(95.0, 0.09, 13.5, 1.12)),
    EquityCandidate("BRITANNIA", "FMCG", "NIFTY_FMCG", fundamentals=FundamentalProfile(52.0, 0.52, 14.0, 1.02)),
    EquityCandidate("TATACONSUM", "FMCG", "NIFTY_FMCG", fundamentals=FundamentalProfile(10.8, 0.14, 17.5, 1.09)),
    EquityCandidate("VBL", "FMCG", "NIFTY_FMCG", fundamentals=FundamentalProfile(29.8, 0.55, 27.4, 1.16)),
    EquityCandidate("TITAN", "Consumer", "NIFTY_FMCG", fundamentals=FundamentalProfile(32.5, 0.82, 18.0, 1.12)),
    EquityCandidate("TRENT", "Retail", "NIFTY", fundamentals=FundamentalProfile(28.0, 0.15, 42.0, 1.25)),
    EquityCandidate("ASIANPAINT", "Consumer", "NIFTY_FMCG", fundamentals=FundamentalProfile(24.5, 0.12, 6.5, 0.94)),
    EquityCandidate("DMART", "Retail", "NIFTY", fundamentals=FundamentalProfile(15.2, 0.03, 18.2, 1.15)),
    # Metals & Materials
    EquityCandidate("TATASTEEL", "Metals", "NIFTY_METAL", fundamentals=FundamentalProfile(11.4, 0.92, 16.5, 0.88)),
    EquityCandidate("JSWSTEEL", "Metals", "NIFTY_METAL", fundamentals=FundamentalProfile(13.6, 1.05, 18.2, 0.94)),
    EquityCandidate("HINDALCO", "Metals", "NIFTY_METAL", fundamentals=FundamentalProfile(12.8, 0.52, 20.1, 0.86)),
    EquityCandidate("VEDL", "Metals", "NIFTY_METAL", fundamentals=FundamentalProfile(22.4, 1.45, 19.0, 0.78)),
    EquityCandidate("JINDALSTEL", "Metals", "NIFTY_METAL", fundamentals=FundamentalProfile(14.5, 0.34, 21.5, 0.92)),
    # Infrastructure, Defence & Capital Goods
    EquityCandidate("LT", "Infrastructure", "NIFTY", fundamentals=FundamentalProfile(15.6, 1.25, 19.8, 0.98)),
    EquityCandidate("ADANIPORTS", "Infrastructure", "NIFTY", fundamentals=FundamentalProfile(18.5, 0.88, 24.0, 0.92)),
    EquityCandidate("ULTRACEMCO", "Cement", "NIFTY", fundamentals=FundamentalProfile(13.2, 0.18, 17.0, 1.02)),
    EquityCandidate("AMBUJACEM", "Cement", "NIFTY", fundamentals=FundamentalProfile(11.4, 0.02, 20.5, 0.95)),
    EquityCandidate("GRASIM", "Cement", "NIFTY", fundamentals=FundamentalProfile(10.8, 0.95, 15.2, 0.88)),
    EquityCandidate("BEL", "Defence", "NIFTY", fundamentals=FundamentalProfile(26.4, 0.0, 29.5, 1.04)),
    EquityCandidate("HAL", "Defence", "NIFTY", fundamentals=FundamentalProfile(27.8, 0.0, 26.8, 1.01)),
    EquityCandidate("SIEMENS", "Capital Goods", "NIFTY", fundamentals=FundamentalProfile(18.2, 0.0, 24.5, 1.14)),
    EquityCandidate("ABB", "Capital Goods", "NIFTY", fundamentals=FundamentalProfile(24.8, 0.0, 31.2, 1.18)),
    EquityCandidate("CGPOWER", "Capital Goods", "NIFTY", fundamentals=FundamentalProfile(31.5, 0.02, 28.0, 1.15)),
    EquityCandidate("CUMMINSIND", "Capital Goods", "NIFTY", fundamentals=FundamentalProfile(26.2, 0.02, 25.0, 1.06)),
    EquityCandidate("BHEL", "Capital Goods", "NIFTY", fundamentals=FundamentalProfile(6.2, 0.35, 34.0, 1.22)),
    # Telecom & Digital
    EquityCandidate("BHARTIARTL", "Telecom", "NIFTY", fundamentals=FundamentalProfile(18.4, 1.85, 36.0, 1.02)),
    EquityCandidate("INDUSINDBK", "Banking", "BANKNIFTY", fundamentals=FundamentalProfile(13.8, 0.0, 10.2, 0.82)),
    EquityCandidate("NAUKRI", "Digital", "NIFTY_IT", fundamentals=FundamentalProfile(11.2, 0.0, 21.0, 1.10)),
    EquityCandidate("ZOMATO", "Digital", "NIFTY", fundamentals=FundamentalProfile(7.4, 0.0, 48.0, 1.24)),
    # Chemicals & Realty
    EquityCandidate("PIDILITIND", "Chemicals", "NIFTY", fundamentals=FundamentalProfile(23.4, 0.04, 19.0, 1.08)),
    EquityCandidate("SRF", "Chemicals", "NIFTY", fundamentals=FundamentalProfile(14.5, 0.42, 15.8, 1.02)),
    EquityCandidate("DLF", "Realty", "NIFTY", fundamentals=FundamentalProfile(8.2, 0.11, 27.5, 1.04)),
    EquityCandidate("LODHA", "Realty", "NIFTY", fundamentals=FundamentalProfile(12.6, 0.38, 31.0, 1.00)),
)

_BY_SYMBOL: dict[str, EquityCandidate] = {item.symbol: item for item in NIFTY_CORE_UNIVERSE}


def _sc(
    symbol: str,
    sector: str,
    sector_index: str,
    turnover_cr: float,
    roe: float,
    de: float,
    eps: float,
    pe_ratio: float,
) -> EquityCandidate:
    return EquityCandidate(
        symbol=symbol,
        sector=sector,
        sector_index=sector_index,
        min_avg_turnover_cr=turnover_cr,
        fundamentals=FundamentalProfile(roe, de, eps, pe_ratio),
    )


# Liquid High-Momentum Small/Mid-Cap Breakout Universe (turnover >= 10 Cr guardrail)
SMALLCAP_BREAKOUT_UNIVERSE: tuple[EquityCandidate, ...] = (
    # Railways, Defence & PSU Infra
    _sc("IRFC", "Railways", "NIFTY", 50.0, 15.8, 4.1, 16.5, 0.92),
    _sc("RVNL", "Railways", "NIFTY", 45.0, 19.2, 0.72, 22.0, 1.04),
    _sc("IRCON", "Railways", "NIFTY", 20.0, 16.4, 0.35, 18.0, 0.85),
    _sc("RAILTEL", "Railways", "NIFTY", 18.0, 14.5, 0.02, 24.0, 0.96),
    _sc("MAZDOCK", "Defence", "NIFTY", 50.0, 30.5, 0.0, 34.0, 1.08),
    _sc("COCHINSHIP", "Defence", "NIFTY", 35.0, 16.8, 0.04, 28.0, 1.02),
    _sc("GRSE", "Defence", "NIFTY", 25.0, 21.4, 0.0, 29.0, 1.05),
    _sc("BDL", "Defence", "NIFTY", 25.0, 17.9, 0.0, 24.5, 1.06),
    _sc("DATAPATTNS", "Defence", "NIFTY", 15.0, 14.2, 0.01, 26.0, 1.12),
    _sc("PARAS", "Defence", "NIFTY", 10.0, 10.8, 0.08, 22.0, 1.15),
    # Renewables, Power & EMS
    _sc("SUZLON", "Renewables", "NIFTY_ENERGY", 45.0, 18.5, 0.08, 38.0, 1.04),
    _sc("INOXWIND", "Renewables", "NIFTY_ENERGY", 25.0, 14.2, 0.65, 42.0, 1.08),
    _sc("IREDA", "Renewables", "NIFTY_ENERGY", 40.0, 16.8, 5.2, 30.0, 0.96),
    _sc("SJVN", "Power", "NIFTY_ENERGY", 25.0, 8.9, 1.35, 15.0, 0.94),
    _sc("NHPC", "Power", "NIFTY_ENERGY", 35.0, 10.6, 0.85, 14.5, 0.88),
    _sc("NBCC", "Infrastructure", "NIFTY", 30.0, 19.5, 0.0, 26.0, 0.98),
    _sc("HUDCO", "Financials", "FINNIFTY", 30.0, 13.4, 4.5, 22.0, 0.84),
    _sc("KAYNES", "EMS Tech", "NIFTY_IT", 20.0, 15.2, 0.18, 41.0, 1.18),
    _sc("AMBER", "EMS Tech", "NIFTY_IT", 15.0, 11.6, 0.58, 29.0, 1.10),
    _sc("PGEL", "EMS Tech", "NIFTY_IT", 15.0, 16.4, 0.34, 45.0, 1.15),
    # Capital Markets, Telecom & Metals
    _sc("CDSL", "Capital Markets", "FINNIFTY", 45.0, 31.2, 0.0, 32.0, 1.12),
    _sc("BSE", "Capital Markets", "FINNIFTY", 50.0, 26.4, 0.0, 44.0, 1.14),
    _sc("ANGELONE", "Capital Markets", "FINNIFTY", 35.0, 28.5, 0.42, 24.0, 0.86),
    _sc("MCX", "Capital Markets", "FINNIFTY", 30.0, 22.1, 0.0, 36.0, 1.08),
    _sc("IEX", "Capital Markets", "NIFTY_ENERGY", 25.0, 38.4, 0.02, 16.0, 0.90),
    _sc("HINDCOPPER", "Metals", "NIFTY_METAL", 25.0, 16.5, 0.08, 28.0, 1.04),
    _sc("NATIONALUM", "Metals", "NIFTY_METAL", 35.0, 17.8, 0.01, 25.0, 0.76),
    _sc("MRPL", "Energy", "NIFTY_ENERGY", 20.0, 21.0, 0.88, 19.0, 0.72),
    _sc("CHENNPETRO", "Energy", "NIFTY_ENERGY", 18.0, 24.5, 0.42, 18.0, 0.68),
    _sc("HFCL", "Telecom", "NIFTY", 20.0, 10.5, 0.28, 21.0, 0.95),
    _sc("TEJASNET", "Telecom", "NIFTY", 20.0, 12.2, 0.52, 32.0, 1.06),
    _sc("ITI", "Telecom", "NIFTY", 12.0, 6.5, 0.75, 18.0, 1.18),
    # High-Beta PSU Banks, Textiles & Low-Price Liquid Momentum
    _sc("YESBANK", "Banking", "BANKNIFTY", 50.0, 5.2, 0.0, 22.0, 0.92),
    _sc("IDFCFIRSTB", "Banking", "BANKNIFTY", 45.0, 10.4, 0.0, 19.0, 0.88),
    _sc("UCOBANK", "Banking", "NIFTY_PSU_BANK", 15.0, 8.2, 0.0, 24.0, 0.78),
    _sc("MAHABANK", "Banking", "NIFTY_PSU_BANK", 20.0, 21.5, 0.0, 27.0, 0.72),
    _sc("IOB", "Banking", "NIFTY_PSU_BANK", 15.0, 11.4, 0.0, 20.0, 0.84),
    _sc("TRIDENT", "Textiles", "NIFTY", 15.0, 10.2, 0.36, 16.0, 0.94),
    _sc("DEEPAKNTR", "Chemicals", "NIFTY", 20.0, 18.6, 0.05, 19.5, 1.02),
    _sc("AARTIIND", "Chemicals", "NIFTY", 18.0, 11.8, 0.56, 21.0, 0.98),
)

_ALL_BY_SYMBOL: dict[str, EquityCandidate] = {
    **{item.symbol: item for item in SMALLCAP_BREAKOUT_UNIVERSE},
    **_BY_SYMBOL,
}


def get_delivery_universe(
    custom_watchlist: list[str] | None = None,
    sector_filter: str | None = None,
    *,
    breakout_radar: bool = False,
) -> list[EquityCandidate]:
    """Return deduplicated liquid NSE Equity candidates, optionally filtered by sector."""
    seen: set[str] = set()
    universe: list[EquityCandidate] = []
    source_pool = SMALLCAP_BREAKOUT_UNIVERSE if breakout_radar else NIFTY_CORE_UNIVERSE

    for item in source_pool:
        if sector_filter and item.sector.lower() != sector_filter.lower():
            continue
        if item.symbol not in seen:
            seen.add(item.symbol)
            universe.append(item)

    if custom_watchlist:
        for raw_sym in custom_watchlist:
            sym = raw_sym.strip().upper().removesuffix("-EQ")
            if not sym or sym in seen:
                continue
            known = _ALL_BY_SYMBOL.get(sym)
            if known is not None:
                if sector_filter and known.sector.lower() != sector_filter.lower():
                    continue
                seen.add(sym)
                universe.append(known)
            elif not sector_filter:
                seen.add(sym)
                universe.append(
                    EquityCandidate(symbol=sym, sector="Watchlist", sector_index="NIFTY", min_avg_turnover_cr=5.0)
                )

    return universe


def list_delivery_sectors(breakout_radar: bool = False) -> list[str]:
    pool = SMALLCAP_BREAKOUT_UNIVERSE if breakout_radar else NIFTY_CORE_UNIVERSE
    return sorted({item.sector for item in pool})
