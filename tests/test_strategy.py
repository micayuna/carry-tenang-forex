"""Offline unit tests for Carry Tenang. Run: python3 tests/test_strategy.py"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
from strategy import (Context, Instrument, Position, decide,
                      in_rollover_pause, market_open, qty_for_notional,
                      trend_bps)

NY = timezone(timedelta(hours=-5))
MON = datetime(2026, 12, 28, 15, 0, tzinfo=NY)  # Mon afternoon NY


def inst(pair="EUR-USD", bid=1.1000, ask=1.1001, **kw):
    return Instrument(symbol=f"{pair}.KRAKEN", pair=pair,
                      bid=bid, ask=ask, **kw)


def ctx(**kw):
    base = dict(now=MON, equity=100_000.0, day_start_equity=100_000.0,
                peak_equity=100_000.0, fills=0,
                instruments={"EUR-USD": inst(),
                             "AUD-USD": inst("AUD-USD", 0.6600, 0.6601),
                             "USD-JPY": inst("USD-JPY", 155.00, 155.02)},
                positions={}, history={})
    base.update(kw)
    return Context(**base)


def rising(start=1.09, step=0.0004, n=40):
    return [start + step * i for i in range(n)]


def test_trend_sign():
    assert trend_bps(rising()) > 0
    assert trend_bps(rising(1.11, -0.0004)) < 0
    assert trend_bps([1.1, 1.1]) == 0.0


def test_early_carry_clips_half_size():
    acts = decide(ctx())
    opens = [a for a in acts if a.kind == "open"]
    assert opens, "early session should bank fills with carry clips"
    assert all(a.notional_pct <= 0.06 for a in opens)
    assert sum(a.notional_pct for a in opens) <= 0.24
    # EUR-USD carry bias is short; AUD-USD and USD-JPY long.
    sides = {a.pair: a.side for a in opens}
    assert sides.get("EUR-USD") == -1
    assert sides.get("AUD-USD") == 1


def test_no_entry_when_spread_wide():
    wide = {"EUR-USD": inst(bid=1.1000, ask=1.1020)}  # ~18 bps
    acts = decide(ctx(instruments=wide, fills=12))
    assert not [a for a in acts if a.kind == "open"]


def test_trend_aligned_full_clip_after_fills():
    hist = {"AUD-USD": rising(0.65, 0.0003)}
    acts = decide(ctx(fills=12, history=hist,
                      instruments={"AUD-USD": inst("AUD-USD", 0.662, 0.6621)}))
    opens = [a for a in acts if a.kind == "open"]
    assert len(opens) == 1 and opens[0].side == 1
    assert opens[0].notional_pct == 0.12


def test_trend_fighting_carry_blocked():
    # EUR-USD rising = long, but carry bias is short and trend modest.
    hist = {"EUR-USD": rising(1.095, 0.00012)}
    acts = decide(ctx(fills=12, history=hist))
    assert not [a for a in acts if a.kind == "open" and a.pair == "EUR-USD"]


def test_stop_and_take_profit():
    pos = {"AUD-USD": Position("AUD-USD", 9000, 0.6600, MON)}
    down = {"AUD-USD": inst("AUD-USD", 0.6580, 0.6581)}   # ~-29 bps
    acts = decide(ctx(positions=pos, instruments=down, fills=12))
    assert any(a.kind == "close" and "stop" in a.reason for a in acts)
    up = {"AUD-USD": inst("AUD-USD", 0.6630, 0.6631)}     # ~+45 bps
    acts = decide(ctx(positions=pos, instruments=up, fills=12))
    assert any(a.kind == "close" and "take-profit" in a.reason for a in acts)


def test_kill_switch_flattens():
    pos = {"AUD-USD": Position("AUD-USD", 9000, 0.6600, MON)}
    acts = decide(ctx(positions=pos, equity=99_100.0))  # -0.9% day
    assert acts and all(a.kind == "close" for a in acts)


def test_rollover_and_holiday():
    assert in_rollover_pause(datetime(2026, 12, 28, 17, 5, tzinfo=NY))
    assert not market_open(datetime(2027, 1, 1, 12, 0, tzinfo=NY))
    assert market_open(MON)
    # Flatten window before New Year closure.
    pos = {"AUD-USD": Position("AUD-USD", 9000, 0.6600, MON)}
    late = datetime(2026, 12, 31, 13, 0, tzinfo=NY)
    acts = decide(ctx(now=late, positions=pos, fills=12))
    assert any(a.kind == "close" for a in acts)
    assert not any(a.kind == "open" for a in acts)


def test_delisted_pair_closed():
    pos = {"GBP-USD": Position("GBP-USD", 8000, 1.2700, MON)}
    acts = decide(ctx(positions=pos, fills=12))
    assert any(a.kind == "close" and a.pair == "GBP-USD" for a in acts)


def test_qty_sizing_caps():
    eur = inst(min_qty=100, qty_step=100)
    q = qty_for_notional(eur, 100_000, 0.12)
    assert 0 < q * eur.mid <= 12_000
    assert q % 100 == 0
    jpy = inst("USD-JPY", 155.0, 155.02)
    assert qty_for_notional(jpy, 100_000, 0.12) == 12_000  # USD base
    tiny = inst(min_qty=10_000_000)
    assert qty_for_notional(tiny, 100_000, 0.12) == 0.0
    # Even a huge request is capped at 15% of equity.
    assert qty_for_notional(jpy, 100_000, 0.90) == 15_000


def test_no_new_entries_after_fill_soft_cap():
    acts = decide(ctx(fills=16, history={"AUD-USD": rising(0.65, 0.0003)}))
    assert not [a for a in acts if a.kind == "open"]


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print(f"ok {name}")
    print(f"{len(tests)}/{len(tests)} passed")
