"""Scan generated public files for private data.

The scan looks for coordinate words, comma route ids, map links,
long decimals, and a date with a clock time. It reports the file and
the rule. It does not print the matched text.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_COORD = re.compile(r"(?i)\b(latitude|longitude|start_lat|start_lon|end_lat|end_lon)\b")
_ROUTE_ID = re.compile(r"[0-9a-fA-F]{16}\|")
_MAP = re.compile(r"(?i)(openstreetmap|google\.com/maps|maps\.google|mapbox)")
_PRECISE = re.compile(r"(?<![\w.])-?\d{1,3}\.\d{5,}(?![\w])")
_DRIVE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")


def scan_text(text: str) -> list[str]:
    """Rule names hit by this text. Empty means the text is publishable."""
    hits: list[str] = []
    if _COORD.search(text):
        hits.append("coordinate-word")
    if _ROUTE_ID.search(text):
        hits.append("route-id")
    if _MAP.search(text):
        hits.append("map")
    if _PRECISE.search(text):
        hits.append("precise-number")
    for line in text.splitlines():
        if "Updated " in line:
            continue
        if _DRIVE_TIME.search(line):
            hits.append("drive-time")
            break
    return hits


def scan_tree(root: Path) -> list[str]:
    """Scan every file under ``root``. Each hit is ``path: rule``."""
    found: list[str] = []
    if not root.exists():
        return [f"{root}: missing"]
    paths = [root] if root.is_file() else _public_files(root)
    for path in paths:
        if path.name.startswith("."):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.name if root.is_file() else path.relative_to(root).as_posix()
        for rule in scan_text(text):
            found.append(f"{rel}: {rule}")
    return found


def _public_files(root: Path) -> list[Path]:
    """Files a visitor can fetch. Skip git metadata and hidden names."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != ".git" and not name.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            found.append(Path(dirpath) / name)
    found.sort()
    return found


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python3 -m op_usage.privacy DIRECTORY", file=sys.stderr)
        return 2
    hits = scan_tree(Path(args[0]))
    if hits:
        print("privacy scan failed", file=sys.stderr)
        for hit in hits:
            print(hit, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
