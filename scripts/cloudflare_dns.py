from __future__ import annotations

import argparse
import os
import sys

import httpx

CF_API_BASE = "https://api.cloudflare.com/client/v4"


def upsert_dns_record(
    *,
    token: str,
    zone_name: str,
    record_name: str,
    record_type: str,
    content: str,
    proxied: bool,
    ttl: int,
) -> dict[str, object]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    fqdn = record_name if record_name.endswith(f".{zone_name}") or record_name == zone_name else f"{record_name}.{zone_name}"

    with httpx.Client(base_url=CF_API_BASE, headers=headers, timeout=20.0) as client:
        zone_resp = client.get("/zones", params={"name": zone_name})
        zone_resp.raise_for_status()
        zone_data = zone_resp.json()
        if not zone_data.get("success") or not zone_data.get("result"):
            raise RuntimeError(f"Zone '{zone_name}' not found or token lacks Zone:Read permission: {zone_data}")
        zone_id = str(zone_data["result"][0]["id"])

        existing_resp = client.get(
            f"/zones/{zone_id}/dns_records",
            params={"type": record_type, "name": fqdn},
        )
        existing_resp.raise_for_status()
        existing = existing_resp.json().get("result") or []

        payload = {
            "type": record_type,
            "name": fqdn,
            "content": content,
            "ttl": 1 if proxied else ttl,
            "proxied": proxied,
        }

        if existing:
            rec_id = str(existing[0]["id"])
            res = client.put(f"/zones/{zone_id}/dns_records/{rec_id}", json=payload)
            action = "updated"
        else:
            res = client.post(f"/zones/{zone_id}/dns_records", json=payload)
            action = "created"

        res.raise_for_status()
        body = res.json()
        if not body.get("success"):
            raise RuntimeError(f"Cloudflare DNS {action} failed: {body}")
        record = body["result"]
        return {
            "action": action,
            "id": record.get("id"),
            "name": record.get("name"),
            "type": record.get("type"),
            "content": record.get("content"),
            "proxied": record.get("proxied"),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Create or update a Cloudflare DNS record via API v4.")
    parser.add_argument("--zone", required=True, help="Root domain (e.g. calclabz.com)")
    parser.add_argument("--name", required=True, help="Subdomain or FQDN (e.g. trade or trade.calclabz.com)")
    parser.add_argument("--ip", required=True, help="Target IPv4 address")
    parser.add_argument("--type", default="A", help="DNS record type (default: A)")
    parser.add_argument("--proxied", action="store_true", help="Enable Cloudflare orange-cloud proxy (default: DNS-only)")
    parser.add_argument("--ttl", type=int, default=300, help="DNS TTL in seconds when DNS-only (default: 300)")
    parser.add_argument(
        "--token",
        default="",
        help="Cloudflare API token with Zone:DNS:Edit (or set CLOUDFLARE_API_TOKEN env var)",
    )
    args = parser.parse_args()

    token = (args.token or os.getenv("CLOUDFLARE_API_TOKEN", "")).strip()
    if not token:
        print(
            "[ERROR] Missing Cloudflare API token. Set $env:CLOUDFLARE_API_TOKEN or pass --token.",
            file=sys.stderr,
        )
        return 1

    try:
        out = upsert_dns_record(
            token=token,
            zone_name=args.zone.strip().lower(),
            record_name=args.name.strip().lower(),
            record_type=args.type.strip().upper(),
            content=args.ip.strip(),
            proxied=bool(args.proxied),
            ttl=args.ttl,
        )
    except (httpx.HTTPError, RuntimeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print(
        f"[OK] DNS {out['action']}: {out['name']} ({out['type']}) -> {out['content']} (proxied={out['proxied']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
