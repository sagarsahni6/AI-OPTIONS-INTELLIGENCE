import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function AgentsPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="AI Agent Monitor"
        subtitle="Live telemetry for all nine specialized NVIDIA NIM trading agents"
        phase="Phase 4"
        provenance="PAPER"
        features={[
          "Agent status, routed model ID, latency & input timestamps",
          "Concise evidence-based summaries (no raw chain-of-thought)",
          "Independent Validation Agent rejections & missing-data flags",
          "Token consumption & estimated inference cost tracking",
        ]}
      />
    </AppShell>
  );
}
