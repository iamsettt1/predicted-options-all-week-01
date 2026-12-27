"""Sandbox entrypoint for predicted-options-all-week-01 (Python 3.13, stdlib only).

The make.fun sandbox runs offline with no secrets. Its only job is to copy the
bind receipt, PREDICTED.json, from the repository root (/bot in the sandbox,
or beside this file when run locally) to /output/PREDICTED.json. The live
trading bot is python/main.py and runs on the entrant's own machine.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def _source_candidates() -> list[Path]:
    here = Path(__file__).resolve().parent
    candidates = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if bot_dir:
        candidates.append(Path(bot_dir) / "PREDICTED.json")
    candidates.append(Path("/bot/PREDICTED.json"))
    candidates.append(here / "PREDICTED.json")
    candidates.append(Path.cwd() / "PREDICTED.json")
    # De-duplicate while keeping order.
    seen: set[str] = set()
    unique: list[Path] = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def main() -> int:
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output")
    src = next((p for p in _source_candidates() if p.is_file()), None)
    if src is None:
        print("PREDICTED.json not found in /bot or beside main.py", file=sys.stderr)
        return 1
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        dst = output_dir / "PREDICTED.json"
        if src.resolve() != dst.resolve():
            shutil.copyfile(src, dst)
    except OSError as exc:
        # Locally /output may not exist or may not be writable; that is not a
        # failure of the receipt itself. In the sandbox /output is provided.
        print(f"could not write {output_dir}/PREDICTED.json: {exc}", file=sys.stderr)
        if str(output_dir) == "/output" and Path("/bot").is_dir():
            return 1
        print(f"source receipt verified at {src} ({src.stat().st_size} bytes)")
        return 0
    print(f"copied {src} -> {output_dir / 'PREDICTED.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
