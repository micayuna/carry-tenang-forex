"""Carry Tenang — pure forex strategy for predicted-forex-week-01.

MPPM gamma=10 punishes variance/drawdown far harder than it rewards
raw profit, so this bot trades like a metronome, not a gambler:

- Only liquid majors, re-checked against the live instrument list
  every session (pairs can leave the list mid-race).
- Carry bias (long the higher-yielding side) is a *tie-breaker*,
  never the whole edge: a week is too short for carry alone.
  Entry needs trend (EMA spread) aligned with, or clearly stronger
  than, the carry direction.
- Edge must clear costs first: spread + fee buffer + overnight
  financing buffer, all in bps, before any order is sized.
- Small clips: <=12% of equity notional per pair (half size while
  banking the fill minimum), <=24% gross, every single order far
  under the 25%-of-equity rule and far from 5% margin liquidation.
- Tight exits: -20 bps stop, +35 bps take-profit, 12h time stop.
- Kill switches: -0.8% day P&L or -1.5% from peak equity flattens
  everything and halts new entries for the trading day.
- Calendar aware: no orders in the 16:55-17:15 New York rollover
  pause, flatten before the New Year closure (31 Dec 17:00 NY to
  3 Jan 17:00 NY) and before the 4 Jan 17:00 NY deadline.
- Fills: 12-14 small rotations banked early (gate is >=10), then
  size stays small and entries get pickier.

Everything here is pure: no I/O, no clock reads except the `now`
passed in, so the whole decision surface is unit-testable offline.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

# --- constants (bps = 1/100 of a percent) ---------------------------
TARGET_FILLS = 12            # gate is 10; bank a small buffer
MAX_FILLS_SOFT = 16          # beyond this, only exits / strong signals
CLIP_PCT = 0.12              # notional per pair, fraction of equity
CLIP_PCT_EARLY = 0.06        # half size while fills < TARGET_FILLS
MAX_GROSS_PCT = 0.24         # total open notional cap
MAX_ORDER_PCT = 0.15         # hard cap per order (< 25% rule)
STOP_BPS = 20.0
TAKE_PROFIT_BPS = 35.0
TIME_STOP_HOURS = 12.0
MAX_SPREAD_BPS = 8.0         # majors only; wider = stand aside
FEE_BUFFER_BPS = 2.0         # unknown taker fee, assumed worst-ish
FINANCING_BPS_PER_DAY = 1.0  # overnight financing buffer
MIN_TREND_BPS = 6.0          # EMA spread needed for a full-size entry
STRONG_TREND_BPS = 18.0      # trend this strong may override carry
DAY_LOSS_LIMIT_PCT = 0.008   # -0.8% day -> flatten + halt
PEAK_DRAWDOWN_LIMIT_PCT = 0.015

# Carry bias by pair: +1 = long base earns carry, -1 = short base.
# Approximate policy-rate ordering late 2026 (USD/AUD/GBP > EUR > JPY);
# used only as a tie-breaker, refreshed by judgement, not by feed.
CARRY_BIAS = {
    "AUD-USD": +1,   # AUD yield above USD
    "GBP-USD": +1,   # GBP roughly at/above USD
    "EUR-USD": -1,   # EUR below USD
    "USD-JPY": +1,   # USD well above JPY
    "USD-CAD": +1,
    "USD-CHF": +1,
    "EUR-JPY": +1,
    "EUR-GBP": -1,
}
# Preference order: most liquid majors first.
PREFERRED = ["EUR-USD", "GBP-USD", "AUD-USD", "USD-JPY",
             "USD-CAD", "USD-CHF", "EUR-JPY", "EUR-GBP"]

NY = timezone(timedelta(hours=-5))  # EST in Dec/Jan; no DST in window
HOLIDAY_START = datetime(2026, 12, 31, 17, 0, tzinfo=NY)
HOLIDAY_END = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
DEADLINE = datetime(2027, 1, 4, 17, 0, tzinfo=NY)
FLATTEN_BEFORE_HOLIDAY = HOLIDAY_START - timedelta(hours=5)
FLATTEN_FINAL = DEADLINE - timedelta(hours=1)


@dataclass
class Instrument:
    symbol: str          # e.g. "EUR-USD.KRAKEN"
    pair: str            # e.g. "EUR-USD"
    bid: float
    ask: float
    min_qty: float = 0.0
    qty_step: float = 0.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self) -> float:
        if self.mid <= 0:
            return float("inf")
        return (self.ask - self.bid) / self.mid * 10_000.0


@dataclass
class Position:
    pair: str
    qty: float           # signed, base currency
    entry_price: float
    opened_at: datetime | None = None

    @property
    def side(self) -> int:
        return 1 if self.qty > 0 else -1 if self.qty < 0 else 0

    def pnl_bps(self, mid: float) -> float:
        if self.entry_price <= 0 or self.side == 0:
            return 0.0
        return self.side * (mid - self.entry_price) / self.entry_price * 10_000.0


@dataclass
class Action:
    kind: str            # "open" | "close" | "halt"
    pair: str
    side: int = 0        # +1 long base, -1 short base (open only)
    notional_pct: float = 0.0
    reason: str = ""


@dataclass
class Context:
    now: datetime
    equity: float
    day_start_equity: float
    peak_equity: float
    fills: int
    instruments: dict[str, Instrument] = field(default_factory=dict)
    positions: dict[str, Position] = field(default_factory=dict)
    history: dict[str, list[float]] = field(default_factory=dict)


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def trend_bps(closes: list[float]) -> float:
    """EMA(6)-EMA(24) spread in bps of price; 0 without enough data."""
    if len(closes) < 8 or closes[-1] <= 0:
        return 0.0
    return (ema(closes, 6) - ema(closes, 24)) / closes[-1] * 10_000.0


def in_rollover_pause(now: datetime) -> bool:
    ny = now.astimezone(NY)
    mins = ny.hour * 60 + ny.minute
    return 16 * 60 + 55 <= mins < 17 * 60 + 15


def market_open(now: datetime) -> bool:
    if HOLIDAY_START <= now < HOLIDAY_END:
        return False
    if now >= DEADLINE:
        return False
    ny = now.astimezone(NY)
    # FX week: Sun 17:00 NY to Fri 17:00 NY.
    if ny.weekday() == 5:                      # Saturday
        return False
    if ny.weekday() == 6 and ny.hour < 17:     # Sunday before open
        return False
    if ny.weekday() == 4 and ny.hour >= 17:    # Friday after close
        return False
    return not in_rollover_pause(now)


def must_flatten(now: datetime) -> str | None:
    if FLATTEN_BEFORE_HOLIDAY <= now < HOLIDAY_END:
        return "flatten before New Year closure / weekend gap"
    if now >= FLATTEN_FINAL:
        return "flatten before deadline"
    return None


def kill_switch(ctx: Context) -> str | None:
    if ctx.day_start_equity > 0:
        day = ctx.equity / ctx.day_start_equity - 1.0
        if day <= -DAY_LOSS_LIMIT_PCT:
            return f"day loss {day:.2%} hits limit"
    if ctx.peak_equity > 0:
        dd = ctx.equity / ctx.peak_equity - 1.0
        if dd <= -PEAK_DRAWDOWN_LIMIT_PCT:
            return f"drawdown {dd:.2%} from peak hits limit"
    return None


def cost_bps(inst: Instrument, hold_days: float = 1.0) -> float:
    """Round-trip cost estimate the edge must clear, in bps."""
    return (inst.spread_bps + FEE_BUFFER_BPS
            + FINANCING_BPS_PER_DAY * max(hold_days, 0.0))


def entry_signal(ctx: Context, inst: Instrument) -> tuple[int, float, str]:
    """Return (side, strength_bps, reason); side 0 = no entry."""
    if inst.spread_bps > MAX_SPREAD_BPS:
        return 0, 0.0, f"spread {inst.spread_bps:.1f}bps too wide"
    trend = trend_bps(ctx.history.get(inst.pair, []))
    carry = CARRY_BIAS.get(inst.pair, 0)
    costs = cost_bps(inst)
    early = ctx.fills < TARGET_FILLS
    # Full entry: trend aligned with carry (or overwhelming trend),
    # and expected drift clears costs with room to spare.
    if abs(trend) >= MIN_TREND_BPS:
        side = 1 if trend > 0 else -1
        if carry and side != carry and abs(trend) < STRONG_TREND_BPS:
            return 0, abs(trend), "trend fights carry, not strong enough"
        if abs(trend) < costs:
            return 0, abs(trend), "trend does not clear spread+fee+financing"
        return side, abs(trend), f"trend {trend:+.1f}bps clears costs {costs:.1f}bps"
    # Early fill-banking: carry direction, half size, spread must be
    # tight so the rotation itself is cheap. Never after target fills.
    if early and carry and inst.spread_bps <= MAX_SPREAD_BPS / 2:
        return carry, abs(trend), "early carry clip to bank fills"
    return 0, abs(trend), "no clear trend"


def decide(ctx: Context) -> list[Action]:
    """One session decision: exits first, then at most a few entries."""
    actions: list[Action] = []
    flat_reason = must_flatten(ctx.now)
    kill = kill_switch(ctx)

    # 1) Exits: flatten windows, kill switch, stop/TP/time-stop.
    for pair, pos in sorted(ctx.positions.items()):
        if pos.side == 0:
            continue
        inst = ctx.instruments.get(pair)
        if flat_reason or kill:
            actions.append(Action("close", pair, reason=flat_reason or kill or ""))
            continue
        if inst is None:
            # Pair left the list: only reduce/close is allowed anyway.
            actions.append(Action("close", pair, reason="pair delisted"))
            continue
        pnl = pos.pnl_bps(inst.mid)
        age_h = ((ctx.now - pos.opened_at).total_seconds() / 3600.0
                 if pos.opened_at else 0.0)
        if pnl <= -STOP_BPS:
            actions.append(Action("close", pair, reason=f"stop {pnl:.1f}bps"))
        elif pnl >= TAKE_PROFIT_BPS:
            actions.append(Action("close", pair, reason=f"take-profit {pnl:.1f}bps"))
        elif age_h >= TIME_STOP_HOURS:
            actions.append(Action("close", pair, reason=f"time stop {age_h:.0f}h"))

    if flat_reason or kill or not market_open(ctx.now):
        if kill and not actions:
            actions.append(Action("halt", "", reason=kill))
        return actions
    if ctx.fills >= MAX_FILLS_SOFT:
        return actions

    # 2) Entries: preferred majors first, gross cap respected,
    #    never two directions in one pair, never add to a loser.
    closing = {a.pair for a in actions if a.kind == "close"}
    gross = sum(abs(p.qty) * (ctx.instruments[p.pair].mid
                              if p.pair in ctx.instruments else p.entry_price)
                for p in ctx.positions.values() if p.pair not in closing)
    gross_pct = gross / ctx.equity if ctx.equity > 0 else 1.0
    clip = CLIP_PCT_EARLY if ctx.fills < TARGET_FILLS else CLIP_PCT
    for pair in PREFERRED:
        if gross_pct + clip > MAX_GROSS_PCT:
            break
        if pair in ctx.positions and pair not in closing:
            continue
        inst = ctx.instruments.get(pair)
        if inst is None or inst.bid <= 0 or inst.ask <= inst.bid:
            continue
        side, _strength, reason = entry_signal(ctx, inst)
        if side == 0:
            continue
        notional = min(clip, MAX_ORDER_PCT)
        actions.append(Action("open", pair, side=side,
                              notional_pct=notional, reason=reason))
        gross_pct += notional
    return actions


def qty_for_notional(inst: Instrument, equity: float,
                     notional_pct: float) -> float:
    """Base-currency qty for a USD notional, honouring min/step.

    For USD-base pairs (USD-JPY etc.) notional is already in base;
    for XXX-USD pairs divide by price. Returns 0 if below min_qty.
    """
    if equity <= 0 or inst.mid <= 0:
        return 0.0
    notional_usd = equity * min(notional_pct, MAX_ORDER_PCT)
    base = inst.pair.split("-")[0]
    qty = notional_usd if base == "USD" else notional_usd / inst.mid
    if inst.qty_step > 0:
        qty = int(qty / inst.qty_step) * inst.qty_step
    if inst.min_qty > 0 and qty < inst.min_qty:
        return 0.0
    return round(qty, 8)
