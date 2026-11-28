import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function MarketPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Live Market & Charts"
        subtitle="NIFTY, BANKNIFTY, FINNIFTY & NSE F&O candlesticks with TradingView Lightweight Charts"
        phase="Phase 2–3"
        provenance="DELAYED"
        features={[
          "1m / 3m / 5m / 15m / 30m / 60m / 1D timeframe aggregation",
          "EMA 9 / 20 / 50 & session-anchored VWAP overlays",
          "RSI, MACD, ATR & Bollinger Band sub-panels",
          "Support/Resistance zones & market regime indicator",
        ]}
      />
    </AppShell>
  );
}
