import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function ApprovalsPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Trade Approvals"
        subtitle="Explicit user confirmation required for every order with proposal hash binding"
        phase="Phase 9"
        provenance="PAPER"
        features={[
          "Full leg breakdown, charges, margin & max loss before approval",
          "AI rationale alongside contradictory evidence",
          "Countdown approval expiry & pre-trade fresh quote re-check",
          "Zero automatic live execution without explicit approval",
        ]}
      />
    </AppShell>
  );
}
