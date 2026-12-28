"""Sandbox entrypoint for predicted-forex-week-01 (program/v1).

The make.fun sandbox has no network and no secrets. All it must do is
copy the bind receipt PREDICTED.json from the repository root (/bot)
to /output/PREDICTED.json, byte-identical on both grading runs.
Live trading happens outside the sandbox via bot/run_bot.py.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    try:
        data = src.read_bytes()
        parsed = json.loads(data.decode("utf-8"))
        if not parsed.get("handle") or "order" not in parsed \
                or "receipt" not in parsed:
            print("PREDICTED.json missing handle/order/receipt",
                  file=sys.stderr)
            return 1
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json unreadable: {exc}", file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, output_dir / "PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
