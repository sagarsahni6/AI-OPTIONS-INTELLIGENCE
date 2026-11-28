# Regulatory Compliance Gate — Indian Securities Market (SEBI / NSE)

> **Critical Rule**: Live order execution (`LIVE_EXECUTION_ENABLED=true`, `TRADING_MODE=LIVE_APPROVAL_REQUIRED`) MUST remain disabled until every compliance check below is verified for the deploying entity/account.

## 1. SEBI & NSE Retail Algorithmic Framework

- **SEBI Circulars on Safer Participation of Retail Investors in Algorithmic Trading** (effective April 1, 2026) and **NSE Inspection Circular `NSE/INSP/77559` (November 20, 2026)** establish strict boundaries between broker-hosted vendor algorithms and self-coded retail algorithms:
  1. **Static IPv4 Whitelisting**: API order placement/modification/cancellation and GTT endpoints on Angel One SmartAPI require requests to originate from a dedicated Static IPv4 registered in your SmartAPI developer app.
  2. **No Misclassification**: Under `NSE/INSP/77559`, Static IP access is strictly restricted to genuine tech-savvy retail investors running their own code. Never misclassify third-party plug-and-play strategies or vendor tools as self-coded retail accounts.
  3. **Manual Approval != Automatic Exemption**: Semi-automated approval workflows generating API order payloads must still satisfy broker API permissions, static IP whitelisting, order tagging, and exchange OPS thresholds.
  4. **Threshold Orders Per Second (TOPS)**: Keep order rate strictly below **10 orders/second** (`AngelOneAdapter` throttles orders at `8/s` safety cap) and register strategy algo IDs with the broker if applicable.
  5. **Service Separation**: Hosted NVIDIA NIM is strictly for AI analytical inference—never treat it as an approved order-routing or exchange execution environment.

## 2. Pre-Live Verification Checklist (`/api/v1/compliance/status`)

| Check Code | Requirement |
| --- | --- |
| `STATIC_IP_WHITELISTED` | Static IPv4 registered with Angel One SmartAPI and configured in `ANGEL_STATIC_IP` |
| `SELF_CODED_RETAIL_ATTESTED` | Account operates self-coded platform only; no vendor misclassification |
| `ORDER_TAGGING_AND_OPS_CAP` | `ANGEL_ORDER_TAG_PREFIX` active and rate limit `< 10 OPS` verified |
| `ANGEL_ONE_API_PERMISSIONS` | SmartAPI live trading permissions + TOTP session flow verified |
| `SAFETY_TESTS_VERIFIED` | All Pytest safety tests (`tests/safety/`) passing |
