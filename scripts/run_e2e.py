from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
FRONTEND_DIR = ROOT / "frontend"


def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _pick_port(preferred: int) -> int:
    if _is_port_free(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_http(url: str, timeout_s: float = 45.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310
                if resp.status < 500:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"Service did not become ready at {url} within {timeout_s}s")


def _kill_proc_tree(proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        taskkill_exe = shutil.which("taskkill")
        if taskkill_exe:
            subprocess.run(  # noqa: S603
                [taskkill_exe, "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            proc.terminate()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def main() -> int:
    backend_port = _pick_port(8000)
    frontend_port = _pick_port(3000)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        db_file = Path(tmpdir) / "e2e_test.db"
        e2e_dist_dir = ".next-e2e"
        env = os.environ.copy()
        env["ENVIRONMENT"] = "test"
        env["TRADING_MODE"] = "PAPER"
        env["LIVE_EXECUTION_ENABLED"] = "false"
        env["BROKER_ADAPTER"] = "mock"
        env["NVIDIA_API_KEY"] = ""
        env["ANGEL_API_KEY"] = ""
        env["ANGEL_CLIENT_ID"] = ""
        env["ANGEL_PASSWORD"] = ""
        env["ANGEL_TOTP_SECRET"] = ""
        env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
        env["SYNC_DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
        env["JWT_SECRET_KEY"] = "e2e_test_jwt_secret_key_with_at_least_32_characters"  # noqa: S105
        env["ENCRYPTION_MASTER_KEY"] = "e2e_test_encryption_master_key_32_bytes_min"
        env["CORS_ORIGINS"] = f"http://127.0.0.1:{frontend_port},http://localhost:{frontend_port}"
        env["NEXT_PUBLIC_API_URL"] = f"http://127.0.0.1:{backend_port}/api/v1"
        env["NEXT_PUBLIC_WS_URL"] = f"ws://127.0.0.1:{backend_port}/ws/v1/stream"
        env["PLAYWRIGHT_BASE_URL"] = f"http://127.0.0.1:{frontend_port}"
        env["E2E_API_URL"] = f"http://127.0.0.1:{backend_port}/api/v1"
        env["NEXT_DIST_DIR"] = e2e_dist_dir

        uv_python = BACKEND_DIR / ".venv" / "Scripts" / "python.exe"
        if not uv_python.exists():
            uv_python = Path(sys.executable)
        npx_exe = shutil.which("npx")
        npm_exe = shutil.which("npm")
        if npx_exe is None or npm_exe is None:
            raise FileNotFoundError("npm/npx executables not found on PATH")

        subprocess.run(  # noqa: S603
            [str(uv_python), "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=env,
            check=True,
        )

        tsconfig_path = FRONTEND_DIR / "tsconfig.json"
        orig_tsconfig = tsconfig_path.read_text(encoding="utf-8") if tsconfig_path.exists() else None
        try:
            # Build an isolated E2E Next.js bundle in .next-e2e so running dev servers/ports are untouched
            subprocess.run(  # noqa: S603
                [npm_exe, "run", "build"],
                cwd=FRONTEND_DIR,
                env=env,
                shell=(os.name == "nt"),
                check=True,
            )

            backend_proc = subprocess.Popen(  # noqa: S603
                [
                    str(uv_python),
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(backend_port),
                ],
                cwd=BACKEND_DIR,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            frontend_proc = subprocess.Popen(  # noqa: S603
                [npx_exe, "next", "start", "-H", "127.0.0.1", "-p", str(frontend_port)],
                cwd=FRONTEND_DIR,
                env=env,
                shell=(os.name == "nt"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            try:
                wait_for_http(f"http://127.0.0.1:{backend_port}/api/v1/system/health")
                wait_for_http(f"http://127.0.0.1:{frontend_port}/login")

                res = subprocess.run(  # noqa: S603
                    [npx_exe, "playwright", "test"],
                    cwd=FRONTEND_DIR,
                    env=env,
                    shell=(os.name == "nt"),
                    check=False,
                )
                return res.returncode
            finally:
                _kill_proc_tree(frontend_proc)
                _kill_proc_tree(backend_proc)
        finally:
            if orig_tsconfig is not None:
                tsconfig_path.write_text(orig_tsconfig, encoding="utf-8")
            shutil.rmtree(FRONTEND_DIR / e2e_dist_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
