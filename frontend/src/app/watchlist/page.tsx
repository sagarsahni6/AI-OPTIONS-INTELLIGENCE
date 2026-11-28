import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function WatchlistPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Eligible F&O Watchlist"
        subtitle="Indices and dynamic SmartAPI scrip-master F&O stock instruments"
        phase="Phase 2"
        provenance="DELAYED"
        features={[
          "Dynamic lot sizes, tick sizes & freeze limits",
          "Live LTP, spread %, volume & OI summary",
          "Data freshness timestamps per instrument",
          "One-click jump to Option Chain or AI Scan",
        ]}
      />
    </AppShell>
  );
}
