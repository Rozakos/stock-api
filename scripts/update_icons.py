#!/usr/bin/env python3
"""Download or refresh the icon collection into ICON_DIR (default data/icons).

Usage:
    python scripts/update_icons.py

Fetches the NVSTly icons collection (https://github.com/nvstly/icons, about
100 MB) as one archive, unpacks only ticker_icons/*.png and swaps the folder in
atomically. Safe to run again, e.g. monthly. The running service notices the
new folder by itself.

ICON_DIR becomes a symlink into "<ICON_DIR>.d/"; the version before the current
one is kept there.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_URL = "https://codeload.github.com/nvstly/icons/tar.gz/refs/heads/main"
FILE_NAME = re.compile(r"[A-Z0-9][A-Z0-9.$\-]{0,23}\.png")
MAX_FILE = 2_000_000
MIN_FILES = 1000            # fewer means a broken download: keep what we have


def unpack(stream, dest: Path) -> tuple[int, int]:
    """Write the archive's ticker_icons/*.png into dest, one by one: no path
    from the archive is ever used. Returns (written, skipped)."""
    written = skipped = 0
    with tarfile.open(fileobj=stream, mode="r|gz") as tar:
        for member in tar:
            parts = member.name.split("/")
            if len(parts) != 3 or parts[1] != "ticker_icons" or not parts[2].endswith(".png"):
                continue
            if not (member.isfile() and FILE_NAME.fullmatch(parts[2]) and member.size <= MAX_FILE):
                skipped += 1
                continue
            data = tar.extractfile(member).read()
            # A few files named .png are JPEG or WEBP inside; Pillow reads them.
            if not (data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
                    or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
                skipped += 1
                continue
            (dest / parts[2]).write_bytes(data)
            written += 1
    return written, skipped


def install(stream, icon_dir: Path, min_files: int = MIN_FILES) -> tuple[int, int]:
    store = icon_dir.with_name(icon_dir.name + ".d")
    store.mkdir(parents=True, exist_ok=True)
    new = store / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{time.monotonic_ns()}"
    new.mkdir()
    try:
        written, skipped = unpack(stream, new)
        if written < min_files:
            raise RuntimeError(f"only {written} icons in the archive; nothing changed")
    except BaseException:
        shutil.rmtree(new, ignore_errors=True)
        raise

    previous = icon_dir.resolve() if icon_dir.is_symlink() else None
    if icon_dir.is_dir() and not icon_dir.is_symlink():
        previous = store / f"before-{new.name}"
        os.rename(icon_dir, previous)
    link = icon_dir.with_name(icon_dir.name + ".new")
    link.unlink(missing_ok=True)
    link.symlink_to(Path(store.name) / new.name)
    os.replace(link, icon_dir)  # atomic

    keep = {new.name, previous.name if previous else None}
    for old in store.iterdir():
        if old.name not in keep:
            shutil.rmtree(old, ignore_errors=True)
    return written, skipped


def main() -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    icon_dir = Path(os.getenv("ICON_DIR", str(ROOT / "data" / "icons")))
    if not icon_dir.is_absolute():
        icon_dir = ROOT / icon_dir
    req = urllib.request.Request(ARCHIVE_URL, headers={"User-Agent": "stock-api-icons/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as stream:
            written, skipped = install(stream, icon_dir)
    except Exception as exc:
        print(f"update failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"{written} icons in {icon_dir} ({skipped} files skipped)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
