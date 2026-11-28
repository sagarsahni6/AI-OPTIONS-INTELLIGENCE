import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function StrategyLabPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Strategy Lab"
        subtitle="Versioned buying, defined-risk selling, and scalping templates"
        phase="Phase 5"
        provenance="PAPER"
        features={[
          "Long Call/Put, Bull Call/Bear Put Debit Spreads",
          "Bull Put/Bear Call Credit Spreads, Iron Condor & Iron Butterfly",
          "Transparent documented scoring breakdown",
          "Naked short strategies strictly disabled by default",
        ]}
      />
    </AppShell>
  );
}
