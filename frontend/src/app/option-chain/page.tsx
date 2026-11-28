import { AppShell } from "@/components/common/AppShell";
import { ModulePlaceholder } from "@/components/common/ModulePlaceholder";

export default function OptionChainPage() {
  return (
    <AppShell>
      <ModulePlaceholder
        title="Options Chain & Greeks"
        subtitle="Strike-wise Calls/Puts, Bid/Ask, OI, ΔOI, IV, BSM Greeks, PCR & Liquidity warnings"
        phase="Phase 3"
        provenance="DELAYED"
        features={[
          "Expiry & strike range selectors with ATM highlighting",
          "Call/Put LTP, Bid-Ask spread, Volume, OI & Change in OI",
          "Implied Volatility, Delta, Gamma, Theta, Vega",
          "Put-Call Ratio & explicit liquidity warnings",
        ]}
      />
    </AppShell>
  );
}
