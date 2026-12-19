from __future__ import annotations

import argparse
import configparser
import io
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SSH_KEY = Path.home() / ".ssh" / "oci_ai_options"

SYNCABLE_PROVIDER_KEYS = (
    "NVIDIA_API_KEY",
    "NVIDIA_BASE_URL",
    "NIM_MODEL_PRIMARY_REASONING",
    "NIM_MODEL_FAST_ANALYTICAL",
    "NIM_MODEL_INDEPENDENT_REVIEWER",
    "NIM_MODEL_FALLBACK",
    "ANGEL_API_KEY",
    "ANGEL_CLIENT_ID",
    "ANGEL_PASSWORD",
    "ANGEL_TOTP_SECRET",
    "TELEGRAM_ENABLED",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TELEGRAM_WEBHOOK_SECRET",
)

EXCLUDE_TOP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    ".next",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "logs",
    "test-results",
    "playwright-report",
}


class DeployError(RuntimeError):
    """Raised when OCI CLI provisioning or remote SSH deployment fails."""


class CapacityBusyError(DeployError):
    """Raised when OCI Mumbai host capacity is temporarily exhausted."""


def _find_oci_exe() -> str:
    found = shutil.which("oci")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("oci.exe" if os.name == "nt" else "oci")
    if candidate.exists():
        return str(candidate)
    raise DeployError("OCI CLI ('oci') was not found on PATH.")


def _load_oci_profile(profile: str) -> tuple[str, str, bool]:
    cfg_path = Path.home() / ".oci" / "config"
    if not cfg_path.exists():
        raise DeployError(
            "OCI CLI is not authenticated yet (~/.oci/config missing). "
            "Run: oci session authenticate --region ap-mumbai-1 --profile-name DEFAULT"
        )
    parser = configparser.ConfigParser()
    parser.read(cfg_path, encoding="utf-8")
    if profile not in parser:
        raise DeployError(f"Profile '{profile}' not found in {cfg_path}.")
    section = parser[profile]
    tenancy = section.get("tenancy", "").strip()
    region = section.get("region", "ap-mumbai-1").strip()
    uses_session_token = bool(section.get("security_token_file", "").strip())
    if not tenancy:
        raise DeployError(f"Missing 'tenancy' in {cfg_path} profile '{profile}'.")
    return tenancy, region, uses_session_token


def _run_oci(
    oci_exe: str,
    args: list[str],
    *,
    profile: str,
    uses_session_token: bool,
    parse_json: bool = True,
) -> Any:
    cmd = [oci_exe, *args, "--profile", profile]
    if uses_session_token:
        cmd.extend(["--auth", "security_token"])
    err = ""
    for attempt in range(5):
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            if not parse_json:
                return res.stdout
            out = res.stdout.strip()
            return json.loads(out) if out else {}
        err = (res.stderr or res.stdout or "").strip()
        if "NotAuthenticated" in err and attempt < 4:
            time.sleep(5)
            continue
        break
    raise DeployError(f"OCI command failed ({' '.join(args[:3])}): {err}")


def _refresh_session_if_needed(oci_exe: str, profile: str, uses_session_token: bool) -> None:
    if not uses_session_token:
        return
    subprocess.run(
        [oci_exe, "session", "refresh", "--profile", profile],
        capture_output=True,
        text=True,
        check=False,
    )


def _ensure_network(
    oci_exe: str,
    *,
    compartment_id: str,
    profile: str,
    uses_session_token: bool,
) -> str:
    vcns = _run_oci(
        oci_exe,
        ["network", "vcn", "list", "-c", compartment_id],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    vcn = next((v for v in vcns if v.get("display-name") == "ai-options-vcn" and v.get("lifecycle-state") == "AVAILABLE"), None)
    if vcn is None:
        print("[OCI] Creating VCN ai-options-vcn (10.0.0.0/16)...")
        vcn = _run_oci(
            oci_exe,
            [
                "network",
                "vcn",
                "create",
                "-c",
                compartment_id,
                "--display-name",
                "ai-options-vcn",
                "--cidr-blocks",
                '["10.0.0.0/16"]',
                "--dns-label",
                "aioptionsvcn",
                "--wait-for-state",
                "AVAILABLE",
            ],
            profile=profile,
            uses_session_token=uses_session_token,
        )["data"]
    vcn_id = str(vcn["id"])

    igws = _run_oci(
        oci_exe,
        ["network", "internet-gateway", "list", "-c", compartment_id, "--vcn-id", vcn_id],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    igw = next((g for g in igws if g.get("lifecycle-state") == "AVAILABLE"), None)
    if igw is None:
        print("[OCI] Creating Internet Gateway ai-options-igw...")
        igw = _run_oci(
            oci_exe,
            [
                "network",
                "internet-gateway",
                "create",
                "-c",
                compartment_id,
                "--vcn-id",
                vcn_id,
                "--display-name",
                "ai-options-igw",
                "--is-enabled",
                "true",
                "--wait-for-state",
                "AVAILABLE",
            ],
            profile=profile,
            uses_session_token=uses_session_token,
        )["data"]
    igw_id = str(igw["id"])

    rt_id = str(vcn["default-route-table-id"])
    route_rules = json.dumps([{"destination": "0.0.0.0/0", "destinationType": "CIDR_BLOCK", "networkEntityId": igw_id}])
    _run_oci(
        oci_exe,
        [
            "network",
            "route-table",
            "update",
            "--rt-id",
            rt_id,
            "--route-rules",
            route_rules,
            "--force",
        ],
        profile=profile,
        uses_session_token=uses_session_token,
    )

    # SSH must never be world-open. With an explicit operator CIDR the SSH
    # rule is scoped to it; without one, provisioning continues but NO SSH
    # ingress rule is created (the VM stays unreachable on port 22 until the
    # operator sets OCI_SSH_ALLOWED_CIDR and re-runs, or adds the rule in
    # the OCI console). Hard-failing here broke the capacity-retry loop:
    # the network ensure runs on every attempt, long before capacity exists.
    ssh_cidr = os.environ.get("OCI_SSH_ALLOWED_CIDR", "").strip()
    ssh_rules: list[dict[str, object]] = []
    if ssh_cidr:
        try:
            ssh_network = ipaddress.ip_network(ssh_cidr, strict=False)
        except ValueError as exc:
            raise DeployError(f"OCI_SSH_ALLOWED_CIDR is not a valid CIDR: {ssh_cidr}") from exc
        if ssh_network.prefixlen == 0 and os.environ.get("OCI_ALLOW_WORLD_SSH") != "true":
            raise DeployError(
                "OCI_SSH_ALLOWED_CIDR=0.0.0.0/0 would expose SSH to the world. "
                "Set OCI_ALLOW_WORLD_SSH=true only as a deliberate, temporary override."
            )
        ssh_rules = [
            {
                "protocol": "6",
                "source": str(ssh_network),
                "isStateless": False,
                "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
            }
        ]
    else:
        print(
            "[OCI] WARNING: OCI_SSH_ALLOWED_CIDR not set — provisioning without any SSH "
            "ingress rule (port 22 stays closed). Set the OCI_SSH_ALLOWED_CIDR secret "
            "(e.g. 203.0.113.7/32) to enable operator SSH."
        )

    sl_id = str(vcn["default-security-list-id"])
    ingress_rules = json.dumps(
        ssh_rules
        + [
            {
                "protocol": "6",
                "source": "0.0.0.0/0",
                "isStateless": False,
                "tcpOptions": {"destinationPortRange": {"min": port, "max": port}},
            }
            for port in (80, 443)
        ]
        + [
            {
                "protocol": "1",
                "source": "0.0.0.0/0",
                "isStateless": False,
                "icmpOptions": {"type": 3, "code": 4},
            }
        ]
    )
    egress_rules = json.dumps([{"protocol": "all", "destination": "0.0.0.0/0", "isStateless": False}])
    _run_oci(
        oci_exe,
        [
            "network",
            "security-list",
            "update",
            "--security-list-id",
            sl_id,
            "--ingress-security-rules",
            ingress_rules,
            "--egress-security-rules",
            egress_rules,
            "--force",
        ],
        profile=profile,
        uses_session_token=uses_session_token,
    )

    subnets = _run_oci(
        oci_exe,
        ["network", "subnet", "list", "-c", compartment_id, "--vcn-id", vcn_id],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    subnet = next((s for s in subnets if s.get("lifecycle-state") == "AVAILABLE"), None)
    if subnet is None:
        print("[OCI] Creating public subnet ai-options-subnet (10.0.1.0/24)...")
        subnet = _run_oci(
            oci_exe,
            [
                "network",
                "subnet",
                "create",
                "-c",
                compartment_id,
                "--vcn-id",
                vcn_id,
                "--display-name",
                "ai-options-subnet",
                "--cidr-block",
                "10.0.1.0/24",
                "--dns-label",
                "aioptionssub",
                "--route-table-id",
                rt_id,
                "--security-list-ids",
                json.dumps([sl_id]),
                "--wait-for-state",
                "AVAILABLE",
            ],
            profile=profile,
            uses_session_token=uses_session_token,
        )["data"]
    return str(subnet["id"])


def _find_ubuntu_arm_image(
    oci_exe: str,
    *,
    compartment_id: str,
    shape: str,
    profile: str,
    uses_session_token: bool,
) -> str:
    images = _run_oci(
        oci_exe,
        [
            "compute",
            "image",
            "list",
            "-c",
            compartment_id,
            "--operating-system",
            "Canonical Ubuntu",
            "--operating-system-version",
            "24.04",
            "--shape",
            shape,
            "--sort-by",
            "TIMECREATED",
            "--sort-order",
            "DESC",
            "--limit",
            "10",
        ],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    standard = [img for img in images if "Minimal" not in str(img.get("display-name", ""))]
    chosen = (standard or images)[0] if (standard or images) else None
    if not chosen:
        raise DeployError(f"No Ubuntu 24.04 image found for shape {shape}.")
    return str(chosen["id"])


def _ensure_instance_and_static_ip(
    oci_exe: str,
    *,
    compartment_id: str,
    subnet_id: str,
    ssh_pub_key: Path,
    ocpus: float,
    memory_gb: float,
    boot_gb: int,
    retry_minutes: int,
    retry_forever: bool,
    fallback_6gb: bool,
    profile: str,
    uses_session_token: bool,
) -> tuple[str, bool]:
    shape = "VM.Standard.A1.Flex"
    instances = _run_oci(
        oci_exe,
        ["compute", "instance", "list", "-c", compartment_id],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    active = next(
        (
            inst
            for inst in instances
            if inst.get("display-name") == "ai-options-prod"
            and inst.get("lifecycle-state") in {"PROVISIONING", "STARTING", "RUNNING"}
        ),
        None,
    )

    created_now = active is None
    if active is None:
        ads = [
            str(ad["name"])
            for ad in _run_oci(
                oci_exe,
                ["iam", "availability-domain", "list", "-c", compartment_id],
                profile=profile,
                uses_session_token=uses_session_token,
            ).get("data", [])
        ]
        image_id = _find_ubuntu_arm_image(
            oci_exe,
            compartment_id=compartment_id,
            shape=shape,
            profile=profile,
            uses_session_token=uses_session_token,
        )
        shape_candidates = [(ocpus, memory_gb)]
        if fallback_6gb and (ocpus > 1 or memory_gb > 6):
            shape_candidates.append((1.0, 6.0))

        deadline = None if retry_forever else (time.monotonic() + max(0, retry_minutes) * 60)
        attempt = 0
        while active is None:
            attempt += 1
            for idx, (req_ocpus, req_mem) in enumerate(shape_candidates):
                if idx > 0:
                    time.sleep(20)
                for ad_name in ads:
                    print(
                        f"[OCI] Attempt {attempt}: launching {shape} ({req_ocpus} OCPU, {req_mem} GB) in {ad_name}...",
                        flush=True,
                    )
                    try:
                        launched = _run_oci(
                            oci_exe,
                            [
                                "compute",
                                "instance",
                                "launch",
                                "-c",
                                compartment_id,
                                "--availability-domain",
                                ad_name,
                                "--display-name",
                                "ai-options-prod",
                                "--shape",
                                shape,
                                "--shape-config",
                                json.dumps({"ocpus": req_ocpus, "memoryInGBs": req_mem}),
                                "--image-id",
                                image_id,
                                "--subnet-id",
                                subnet_id,
                                "--assign-public-ip",
                                "false",
                                "--boot-volume-size-in-gbs",
                                str(boot_gb),
                                "--ssh-authorized-keys-file",
                                str(ssh_pub_key),
                                "--wait-for-state",
                                "RUNNING",
                            ],
                            profile=profile,
                            uses_session_token=uses_session_token,
                        )
                        active = launched["data"]
                        break
                    except DeployError as exc:
                        msg = str(exc)
                        if any(
                            code in msg
                            for code in (
                                "Out of host capacity",
                                "LimitExceeded",
                                "TooManyRequests",
                                "RequestException",
                                "timed out",
                            )
                        ):
                            print(f"[OCI] Transient capacity/network error in {ad_name}; checking state & retrying...", flush=True)
                            existing = _run_oci(
                                oci_exe,
                                ["compute", "instance", "list", "-c", compartment_id],
                                profile=profile,
                                uses_session_token=uses_session_token,
                            ).get("data", [])
                            found = next(
                                (
                                    inst
                                    for inst in existing
                                    if inst.get("display-name") == "ai-options-prod"
                                    and inst.get("lifecycle-state") in {"PROVISIONING", "STARTING", "RUNNING"}
                                ),
                                None,
                            )
                            if found is not None:
                                active = found
                                break
                            continue
                        raise
                if active is not None:
                    break
            if active is not None or (deadline is not None and time.monotonic() >= deadline):
                break
            print("[OCI] Waiting 75s before retrying capacity...", flush=True)
            time.sleep(75)
            _refresh_session_if_needed(oci_exe, profile, uses_session_token)

        if active is None:
            raise CapacityBusyError(
                "Unable to acquire Ampere VM.Standard.A1.Flex capacity in ap-mumbai-1 right now. "
                "Re-run with --retry-minutes 60 --fallback-6gb."
            )

    instance_id = str(active["id"])
    if os.getenv("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{instance_id}", flush=True)
    if active.get("lifecycle-state") != "RUNNING":
        print("[OCI] Waiting for instance to reach RUNNING...")
        active = _run_oci(
            oci_exe,
            ["compute", "instance", "get", "--instance-id", instance_id, "--wait-for-state", "RUNNING"],
            profile=profile,
            uses_session_token=uses_session_token,
        )["data"]

    vnics = _run_oci(
        oci_exe,
        ["compute", "instance", "list-vnics", "-c", compartment_id, "--instance-id", instance_id],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    if not vnics:
        raise DeployError(f"No VNIC attached to instance {instance_id}")
    vnic = vnics[0]
    if vnic.get("public-ip"):
        return str(vnic["public-ip"]), created_now

    vnic_id = str(vnic["id"])
    priv_ips = _run_oci(
        oci_exe,
        ["network", "private-ip", "list", "--vnic-id", vnic_id],
        profile=profile,
        uses_session_token=uses_session_token,
    ).get("data", [])
    primary_priv = next((p for p in priv_ips if p.get("is-primary")), priv_ips[0])
    priv_ip_id = str(primary_priv["id"])

    try:
        existing_pub = _run_oci(
            oci_exe,
            ["network", "public-ip", "get", "--private-ip-id", priv_ip_id],
            profile=profile,
            uses_session_token=uses_session_token,
        ).get("data", {})
        if existing_pub.get("ip-address"):
            return str(existing_pub["ip-address"]), created_now
    except DeployError:
        pass

    print("[OCI] Allocating Reserved Static Public IPv4...")
    pub = _run_oci(
        oci_exe,
        [
            "network",
            "public-ip",
            "create",
            "-c",
            compartment_id,
            "--lifetime",
            "RESERVED",
            "--display-name",
            "ai-options-static-ip",
            "--private-ip-id",
            priv_ip_id,
            "--wait-for-state",
            "ASSIGNED",
        ],
        profile=profile,
        uses_session_token=uses_session_token,
    )["data"]
    return str(pub["ip-address"]), created_now


def _wait_for_ssh(host: str, timeout_s: int = 180) -> None:
    print(f"[SSH] Waiting for port 22 on {host}...")
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, 22), timeout=5):
                print("[SSH] Port 22 reachable.")
                return
        except OSError:
            time.sleep(5)
    raise DeployError(f"Timed out waiting for SSH on {host}:22")


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        values[key] = val
    return values


def _build_prod_env(*, static_ip: str, domain: str, sync_provider_keys: bool) -> str:
    template_lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    local_env = _parse_env_file(ROOT / ".env") if sync_provider_keys else {}

    jwt_secret = secrets.token_urlsafe(48)
    enc_master_key = secrets.token_urlsafe(48)
    pg_pass = secrets.token_urlsafe(24)
    grafana_pass = secrets.token_urlsafe(18)

    use_https = bool(domain and domain != ":80")
    scheme = "https" if use_https else "http"
    ws_scheme = "wss" if use_https else "ws"
    origin_host = domain if use_https else static_ip

    overrides: dict[str, str] = {
        "ENVIRONMENT": "production",
        "DEBUG": "false",
        "TRADING_MODE": "PAPER",
        "LIVE_EXECUTION_ENABLED": "false",
        "BROKER_ADAPTER": local_env.get("BROKER_ADAPTER", "mock") if sync_provider_keys else "mock",
        "JWT_SECRET_KEY": jwt_secret,
        "ENCRYPTION_MASTER_KEY": enc_master_key,
        "CORS_ORIGINS": f"{scheme}://{origin_host}",
        "POSTGRES_PASSWORD": pg_pass,
        "DATABASE_URL": f"postgresql+asyncpg://trading_app:{pg_pass}@postgres:5432/ai_options_intel",
        "SYNC_DATABASE_URL": f"postgresql+psycopg://trading_app:{pg_pass}@postgres:5432/ai_options_intel",
        "ANGEL_STATIC_IP": static_ip,
        "NEXT_PUBLIC_API_URL": f"{scheme}://{origin_host}/api/v1",
        "NEXT_PUBLIC_WS_URL": f"{ws_scheme}://{origin_host}/ws/v1/stream",
        "BIND_HOST": "127.0.0.1",
        "DOMAIN": domain or ":80",
        "GRAFANA_ADMIN_PASSWORD": grafana_pass,
    }
    if sync_provider_keys:
        for key in SYNCABLE_PROVIDER_KEYS:
            if key in local_env and local_env[key] != "":
                overrides[key] = local_env[key]

    out_lines: list[str] = []
    seen: set[str] = set()
    for line in template_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out_lines.append(line)
            continue
        k = stripped.split("=", 1)[0].strip()
        seen.add(k)
        if k in overrides:
            v = overrides[k].replace('"', '\\"')
            out_lines.append(f'{k}="{v}"')
        else:
            out_lines.append(line)

    for k, v in overrides.items():
        if k not in seen:
            escaped = v.replace('"', '\\"')
            out_lines.append(f'{k}="{escaped}"')

    return "\n".join(out_lines) + "\n"


def _create_repo_tarball(dest_tar: Path) -> None:
    def _should_skip(rel_parts: tuple[str, ...], name: str) -> bool:
        if any(part in EXCLUDE_TOP_DIRS for part in rel_parts):
            return True
        if name.startswith(".env") and name != ".env.example":
            return True
        return name.endswith((".db", ".db-shm", ".db-wal", ".sqlite", ".sqlite3", ".log", ".tsbuildinfo"))

    with tarfile.open(dest_tar, "w:gz") as tar:
        for path in ROOT.rglob("*"):
            rel = path.relative_to(ROOT)
            if _should_skip(rel.parts, path.name):
                continue
            if path.is_file():
                # Normalize LF line endings for shell scripts so Windows CRLF never breaks Linux bash
                if path.suffix == ".sh":
                    raw = path.read_bytes().replace(b"\r\n", b"\n")
                    info = tarfile.TarInfo(name=rel.as_posix())
                    info.size = len(raw)
                    info.mode = 0o755
                    tar.addfile(info, io.BytesIO(raw))
                else:
                    tar.add(path, arcname=rel.as_posix())


def _ssh_cmd(ssh_exe: str, key_path: Path, host: str, remote_cmd: str, *, stdin_text: str | None = None) -> None:
    cmd = [
        ssh_exe,
        "-i",
        str(key_path),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=15",
        f"ubuntu@{host}",
        remote_cmd,
    ]
    res = subprocess.run(cmd, input=stdin_text, text=True, check=False)
    if res.returncode != 0:
        raise DeployError(f"Remote SSH command failed ({res.returncode}): {remote_cmd[:80]}")


def _scp_upload(scp_exe: str, key_path: Path, local_file: Path, host: str, remote_path: str) -> None:
    cmd = [
        scp_exe,
        "-i",
        str(key_path),
        "-o",
        "StrictHostKeyChecking=accept-new",
        str(local_file),
        f"ubuntu@{host}:{remote_path}",
    ]
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise DeployError(f"SCP upload failed for {local_file.name}")


def deploy_stack_on_vm(*, host: str, ssh_key: Path, domain: str, sync_provider_keys: bool) -> None:
    ssh_exe = shutil.which("ssh")
    if not ssh_exe:
        raise DeployError("OpenSSH ssh executable was not found on PATH.")

    print("[DEPLOY] Writing production .env on server (never echoed)...")
    prod_env = _build_prod_env(static_ip=host, domain=domain, sync_provider_keys=sync_provider_keys)
    _ssh_cmd(
        ssh_exe,
        ssh_key,
        host,
        "cat > ~/trading-tool/.env && chmod 600 ~/trading-tool/.env",
        stdin_text=prod_env,
    )

    print("[DEPLOY] Building and launching Docker Compose stack...")
    _ssh_cmd(
        ssh_exe,
        ssh_key,
        host,
        "cd ~/trading-tool && sudo docker compose -f docker-compose.yml -f infrastructure/docker/compose.prod.yml -f infrastructure/docker/compose.caddy.yml up -d --build",
    )
    print("[DEPLOY] Running Alembic database migrations (TimescaleDB)...")
    _ssh_cmd(
        ssh_exe,
        ssh_key,
        host,
        "cd ~/trading-tool && sudo docker compose exec -T backend alembic upgrade head",
    )
    print("[DEPLOY] Restarting backend and workers against migrated schema...")
    _ssh_cmd(
        ssh_exe,
        ssh_key,
        host,
        "cd ~/trading-tool && sudo docker compose restart backend celery-worker celery-beat market-worker ai-worker reconciliation-worker",
    )
    _ssh_cmd(
        ssh_exe,
        ssh_key,
        host,
        "sleep 5 && curl -fsS http://127.0.0.1:8000/api/v1/system/health && echo ''",
    )

    public_url = f"https://{domain}/login" if domain and domain != ":80" else f"http://{host}/login"
    print("\n========================================================")
    print("ORACLE CLOUD DEPLOYMENT COMPLETE")
    print(f"Static Public IPv4 : {host}")
    print(f"Terminal Login URL : {public_url}")
    print(f"SSH Access         : ssh -i \"{ssh_key}\" ubuntu@{host}")
    print("========================================================")


def bootstrap_vm(*, host: str, ssh_key: Path) -> None:
    ssh_exe = shutil.which("ssh")
    scp_exe = shutil.which("scp")
    if not ssh_exe or not scp_exe:
        raise DeployError("OpenSSH ssh/scp executables were not found on PATH.")

    _wait_for_ssh(host)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        bootstrap_lf = tmp_dir / "bootstrap_ubuntu.sh"
        bootstrap_raw = (ROOT / "infrastructure" / "oracle" / "bootstrap_ubuntu.sh").read_bytes().replace(b"\r\n", b"\n")
        bootstrap_lf.write_bytes(bootstrap_raw)

        tar_path = tmp_dir / "trading-tool.tar.gz"
        print("[DEPLOY] Packaging repository archive (excluding secrets, .venv, local DB)...")
        _create_repo_tarball(tar_path)

        print(f"[DEPLOY] Uploading bootstrap & repository to ubuntu@{host}...")
        _scp_upload(scp_exe, ssh_key, bootstrap_lf, host, "/tmp/bootstrap_ubuntu.sh")
        _scp_upload(scp_exe, ssh_key, tar_path, host, "/tmp/trading-tool.tar.gz")

    print("[DEPLOY] Bootstrapping Ubuntu firewall, swap, and Docker...")
    _ssh_cmd(ssh_exe, ssh_key, host, "chmod +x /tmp/bootstrap_ubuntu.sh && bash /tmp/bootstrap_ubuntu.sh")
    _ssh_cmd(
        ssh_exe,
        ssh_key,
        host,
        "rm -rf ~/trading-tool && mkdir -p ~/trading-tool && tar -xzf /tmp/trading-tool.tar.gz -C ~/trading-tool && rm -f /tmp/trading-tool.tar.gz",
    )


def deploy_to_vm(*, host: str, ssh_key: Path, domain: str, sync_provider_keys: bool) -> None:
    bootstrap_vm(host=host, ssh_key=ssh_key)
    deploy_stack_on_vm(host=host, ssh_key=ssh_key, domain=domain, sync_provider_keys=sync_provider_keys)


def _notify_telegram_if_configured(static_ip: str) -> None:
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        return
    msg = (
        f"Oracle Cloud Mumbai VM allocated!\n"
        f"Static IP: {static_ip}\n"
        f"Next step: point trade.calclabz.com -> {static_ip} and deploy."
    )
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{bot_token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15):
            print("[NOTIFY] Telegram alert sent.", flush=True)
    except OSError as exc:
        print(f"[WARN] Telegram notification failed: {exc}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision OCI Mumbai Always Free VM and deploy AI Options Intelligence.")
    parser.add_argument("--profile", default="DEFAULT", help="OCI CLI config profile name")
    parser.add_argument("--ssh-key", type=Path, default=DEFAULT_SSH_KEY, help="Path to SSH private key")
    parser.add_argument("--domain", default="", help="Public domain (e.g. trade.example.com) for automatic HTTPS")
    parser.add_argument("--ocpus", type=float, default=2.0, help="Ampere OCPUs (default 2)")
    parser.add_argument("--memory-gb", type=float, default=12.0, help="Memory in GB (default 12)")
    parser.add_argument("--boot-gb", type=int, default=80, help="Boot volume GB (default 80)")
    parser.add_argument("--retry-minutes", type=int, default=15, help="Minutes to retry on Out of host capacity")
    parser.add_argument("--retry-forever", action="store_true", help="Retry until A1.Flex instance is acquired")
    parser.add_argument("--soft-capacity-exit", action="store_true", help="Exit 0 when capacity is temporarily full (for CI cron)")
    parser.add_argument("--ip-file", type=Path, default=None, help="Optional file path to write acquired Static IP")
    parser.add_argument("--fallback-6gb", action="store_true", help="Fallback to 1 OCPU / 6 GB if 2/12 capacity is full")
    parser.add_argument(
        "--sync-provider-keys",
        action="store_true",
        help="Copy NVIDIA_API_KEY / ANGEL_* / TELEGRAM_* from local .env while generating fresh prod DB/JWT secrets",
    )
    parser.add_argument("--host", default="", help="Skip OCI provisioning and deploy directly to an existing VM IP")
    parser.add_argument("--provision-only", action="store_true", help="Only provision OCI network, VM, and Reserved Static IP")
    parser.add_argument("--bootstrap-only", action="store_true", help="Provision/bootstrap Ubuntu host without starting Docker stack")
    args = parser.parse_args()

    ssh_key: Path = args.ssh_key.expanduser()
    ssh_pub = Path(f"{ssh_key}.pub")
    if not ssh_pub.exists():
        raise DeployError(f"SSH public key missing at {ssh_pub}")
    if not args.provision_only and not ssh_key.exists():
        raise DeployError(f"SSH private key missing at {ssh_key}")

    if args.host:
        static_ip = args.host.strip()
    else:
        oci_exe = _find_oci_exe()
        tenancy_id, _region, uses_session_token = _load_oci_profile(args.profile)
        _refresh_session_if_needed(oci_exe, args.profile, uses_session_token)
        subnet_id = _ensure_network(
            oci_exe,
            compartment_id=tenancy_id,
            profile=args.profile,
            uses_session_token=uses_session_token,
        )
        try:
            static_ip, created_now = _ensure_instance_and_static_ip(
                oci_exe,
                compartment_id=tenancy_id,
                subnet_id=subnet_id,
                ssh_pub_key=ssh_pub,
                ocpus=args.ocpus,
                memory_gb=args.memory_gb,
                boot_gb=args.boot_gb,
                retry_minutes=args.retry_minutes,
                retry_forever=bool(args.retry_forever),
                fallback_6gb=args.fallback_6gb,
                profile=args.profile,
                uses_session_token=uses_session_token,
            )
        except CapacityBusyError as exc:
            if args.soft_capacity_exit:
                print(f"[INFO] {exc}", flush=True)
                return 0
            raise

        is_ci = os.getenv("GITHUB_ACTIONS") == "true"
        if is_ci:
            print(f"::add-mask::{static_ip}", flush=True)
            print("[OCI] VM ready with Reserved Static IP (masked in CI logs; sent via Telegram).", flush=True)
        else:
            print(f"[OCI] VM ready with Reserved Static IP: {static_ip}", flush=True)

        gh_output = os.getenv("GITHUB_OUTPUT", "").strip()
        if gh_output:
            with Path(gh_output).open("a", encoding="utf-8") as out_f:
                out_f.write(f"created={'true' if created_now else 'false'}\n")
                out_f.write("provisioned=true\n")

        if args.ip_file is not None:
            args.ip_file.write_text(f"{static_ip}\n", encoding="utf-8")
        if created_now:
            _notify_telegram_if_configured(static_ip)

    if args.provision_only:
        return 0
    if args.bootstrap_only:
        bootstrap_vm(host=static_ip, ssh_key=ssh_key)
        return 0

    deploy_to_vm(
        host=static_ip,
        ssh_key=ssh_key,
        domain=args.domain.strip(),
        sync_provider_keys=bool(args.sync_provider_keys),
    )
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    try:
        sys.exit(main())
    except DeployError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
