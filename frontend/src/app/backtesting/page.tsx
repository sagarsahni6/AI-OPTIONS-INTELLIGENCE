import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function BacktestingPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Backtesting & Walk-Forward Lab"
        subtitle="Point-in-time historical option simulation with zero look-ahead bias"
        phase="Phase 7"
        provenance="BACKTEST"
        features={[
          "In-sample / Out-of-sample & Walk-forward validation",
          "Parameter sensitivity & Monte Carlo resampling",
          "Regime-segmented Sharpe, Sortino, Expectancy & Drawdown",
          "NSE Bhavcopy / CSV-Parquet dataset versioning",
        ]}
      />
    </AppShell>
  );
}
