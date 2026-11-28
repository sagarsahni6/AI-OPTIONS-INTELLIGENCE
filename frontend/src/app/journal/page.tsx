import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function JournalPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Trade Journal"
        subtitle="Complete decision log: executed trades, rejections, missed expiries & performance metrics"
        phase="Phase 8"
        provenance="PAPER"
        features={[
          "Filter by strategy, market regime, outcome & mode",
          "Replay captured AI analysis & risk check snapshot",
          "Expected vs realized slippage & charge diagnostics",
          "Performance Agent insights & review notes",
        ]}
      />
    </AppShell>
  );
}
