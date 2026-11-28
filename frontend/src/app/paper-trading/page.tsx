import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function PaperTradingPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Paper Trading Engine"
        subtitle="Isolated ₹50,000 simulated execution engine using real market quotes"
        phase="Phase 8"
        provenance="PAPER"
        features={[
          "Bid/ask spread, slippage & partial-fill simulation",
          "Full Indian statutory brokerage, STT, stamp duty & GST",
          "Automated SL/Target monitoring & EOD square-off",
          "Account reset with full audit logging",
        ]}
      />
    </AppShell>
  );
}
