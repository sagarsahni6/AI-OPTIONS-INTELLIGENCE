from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

# NOTE: this is a fast local pre-check only. The authoritative gate is
# gitleaks in CI (full history). Keep patterns broad but low-noise.
SECRET_PATTERNS = [
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"-----BEGIN (RSA|EC|OPENSSH|PRIVATE) KEY-----"),
    re.compile(r"\bghp_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk_live_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\b\d{8,10}:AA[0-9A-Za-z_-]{30,}\b"),  # Telegram bot token
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),  # JWT
]

FORBIDDEN_FILES = {".env", ".env.local", ".env.production", ".env.staging"}


def _iter_non_ignored_files() -> list[pathlib.Path]:
    git_exe = shutil.which("git")
    if git_exe and (ROOT / ".git").exists():
        res = subprocess.run(  # noqa: S603
            [git_exe, "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return [ROOT / line for line in res.stdout.splitlines() if line.strip()]
    return [
        path
        for path in ROOT.rglob("*")
        if path.is_file() and not any(part in {".git", ".venv", "node_modules", ".next"} for part in path.parts)
    ]


def main() -> int:
    issues: list[str] = []
    for path in _iter_non_ignored_files():
        if not path.is_file():
            continue
        if path.name in FORBIDDEN_FILES:
            issues.append(f"Unignored or tracked secret file present: {path}")
        if path.suffix in {".py", ".ts", ".tsx", ".yml", ".yaml", ".json", ".md", ".sh", ".toml"}:
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for pat in SECRET_PATTERNS:
                if pat.search(text):
                    issues.append(f"Potential secret pattern matched in {path}")

    if issues:
        for item in issues:
            print(f"[SECURITY FAIL] {item}")
        return 1

    print("[SECURITY PASS] No committed/unignored .env files or embedded private/API key literals detected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
