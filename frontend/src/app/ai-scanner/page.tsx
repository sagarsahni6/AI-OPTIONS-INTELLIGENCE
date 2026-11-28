import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function AIScannerPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="AI Market Scanner"
        subtitle="Opportunities sorted by validated strategy quality — never raw AI confidence"
        phase="Phase 4–5"
        provenance="PAPER"
        features={[
          "Deterministic trigger-gated NVIDIA NIM scan runs",
          "Entry range, stop-loss, target & max loss in INR",
          "Agent validation & deterministic risk status badges",
          "Explicit proposal expiry & data freshness timestamps",
        ]}
      />
    </AppShell>
  );
}
