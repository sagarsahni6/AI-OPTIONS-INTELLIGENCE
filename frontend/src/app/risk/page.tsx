import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function RiskPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Risk Center & Kill Switch"
        subtitle="Deterministic capital limits, exposure guardrails, and emergency controls"
        phase="Phase 6"
        provenance="PAPER"
        features={[
          "Global Kill Switch with verified order cancellation",
          "0.5% default / 1.0% max risk per trade & FLOOR sizing",
          "2% daily / 4% weekly loss lockouts & 2-loss pause",
          "15-point pre-trade check log & audit-logged edits",
        ]}
      />
    </AppShell>
  );
}
