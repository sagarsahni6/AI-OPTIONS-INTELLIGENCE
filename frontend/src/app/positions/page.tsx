import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function PositionsPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Open Positions"
        subtitle="Real-time MTM, stop-loss / target levels, and emergency exit controls"
        phase="Phase 8–9"
        provenance="PAPER"
        features={[
          "Strict separation between Paper and Live broker positions",
          "Live unrealized & realized P&L tracking",
          "One-click position exit confirmation",
          "Position event history & Greeks exposure",
        ]}
      />
    </AppShell>
  );
}
