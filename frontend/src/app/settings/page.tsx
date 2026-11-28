import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function SettingsPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Model, Broker & Compliance Settings"
        subtitle="NVIDIA NIM model profiles, encrypted SmartAPI credentials, MFA & SEBI/NSE gate"
        phase="Phase 4 & 9"
        provenance="PAPER"
        features={[
          "NVIDIA NIM live model catalog discovery & profile routing",
          "Encrypted Angel One SmartAPI credential storage (server-side only)",
          "TOTP MFA enrollment & session management",
          "SEBI / NSE NSE-INSP-77559 Static IP & OPS compliance checklist",
        ]}
      />
    </AppShell>
  );
}
