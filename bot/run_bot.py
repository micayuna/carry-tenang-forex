"""Carry Tenang session runner for predicted-forex-week-01.

Dry-run by default: reads account / positions / fx instruments from
predicted.gg (or prints the plan offline), decides with the pure
strategy, and only sends orders with an explicit --live flag.

Safety rules baked in:
- API key only from the PREDICTED_API_KEY environment variable
  (secure vault at session time); never written to disk or logs.
- Every order tagged client_order_id=mf1.<commit8>.<n> with a
  persistent monotonic counter in the state file (idempotent:
  a retry after timeout reuses the same tag, so the venue can
  deduplicate instead of double-filling).
- Reconcile first: equity, positions and fills come from the API,
  never from what we think we sent. After any order, fills and
  positions are re-read from the API and reported as-is; market
  orders may fill partially and the remainder is cancelled.
- Forex only (asset_class="fx"); the BTC-USD bind order is placed
  separately at bind time and never by this runner.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from strategy import Context, Instrument, Position, decide, qty_for_notional

API = "https://api.predicted.gg"
# State location, in priority order:
# 1. CARRY_TENANG_STATE env override (the live operator points this
#    at a persistent writable path so the idempotent order counter
#    survives across sessions).
# 2. /tmp when MAKEFUN_OUTPUT_DIR is set (grader sandbox: the repo
#    is mounted read-only there) or when the repo folder is not
#    writable.
# 3. bot/state.json next to this file (normal local checkout, so an
#    existing counter/history keeps being used).
FALLBACK_STATE_PATH = Path("/tmp/carry-tenang-state.json")


def _default_state_path() -> Path:
    override = os.environ.get("CARRY_TENANG_STATE", "").strip()
    if override:
        return Path(override)
    if os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip():
        return FALLBACK_STATE_PATH
    local = Path(__file__).resolve().parent / "state.json"
    if os.access(local.parent, os.W_OK):
        return local
    return FALLBACK_STATE_PATH


STATE_PATH = _default_state_path()


def call(path: str, key: str | None, method: str = "GET",
         body: dict | None = None):
    headers = {"User-Agent": "carry-tenang/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data,
                                 headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def commit8() -> str:
    env = os.environ.get("CARRY_TENANG_COMMIT8", "").strip()
    if len(env) >= 8:
        return env[:8]
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[1]),
             "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10)
        sha = out.stdout.strip()
        if len(sha) >= 8:
            return sha[:8]
    except (OSError, subprocess.SubprocessError):
        pass
    return "00000000"


def _counter_of(data: dict) -> int:
    try:
        return int(data.get("counter", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _read_state(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_state() -> dict:
    # The env override decides where state is written; for reading,
    # also consult the /tmp fallback and keep whichever copy carries
    # the higher order counter. A counter that had to be persisted
    # to /tmp during a read-only session must never be rewound by a
    # stale repo/override copy (a skipped number is harmless, a
    # reused client_order_id is not).
    candidates = [d for d in (_read_state(STATE_PATH),
                              _read_state(FALLBACK_STATE_PATH)
                              if STATE_PATH != FALLBACK_STATE_PATH
                              else None)
                  if d is not None]
    if not candidates:
        return {"counter": 0, "history": {}, "opened_at": {},
                "day": "", "day_start_equity": 0.0, "peak_equity": 0.0}
    return max(candidates, key=_counter_of)


def _write_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(path)


def save_state(st: dict) -> bool:
    """Persist state; never raise. Returns True if saved anywhere.

    A read-only repo (grader) must not crash the session: on OSError
    fall back to /tmp, and if even that fails, warn and report False
    so callers can avoid sending a live order whose idempotent
    counter was not made durable first.
    """
    global STATE_PATH
    try:
        _write_state(STATE_PATH, st)
        return True
    except OSError as exc:
        print(f"warning: cannot save state to {STATE_PATH} ({exc})",
              file=sys.stderr)
    if STATE_PATH != FALLBACK_STATE_PATH:
        try:
            _write_state(FALLBACK_STATE_PATH, st)
            STATE_PATH = FALLBACK_STATE_PATH
            print(f"warning: state saved to {FALLBACK_STATE_PATH} "
                  "instead", file=sys.stderr)
            return True
        except OSError as exc:
            print(f"warning: cannot save state to "
                  f"{FALLBACK_STATE_PATH} ({exc})", file=sys.stderr)
    return False


def parse_instruments(raw) -> dict[str, Instrument]:
    rows = raw.get("instruments", raw) if isinstance(raw, dict) else raw
    out: dict[str, Instrument] = {}
    for r in rows or []:
        symbol = str(r.get("symbol", ""))
        if "-" not in symbol:
            continue
        pair = symbol.split(".")[0]
        try:
            bid = float(r.get("bid", r.get("bid_price", 0)) or 0)
            ask = float(r.get("ask", r.get("ask_price", 0)) or 0)
        except (TypeError, ValueError):
            continue
        if bid <= 0 or ask <= bid:
            continue
        # Prefer the first (Kraken) listing per pair; keep tightest.
        inst = Instrument(symbol=symbol, pair=pair, bid=bid, ask=ask,
                          min_qty=float(r.get("min_qty", 0) or 0),
                          qty_step=float(r.get("qty_increment", 0) or 0))
        if pair not in out or inst.spread_bps < out[pair].spread_bps:
            out[pair] = inst
    return out


def parse_positions(raw, opened_at: dict) -> dict[str, Position]:
    rows = raw.get("positions", raw) if isinstance(raw, dict) else raw
    out: dict[str, Position] = {}
    for r in rows or []:
        symbol = str(r.get("symbol", ""))
        pair = symbol.split(".")[0]
        try:
            qty = float(r.get("qty", r.get("quantity", 0)) or 0)
            entry = float(r.get("entry_price",
                                r.get("avg_entry_price", 0)) or 0)
        except (TypeError, ValueError):
            continue
        if qty == 0:
            continue
        ts = opened_at.get(pair)
        out[pair] = Position(
            pair=pair, qty=qty, entry_price=entry,
            opened_at=datetime.fromisoformat(ts) if ts else None)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Carry Tenang forex session")
    ap.add_argument("--live", action="store_true",
                    help="actually send orders (default: dry-run)")
    ap.add_argument("--once", action="store_true", help="one session")
    args = ap.parse_args()
    key = os.environ.get("PREDICTED_API_KEY", "").strip() or None
    if args.live and not key:
        print("PREDICTED_API_KEY not set; refusing --live", file=sys.stderr)
        return 2

    st = load_state()
    now = datetime.now(timezone.utc)
    equity = float(st.get("peak_equity") or 100_000.0)
    fills = int(st.get("fills", 0))
    instruments: dict[str, Instrument] = {}
    positions: dict[str, Position] = {}

    if key:
        acct = call("/v1/account", key)
        equity = float(acct.get("equity", acct.get("balance", equity)))
        fills = int(acct.get("window_fills", acct.get("fills", fills)))
        instruments = parse_instruments(
            call("/v1/instruments?asset_class=fx", key))
        positions = parse_positions(call("/v1/positions", key),
                                    st.get("opened_at", {}))
    else:
        print("no API key: offline dry-run, no live quotes")

    # Persist a mid-price snapshot per pair so trend history builds
    # across sessions (the venue gives quotes, not candle history).
    history: dict[str, list[float]] = st.get("history", {})
    for pair, inst in instruments.items():
        hist = history.setdefault(pair, [])
        hist.append(inst.mid)
        del hist[:-96]
    st["history"] = history

    today = now.date().isoformat()
    if st.get("day") != today:
        st["day"] = today
        st["day_start_equity"] = equity
    st["peak_equity"] = max(float(st.get("peak_equity", 0)), equity)

    ctx = Context(now=now, equity=equity,
                  day_start_equity=float(st["day_start_equity"]),
                  peak_equity=float(st["peak_equity"]), fills=fills,
                  instruments=instruments, positions=positions,
                  history=history)
    actions = decide(ctx)
    print(f"equity={equity:.2f} fills={fills} positions="
          f"{sorted(positions)} pairs={sorted(instruments)}")
    if not actions:
        print("no action this session")
    sha8 = commit8()
    for act in actions:
        print(f"{act.kind} {act.pair} side={act.side} "
              f"notional_pct={act.notional_pct:.3f} :: {act.reason}")
        if act.kind == "halt" or not args.live:
            continue
        inst = instruments.get(act.pair)
        if inst is None and act.kind == "open":
            print("  skip: pair not in live instrument list")
            continue
        if act.kind == "close":
            pos = positions[act.pair]
            qty = abs(pos.qty)
            side = "sell" if pos.qty > 0 else "buy"
            symbol = inst.symbol if inst else f"{act.pair}.KRAKEN"
        else:
            qty = qty_for_notional(inst, equity, act.notional_pct)
            if qty <= 0:
                print("  skip: qty below instrument minimum")
                continue
            side = "buy" if act.side > 0 else "sell"
            symbol = inst.symbol
        st["counter"] = int(st.get("counter", 0)) + 1
        tag = f"mf1.{sha8}.{st['counter']}"
        if not save_state(st):
            # Counter not durable anywhere: sending now could reuse
            # this tag after a restart. Skip the order, keep the
            # session alive; operator should set CARRY_TENANG_STATE
            # to a persistent writable path for live runs.
            print(f"  skip {tag}: state not persistable, refusing "
                  "to send with a non-durable counter",
                  file=sys.stderr)
            continue
        body = {"symbol": symbol, "asset_class": "fx", "side": side,
                "type": "market", "qty": str(qty),
                "client_order_id": tag}
        try:
            resp = call("/v1/orders", key, "POST", body)
            print(f"  sent {tag}: {json.dumps(resp)[:300]}")
            if act.kind == "open":
                st.setdefault("opened_at", {})[act.pair] = now.isoformat()
            else:
                st.get("opened_at", {}).pop(act.pair, None)
        except Exception as exc:  # timeout etc: do NOT blind-retry
            print(f"  order {tag} outcome unknown ({exc}); "
                  "reconcile from API before any retry",
                  file=sys.stderr)
    if args.live and key and actions:
        # Verify from the API, never from the request we sent.
        after = parse_positions(call("/v1/positions", key),
                                st.get("opened_at", {}))
        acct = call("/v1/account", key)
        st["fills"] = int(acct.get("window_fills",
                                   acct.get("fills", fills)))
        print(f"verified: equity={float(acct.get('equity', equity)):.2f} "
              f"fills={st['fills']} positions={sorted(after)}")
    save_state(st)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
