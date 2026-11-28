import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function OrdersPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Order Book"
        subtitle="Order lifecycle tracking, idempotency keys, fills, and broker reconciliation"
        phase="Phase 8–9"
        provenance="PAPER"
        features={[
          "Order status timeline & partial fill tracking",
          "Explicit broker order reconciliation status",
          "Safe order cancellation with confirmation",
          "Audit trail of proposal & approval IDs",
        ]}
      />
    </AppShell>
  );
}
