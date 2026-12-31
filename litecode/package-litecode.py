#!/usr/bin/env python3
"""Build litecode-update.zip for the Google Drive updater / manual download.

Run this after every change in the Arena workspace, then replace the
zip in the LiteCode Drive folder (same file -> the PC updater keeps
working). The zip EXCLUDES secrets and local state:
  .env (API keys), .litecode/ (sessions/checkpoints), __pycache__/,
  .git/, *.pyc, *.zip, *.db* (IoT state).
Writes LITECODE_VERSION.txt (build stamp) into the project and the zip
so the PC updater can tell whether a build is actually new.
"""
import datetime
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT.parent / "litecode-update.zip"
EXCLUDE_DIRS = {".git", ".litecode", "__pycache__", ".cache", ".arena",
                ".venv", "node_modules", ".mypy_cache", ".pytest_cache"}
EXCLUDE_FILES = {".env", "PASTE-SETUP.txt"}  # secrets: never in the shared zip
EXCLUDE_SUFFIXES = {".pyc", ".zip", ".db", ".db-wal", ".db-shm", ".sqlite"}


def main() -> None:
    stamp = ("LiteCode build "
             + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
             + " UTC")
    (ROOT / "LITECODE_VERSION.txt").write_text(stamp + "\n", encoding="utf-8")
    count = 0
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(ROOT.rglob("*")):
            if p.is_dir():
                continue
            rel = p.relative_to(ROOT)
            if any(part in EXCLUDE_DIRS for part in rel.parts):
                continue
            if p.name in EXCLUDE_FILES or p.suffix in EXCLUDE_SUFFIXES:
                continue
            z.write(p, "litecode/" + rel.as_posix())
            count += 1
    print(f"{stamp} | files={count} | {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
