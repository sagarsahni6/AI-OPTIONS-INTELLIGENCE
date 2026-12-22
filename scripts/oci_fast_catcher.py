from __future__ import annotations

import argparse
import os
import random
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import oci

INSTANCE_NAME = "ai-options-prod"
VCN_NAME = "ai-options-vcn"
RESERVED_IP_NAME = "ai-options-static-ip"
SHAPE = "VM.Standard.A1.Flex"
ACTIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING"}


def _mask_ci(value: str) -> None:
    if os.getenv("GITHUB_ACTIONS") == "true" and value:
        print(f"::add-mask::{value}", flush=True)


def _find_active_instance(compute: oci.core.ComputeClient, tenancy_id: str) -> oci.core.models.Instance | None:
    instances = compute.list_instances(compartment_id=tenancy_id).data
    for inst in instances:
        if inst.display_name == INSTANCE_NAME and inst.lifecycle_state in ACTIVE_STATES:
            return inst
    return None


def _ensure_subnet_and_metadata(
    identity: oci.identity.IdentityClient,
    network: oci.core.VirtualNetworkClient,
    compute: oci.core.ComputeClient,
    tenancy_id: str,
) -> tuple[str, list[str | None], str, str]:
    ads = identity.list_availability_domains(compartment_id=tenancy_id).data
    ad_name = str(ads[0].name)

    fds_raw = identity.list_fault_domains(compartment_id=tenancy_id, availability_domain=ad_name).data
    fault_domains: list[str | None] = [str(fd.name) for fd in fds_raw]
    random.shuffle(fault_domains)
    fault_domains.append(None)  # Also probe OCI auto-placement

    vcns = network.list_vcns(compartment_id=tenancy_id).data
    vcn = next((v for v in vcns if v.display_name == VCN_NAME and v.lifecycle_state == "AVAILABLE"), None)
    if vcn is None:
        raise RuntimeError(f"VCN '{VCN_NAME}' not found. Run scripts/oci_deploy.py once to bootstrap networking.")

    subnets = network.list_subnets(compartment_id=tenancy_id, vcn_id=vcn.id).data
    subnet = next((s for s in subnets if s.lifecycle_state == "AVAILABLE"), None)
    if subnet is None:
        raise RuntimeError(f"No AVAILABLE subnet found inside VCN '{VCN_NAME}'.")

    images = compute.list_images(
        compartment_id=tenancy_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
        limit=10,
    ).data
    standard = [img for img in images if "Minimal" not in (img.display_name or "")]
    chosen = (standard or images)[0] if (standard or images) else None
    if chosen is None:
        raise RuntimeError(f"No Canonical Ubuntu 24.04 image found for {SHAPE}.")

    return ad_name, fault_domains, str(subnet.id), str(chosen.id)


def _attach_or_get_static_ip(
    compute: oci.core.ComputeClient,
    network: oci.core.VirtualNetworkClient,
    tenancy_id: str,
    instance: oci.core.models.Instance,
) -> str:
    _mask_ci(str(instance.id))
    if instance.lifecycle_state != "RUNNING":
        print("[OCI] Waiting for instance to reach RUNNING...", flush=True)
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            instance = compute.get_instance(instance.id).data
            if instance.lifecycle_state == "RUNNING":
                break
            time.sleep(5)

    vnics = compute.list_vnic_attachments(compartment_id=tenancy_id, instance_id=instance.id).data
    if not vnics:
        raise RuntimeError("No VNIC attachment found for allocated instance.")
    vnic_id = str(vnics[0].vnic_id)
    vnic = network.get_vnic(vnic_id=vnic_id).data
    if vnic.public_ip:
        return str(vnic.public_ip)

    priv_ips = network.list_private_ips(vnic_id=vnic_id).data
    primary = next((p for p in priv_ips if p.is_primary), priv_ips[0])

    try:
        existing = network.get_public_ip_by_private_ip_id(
            oci.core.models.GetPublicIpByPrivateIpIdDetails(private_ip_id=primary.id)
        ).data
        if existing.ip_address:
            return str(existing.ip_address)
    except oci.exceptions.ServiceError as exc:
        if exc.status != 404:
            raise

    print("[OCI] Allocating Reserved Static Public IPv4...", flush=True)
    pub = network.create_public_ip(
        oci.core.models.CreatePublicIpDetails(
            compartment_id=tenancy_id,
            lifetime="RESERVED",
            display_name=RESERVED_IP_NAME,
            private_ip_id=primary.id,
        )
    ).data
    return str(pub.ip_address)


def _notify_telegram(static_ip: str, ocpus: float, memory_gb: float, boot_gb: int) -> None:
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        return
    msg = (
        f"Oracle Cloud Mumbai VM allocated!\n"
        f"Shape: {SHAPE} ({ocpus:g} OCPU / {memory_gb:g} GB RAM, {boot_gb} GB disk)\n"
        f"Static IP: {static_ip}\n"
        f"Next step: point trade.calclabz.com -> {static_ip} and deploy."
    )
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{bot_token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15):
            print("[NOTIFY] Telegram alert sent.", flush=True)
    except OSError as exc:
        print(f"[WARN] Telegram alert failed: {exc}", flush=True)


def _write_gh_output(provisioned: bool, created: bool) -> None:
    gh_output = os.getenv("GITHUB_OUTPUT", "").strip()
    if gh_output:
        with Path(gh_output).open("a", encoding="utf-8") as fh:
            fh.write(f"provisioned={'true' if provisioned else 'false'}\n")
            fh.write(f"created={'true' if created else 'false'}\n")


def _finish_provisioned(
    compute: oci.core.ComputeClient,
    network: oci.core.VirtualNetworkClient,
    tenancy_id: str,
    instance: oci.core.models.Instance,
    *,
    created_now: bool,
    ocpus: float,
    memory_gb: float,
    boot_gb: int,
    ip_file: Path | None,
) -> int:
    static_ip = _attach_or_get_static_ip(compute, network, tenancy_id, instance)
    _mask_ci(static_ip)
    if os.getenv("GITHUB_ACTIONS") == "true":
        print("[OCI] VM ready with Reserved Static IP (masked in CI logs; sent via Telegram).", flush=True)
    else:
        print(f"[OCI] VM ready with Reserved Static IP: {static_ip}", flush=True)
    if ip_file is not None:
        ip_file.write_text(f"{static_ip}\n", encoding="utf-8")
    _write_gh_output(provisioned=True, created=created_now)
    if created_now:
        _notify_telegram(static_ip, ocpus, memory_gb, boot_gb)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fast OCI SDK catcher for Always Free VM.Standard.A1.Flex in ap-mumbai-1."
    )
    parser.add_argument("--profile", default="DEFAULT", help="OCI config profile name")
    parser.add_argument("--ssh-pub-key", type=Path, default=Path.home() / ".ssh" / "oci_ai_options.pub")
    parser.add_argument("--duration-seconds", type=int, default=780, help="Max probe loop duration in seconds")
    parser.add_argument("--boot-gb", type=int, default=50, help="Boot volume GB (default 50; expandable later)")
    parser.add_argument("--ip-file", type=Path, default=None, help="Optional file to write acquired Static IP")
    parser.add_argument("--min-interval", type=float, default=32.0, help="Min sleep between non-429 probes")
    parser.add_argument("--max-interval", type=float, default=46.0, help="Max sleep between non-429 probes")
    args = parser.parse_args()

    ssh_pub_path = args.ssh_pub_key.expanduser()
    if not ssh_pub_path.exists():
        print(f"[ERROR] Missing SSH public key at {ssh_pub_path}", file=sys.stderr)
        return 1
    ssh_pub_text = ssh_pub_path.read_text(encoding="utf-8").strip()

    cfg = oci.config.from_file(profile_name=args.profile)
    tenancy_id = str(cfg["tenancy"])
    _mask_ci(tenancy_id)

    # Disable SDK auto-retries so each Out-of-Host-Capacity probe returns in ~0.3-1.5s instead of ~102s.
    no_retry = oci.retry.NoneRetryStrategy()
    identity = oci.identity.IdentityClient(cfg, retry_strategy=no_retry)
    network = oci.core.VirtualNetworkClient(cfg, retry_strategy=no_retry)
    compute = oci.core.ComputeClient(cfg, retry_strategy=no_retry)

    existing = _find_active_instance(compute, tenancy_id)
    if existing is not None:
        cfg_obj = existing.shape_config
        return _finish_provisioned(
            compute,
            network,
            tenancy_id,
            existing,
            created_now=False,
            ocpus=float(cfg_obj.ocpus) if cfg_obj else 0.0,
            memory_gb=float(cfg_obj.memory_in_gbs) if cfg_obj else 0.0,
            boot_gb=args.boot_gb,
            ip_file=args.ip_file,
        )

    ad_name, fault_domains, subnet_id, image_id = _ensure_subnet_and_metadata(
        identity, network, compute, tenancy_id
    )
    # Try smallest viable Always Free slice (1/6) more often to catch fragmented host capacity,
    # while still probing full 2/12 on every second slot.
    shape_candidates = [(1.0, 6.0), (2.0, 12.0)]
    combos = [(s, fd) for fd in fault_domains for s in shape_candidates]
    random.shuffle(combos)

    started = time.monotonic()
    deadline = started + max(0, args.duration_seconds)
    idx = 0
    probes = 0
    ooc_count = 0
    rl_count = 0
    err_count = 0
    rl_backoff = 60.0

    print(
        f"[START] Fast SDK catcher | ad={ad_name} | fds={len(fault_domains)} | combos={len(combos)} | "
        f"duration={args.duration_seconds}s | boot={args.boot_gb}GB",
        flush=True,
    )

    while True:
        (req_ocpus, req_mem), fault_domain = combos[idx % len(combos)]
        idx += 1
        probes += 1
        fd_label = fault_domain or "AUTO"

        t0 = time.monotonic()
        try:
            details = oci.core.models.LaunchInstanceDetails(
                availability_domain=ad_name,
                compartment_id=tenancy_id,
                display_name=INSTANCE_NAME,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=req_ocpus,
                    memory_in_gbs=req_mem,
                ),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=image_id,
                    boot_volume_size_in_gbs=args.boot_gb,
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=subnet_id,
                    assign_public_ip=False,
                ),
                metadata={"ssh_authorized_keys": ssh_pub_text},
                fault_domain=fault_domain,
            )
            launched = compute.launch_instance(details).data
            elapsed = time.monotonic() - t0
            print(
                f"[SUCCESS] Allocated {SHAPE} ({req_ocpus:g}/{req_mem:g}GB) fd={fd_label} in {elapsed:.2f}s!",
                flush=True,
            )
            return _finish_provisioned(
                compute,
                network,
                tenancy_id,
                launched,
                created_now=True,
                ocpus=req_ocpus,
                memory_gb=req_mem,
                boot_gb=args.boot_gb,
                ip_file=args.ip_file,
            )
        except oci.exceptions.ServiceError as exc:
            elapsed = time.monotonic() - t0
            msg = str(exc.message or "")
            code = str(exc.code or "")
            if "Out of host capacity" in msg or (exc.status == 500 and code == "InternalError"):
                ooc_count += 1
                rl_backoff = 60.0
                sleep_s = random.uniform(args.min_interval, args.max_interval)
                print(
                    f"[PROBE #{probes}] OOC ({req_ocpus:g}/{req_mem:g}GB fd={fd_label}) "
                    f"{elapsed:.2f}s | sleep={sleep_s:.1f}s",
                    flush=True,
                )
            elif exc.status == 429 or code == "TooManyRequests":
                rl_count += 1
                headers = getattr(exc, "headers", None) or {}
                retry_after_raw = next(
                    (str(v).strip() for k, v in headers.items() if str(k).lower() == "retry-after"),
                    "",
                )
                ra_note = f" retry_after={retry_after_raw}" if retry_after_raw else ""
                if retry_after_raw.isdigit() and 10 <= int(retry_after_raw) <= 180:
                    sleep_s = float(int(retry_after_raw)) + random.uniform(1.0, 4.0)
                else:
                    sleep_s = min(180.0, rl_backoff) + random.uniform(3.0, 10.0)
                rl_backoff = min(180.0, rl_backoff * 1.4)
                print(
                    f"[PROBE #{probes}] 429 ({req_ocpus:g}/{req_mem:g}GB fd={fd_label}) "
                    f"{elapsed:.2f}s{ra_note} | backoff={sleep_s:.1f}s",
                    flush=True,
                )
            elif code == "LimitExceeded":
                err_count += 1
                sleep_s = 60.0
                print(
                    f"[PROBE #{probes}] LIMIT ({req_ocpus:g}/{req_mem:g}GB fd={fd_label}): {msg} | sleep=60s",
                    flush=True,
                )
            elif exc.status == 401 or code == "NotAuthenticated":
                err_count += 1
                sleep_s = 15.0
                print(f"[PROBE #{probes}] TRANSIENT_401 | sleep=15s", flush=True)
                if err_count >= 5 and ooc_count == 0 and rl_count == 0:
                    raise
            else:
                raise
        except oci.exceptions.RequestException as exc:
            elapsed = time.monotonic() - t0
            err_count += 1
            print(f"[PROBE #{probes}] NET_ERR ({elapsed:.2f}s): {type(exc).__name__}; verifying state...", flush=True)
            check = _find_active_instance(compute, tenancy_id)
            if check is not None:
                return _finish_provisioned(
                    compute,
                    network,
                    tenancy_id,
                    check,
                    created_now=True,
                    ocpus=req_ocpus,
                    memory_gb=req_mem,
                    boot_gb=args.boot_gb,
                    ip_file=args.ip_file,
                )
            sleep_s = 30.0

        remaining = deadline - time.monotonic()
        if remaining <= sleep_s:
            break
        time.sleep(sleep_s)

    total_s = time.monotonic() - started
    print(
        f"[SUMMARY] duration={total_s:.0f}s probes={probes} out_of_capacity={ooc_count} "
        f"rate_limited={rl_count} errors={err_count}",
        flush=True,
    )
    _write_gh_output(provisioned=False, created=False)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
