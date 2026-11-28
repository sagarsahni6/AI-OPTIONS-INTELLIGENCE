from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
FRONTEND_DIR = ROOT / "frontend"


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
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        db_file = Path(tmpdir) / "e2e_test.db"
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
        env["NEXT_PUBLIC_API_URL"] = "http://127.0.0.1:8000/api/v1"
        env["NEXT_PUBLIC_WS_URL"] = "ws://127.0.0.1:8000/ws/v1/stream"
        env["PLAYWRIGHT_BASE_URL"] = "http://127.0.0.1:3000"
        env["E2E_API_URL"] = "http://127.0.0.1:8000/api/v1"

        uv_python = BACKEND_DIR / ".venv" / "Scripts" / "python.exe"
        if not uv_python.exists():
            uv_python = Path(sys.executable)
        npx_exe = shutil.which("npx")
        if npx_exe is None:
            raise FileNotFoundError("npx executable not found on PATH")

        subprocess.run(  # noqa: S603
            [str(uv_python), "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=env,
            check=True,
        )

        backend_proc = subprocess.Popen(  # noqa: S603
            [str(uv_python), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"],
            cwd=BACKEND_DIR,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        frontend_proc = subprocess.Popen(  # noqa: S603
            [npx_exe, "next", "start", "-H", "127.0.0.1", "-p", "3000"],
            cwd=FRONTEND_DIR,
            env=env,
            shell=(os.name == "nt"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        try:
            wait_for_http("http://127.0.0.1:8000/api/v1/system/health")
            wait_for_http("http://127.0.0.1:3000/login")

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


if __name__ == "__main__":
    sys.exit(main())
