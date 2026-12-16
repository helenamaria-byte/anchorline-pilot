"""The risk engine: plain, deterministic code that owns every buy and sell decision.

The LLM proposes; this module disposes. Pure functions only (no I/O) so every rule is unit-tested.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime

from .conditions import FORBIDDEN_EVENT_TYPES, Conditions
from .timeutil import ET, at_et, hhmm, nth_session


@dataclass
class Book:
    equity: float
    cash: float
    positions: dict[str, float]            # symbol -> market value (USD)
    pending_buy_notional: float = 0.0      # open buy orders not yet filled
    pending_symbols: set[str] = field(default_factory=set)
    day_start_equity: float = 0.0
    pilot_start_equity: float = 100_000.0
    trades_today: int = 0
    halted_today: bool = False             # daily loss halt already triggered today (latched)
    kill_latched: bool = False             # pilot loss kill switch triggered at some point (latched)
    ledger_mismatch: bool = False          # broker and our trade ledger disagree (confirmed twice)


@dataclass
class Proposal:
    ticker: str
    score_total: int
    trust: float
    price: float                 # limit price to be used
    avg_dollar_volume: float
    move_pct: float
    event_type: str
    sector: str = ""


@dataclass
class EntryDecision:
    approved: bool
    size_pct: float = 0.0
    qty: int = 0
    reasons: list[str] = field(default_factory=list)


def base_size_pct(score: int, cond: Conditions) -> float | None:
    if score < cond.min_score:
        return None
    if score < 75:
        return 4.0
    if score < 85:
        return 6.0
    return 8.0


def trust_multiplier(trust: float) -> float:
    return 0.6 + 0.7 * max(0.0, min(1.0, trust))


def daily_pnl_pct(book: Book) -> float:
    if book.day_start_equity <= 0:
        return 0.0
    return round((book.equity / book.day_start_equity - 1) * 100, 6)  # round: exactly -3.00% must trigger


def total_pnl_pct(book: Book) -> float:
    if book.pilot_start_equity <= 0:
        return 0.0
    return round((book.equity / book.pilot_start_equity - 1) * 100, 6)


REGULAR_CLOSE_ET = "16:00"
EARLY_CLOSE_SWEEP_MIN = 30     # sweep this long before the day's close (15:30 on a normal day)
EARLY_CLOSE_ENTRY_MIN = 60     # no new entries in the last hour of a shortened session


def _shift(hm: str, minutes: int) -> str:
    t = hhmm(hm)
    m = max(0, t.hour * 60 + t.minute + minutes)
    return f"{m // 60:02d}:{m % 60:02d}"


def _earlier(a: str, b: str) -> str:
    return a if hhmm(a) <= hhmm(b) else b


def sweep_time(cond: Conditions, close_et: str | None = None) -> str:
    """Exit sweep for a session: the committee's time, pulled earlier on an early-close day (e.g. 12:30 for 13:00)."""
    return _earlier(cond.exit_sweep_et, _shift(close_et or REGULAR_CLOSE_ET, -EARLY_CLOSE_SWEEP_MIN))


def entry_cutoff(cond: Conditions, is_last_day: bool, close_et: str | None = None) -> str:
    cutoff = cond.last_day_entry_cutoff_et if is_last_day else cond.entry_cutoff_et
    if close_et and hhmm(close_et) < hhmm(REGULAR_CLOSE_ET):
        cutoff = _earlier(cutoff, _shift(close_et, -EARLY_CLOSE_ENTRY_MIN))
    return cutoff


def in_entry_window(now: datetime, cond: Conditions, is_last_day: bool, close_et: str | None = None) -> bool:
    t = now.astimezone(ET).time()
    cutoff = entry_cutoff(cond, is_last_day, close_et)
    return hhmm(cond.entry_start_et) <= t < hhmm(cutoff)  # cutoff itself is closed (13:00:00 Friday = no)


def check_entry(p: Proposal, book: Book, cond: Conditions, now: datetime,
                is_last_day: bool = False, macro_day: bool = False, close_et: str | None = None) -> EntryDecision:
    reasons: list[str] = []
    if cond.paused:
        reasons.append("pilot paused by instruction")
    if not in_entry_window(now, cond, is_last_day, close_et):
        reasons.append("outside the entry window")
    if book.halted_today or daily_pnl_pct(book) <= -cond.daily_loss_halt_pct:
        reasons.append(f"daily loss halt ({daily_pnl_pct(book):.2f}% today)")
    if book.kill_latched or total_pnl_pct(book) <= -cond.total_loss_flatten_pct:
        reasons.append(f"pilot loss kill switch ({total_pnl_pct(book):.2f}% since start)")
    if p.ticker.upper() in {t.upper() for t in cond.blocked_tickers}:
        reasons.append(f"{p.ticker} is blocked by instruction")
    if p.sector and p.sector.lower() in {s.lower() for s in cond.blocked_sectors}:
        reasons.append(f"sector {p.sector} is blocked by instruction")
    if p.event_type in FORBIDDEN_EVENT_TYPES or p.event_type not in cond.allowed_event_types:
        reasons.append(f"event type '{p.event_type}' is not allowed")
    base = base_size_pct(p.score_total, cond)
    if base is None:
        reasons.append(f"score {p.score_total} below minimum {cond.min_score}")
    if p.price < cond.min_price:
        reasons.append(f"price ${p.price:.2f} below ${cond.min_price:.2f}")
    if p.avg_dollar_volume < cond.min_avg_dollar_volume:
        reasons.append(f"avg dollar volume ${p.avg_dollar_volume/1e6:.1f}M below ${cond.min_avg_dollar_volume/1e6:.0f}M")
    if p.move_pct > cond.max_move_pct:
        reasons.append(f"already up {p.move_pct:.1f}% (priced in; max {cond.max_move_pct}%)")
    if p.move_pct < cond.min_move_pct:
        reasons.append(f"down {p.move_pct:.1f}% despite the news (market disagrees)")
    if p.ticker in book.positions or p.ticker in book.pending_symbols:
        reasons.append(f"already holding or buying {p.ticker}")
    if len(book.positions) + len(book.pending_symbols - set(book.positions)) >= cond.max_open_positions:
        reasons.append(f"max open positions ({cond.max_open_positions}) reached")
    if book.trades_today >= cond.max_new_trades_per_day:
        reasons.append(f"max new trades per day ({cond.max_new_trades_per_day}) reached")
    if book.equity <= 0 or p.price <= 0:
        reasons.append("invalid equity or price")
    if book.ledger_mismatch:
        reasons.append("broker and ledger disagree (reconciliation mismatch)")
    if reasons:
        return EntryDecision(False, reasons=reasons)

    size = base * trust_multiplier(p.trust) * cond.size_multiplier * (0.5 if macro_day else 1.0)
    size = min(size, cond.max_entry_pct, cond.max_position_pct - 0.5)
    qty = math.floor(book.equity * size / 100 / p.price)

    cash_floor = book.equity * cond.min_cash_pct / 100
    available = book.cash - book.pending_buy_notional - cash_floor
    if qty * p.price > available:
        qty = math.floor(max(available, 0) / p.price)
    # absolute cap re-check (belt and braces)
    while qty > 0 and qty * p.price > book.equity * cond.max_position_pct / 100:
        qty -= 1
    if qty < 1:
        return EntryDecision(False, reasons=["not enough cash above the cash floor"])
    return EntryDecision(True, size_pct=round(qty * p.price / book.equity * 100, 2), qty=qty)


def bracket_prices(limit_px: float, cond: Conditions) -> tuple[float, float]:
    stop = round(limit_px * (1 - cond.stop_loss_pct / 100), 2)
    target = round(limit_px * (1 + cond.take_profit_pct / 100), 2)
    return stop, target


# ---------------- exits ----------------

@dataclass
class OpenTrade:
    trade_id: str
    symbol: str
    entry_date: date
    deadline: date
    market_value: float | None = None
    qty: int = 0
    stop_px: float | None = None
    target_px: float | None = None


def effective_deadline(t: OpenTrade, cond: Conditions, sessions: list[date], pilot_end: date) -> date:
    by_rule = nth_session(sessions, t.entry_date, cond.max_hold_sessions)
    return min(t.deadline, by_rule, pilot_end)


def exit_actions(open_trades: list[OpenTrade], book: Book, cond: Conditions, now: datetime,
                 sessions: list[date], pilot_end: date,
                 closes: dict[date, str] | None = None) -> list[tuple[str, str]]:
    """Which tracked positions must be sold now, and why. closes: session -> close time (early closes)."""
    now = now.astimezone(ET)
    out: list[tuple[str, str]] = []
    kill = book.kill_latched or total_pnl_pct(book) <= -cond.total_loss_flatten_pct
    for t in open_trades:
        dl = effective_deadline(t, cond, sessions, pilot_end)
        sweep_at = at_et(dl, sweep_time(cond, (closes or {}).get(dl)))
        if cond.flatten_now:
            out.append((t.trade_id, "flatten_instruction"))
        elif kill:
            out.append((t.trade_id, "kill_switch"))
        elif now >= sweep_at or now.date() > dl:
            out.append((t.trade_id, "pilot_end" if dl == pilot_end and t.deadline > pilot_end else "time_limit"))
        elif t.market_value is not None and book.equity > 0 and \
                round(t.market_value / book.equity * 100, 6) >= round(cond.max_position_pct - 0.2, 6):
            out.append((t.trade_id, "cap_guard"))
        elif t.market_value is not None and t.qty > 0 and t.stop_px and t.market_value / t.qty <= t.stop_px:
            out.append((t.trade_id, "stop_loss"))      # software backstop if the broker's stop leg is missing
        elif t.market_value is not None and t.qty > 0 and t.target_px and t.market_value / t.qty >= t.target_px:
            out.append((t.trade_id, "take_profit"))    # (e.g. partial fill left the bracket legs unattached)
    return out


def untracked_symbols(positions: dict[str, float], tracked: set[str]) -> list[str]:
    return sorted(s for s in positions if s not in tracked)


def breaches(book: Book, cond: Conditions) -> list[str]:
    """Hard-rule violations visible in the live book (should always be empty)."""
    out = []
    if book.cash < 0:
        out.append(f"cash is negative (${book.cash:,.2f})")
    for s, mv in book.positions.items():
        if mv < 0:
            out.append(f"short position in {s}")
        elif book.equity > 0 and mv > book.equity * cond.max_position_pct / 100:
            out.append(f"{s} is {mv / book.equity * 100:.2f}% of the portfolio (cap {cond.max_position_pct}%)")
    return out


# ---------------- ledger reconciliation ----------------

LEDGER_TOLERANCE_USD = 5.0  # covers cent rounding of fills and P&L; any real fee or stray trade is far larger


def ledger_discrepancies(broker_cash: float, broker_qty: dict[str, float], start_equity: float, realised_pnl: float,
                         open_lots: dict[str, tuple[float, float]], in_flight: set[str],
                         tol_usd: float = LEDGER_TOLERANCE_USD) -> tuple[list[str], float]:
    """Compare what the broker holds with what our own trade records imply. Pure function.

    open_lots: symbol -> (qty, average entry price) for trades we believe are open.
    in_flight: symbols with an order still working (entry being filled or exit being sold); their share
    counts can legitimately differ for a moment, so they are skipped, and so is the cash check.
    Returns (issues, ledger_cash). Ledger cash = starting equity + realised P&L - cost of open lots.
    """
    issues = []
    for sym in sorted(set(broker_qty) | set(open_lots)):
        if sym in in_flight:
            continue
        b, ledger = float(broker_qty.get(sym, 0.0)), float(open_lots.get(sym, (0.0, 0.0))[0])
        if abs(b - ledger) > 1e-6:
            issues.append(f"{sym}: broker holds {b:g} shares, ledger says {ledger:g}")
    ledger_cash = start_equity + realised_pnl - sum(q * px for q, px in open_lots.values())
    if not in_flight and abs(broker_cash - ledger_cash) > tol_usd:
        issues.append(f"cash: broker ${broker_cash:,.2f} vs ledger ${ledger_cash:,.2f} "
                      f"(difference ${broker_cash - ledger_cash:+,.2f})")
    return issues, ledger_cash
