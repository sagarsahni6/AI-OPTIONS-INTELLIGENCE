from __future__ import annotations

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerAdapter
from app.core.config import Settings, TradingMode, get_settings
from app.core.exceptions import BrokerError

_adapter_instance: BrokerAdapter | None = None


def get_broker_adapter(settings: Settings | None = None) -> BrokerAdapter:
    """Return configured broker adapter. Never silently falls back from LIVE to mock."""
    global _adapter_instance
    if _adapter_instance is not None:
        return _adapter_instance

    cfg = settings or get_settings()
    if cfg.broker_adapter == "angel_one":
        if not (cfg.angel_api_key and cfg.angel_client_id):
            if cfg.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
                raise BrokerError(
                    "Live mode requires Angel One credentials; silent fallback to mock is forbidden",
                    code="LIVE_BROKER_MISSING",
                )
        _adapter_instance = AngelOneAdapter(cfg)
        return _adapter_instance

    if cfg.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
        raise BrokerError(
            "LIVE_APPROVAL_REQUIRED mode cannot run on MockBrokerAdapter",
            code="MOCK_FORBIDDEN_IN_LIVE",
        )

    _adapter_instance = MockBrokerAdapter(initial_cash_inr=cfg.initial_capital_inr)
    return _adapter_instance


def reset_broker_adapter() -> None:
    global _adapter_instance
    _adapter_instance = None
