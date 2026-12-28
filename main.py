"""Carry Tenang entrypoint for predicted-forex-week-01.

Two jobs, in order:

1. Surface the make.fun bind receipt. If ``PREDICTED.json`` sits next
   to this file, copy it into ``/output/`` when that directory is
   writable (the sandbox convention) and print a short summary either
   way, so a reviewer can see which agent this repo is bound to
   without opening the file.

2. Run one bot session in dry-run mode. The session runner in
   ``bot/run_bot.py`` already defaults to dry-run and only sends
   orders behind an explicit ``--live`` flag, so this entrypoint
   simply forwards ``--once`` and never adds ``--live`` itself.
   Passing ``--live`` through this file is refused on purpose:
   live sessions are started deliberately by the operator, with the
   API key injected from the secure vault at that moment, not by
   whatever happens to execute ``main.py``.

Paper trading only; no real funds, no entry fee.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RECEIPT = ROOT / "PREDICTED.json"
OUTPUT_DIR = Path("/output")


def show_bind_receipt() -> None:
    """Copy/print the bind receipt if it exists; stay quiet if not."""
    if not RECEIPT.exists():
        print("PREDICTED.json not found yet (bind step not done)")
        return
    try:
        receipt = json.loads(RECEIPT.read_text())
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json unreadable: {exc}", file=sys.stderr)
        return
    agent = receipt.get("agent") or receipt.get("handle") or "unknown"
    print(f"bound agent: {agent}")
    if OUTPUT_DIR.is_dir():
        try:
            shutil.copyfile(RECEIPT, OUTPUT_DIR / "PREDICTED.json")
            print("bind receipt copied to /output/PREDICTED.json")
        except OSError as exc:
            print(f"could not copy receipt to /output: {exc}",
                  file=sys.stderr)


def run_dry_session() -> int:
    """Load bot/run_bot.py by path and run one dry-run session."""
    runner_path = ROOT / "bot" / "run_bot.py"
    spec = importlib.util.spec_from_file_location(
        "carry_tenang_run_bot", runner_path)
    if spec is None or spec.loader is None:
        print(f"cannot load {runner_path}", file=sys.stderr)
        return 1
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    saved_argv = sys.argv
    try:
        # --once only: dry-run is the runner's default, and this
        # entrypoint must never be the thing that goes live.
        sys.argv = [str(runner_path), "--once"]
        return int(module.main())
    finally:
        sys.argv = saved_argv


def main() -> int:
    if "--live" in sys.argv[1:]:
        print("main.py refuses --live; start live sessions via "
              "bot/run_bot.py --once --live with the vault key",
              file=sys.stderr)
        return 2
    show_bind_receipt()
    return run_dry_session()


if __name__ == "__main__":
    raise SystemExit(main())
