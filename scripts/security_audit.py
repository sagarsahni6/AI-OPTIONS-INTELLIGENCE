from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

SECRET_PATTERNS = [
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"-----BEGIN (RSA|EC|OPENSSH|PRIVATE) KEY-----"),
]

FORBIDDEN_FILES = {".env", ".env.local", ".env.production", ".env.staging"}


def main() -> int:
    issues: list[str] = []
    for path in ROOT.rglob("*"):
        if any(part in {".git", ".venv", "node_modules", ".next"} for part in path.parts):
            continue
        if path.is_file():
            if path.name in FORBIDDEN_FILES:
                issues.append(f"Forbidden secret file present in workspace: {path}")
            if path.suffix in {".py", ".ts", ".tsx", ".yml", ".yaml", ".json", ".md"}:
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

    print("[SECURITY PASS] No committed .env files or embedded private/API key literals detected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
