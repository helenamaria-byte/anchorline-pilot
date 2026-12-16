"""Execution: place approved entries, reconcile with the broker, enforce exits and guards.

Asymmetry rule: entries fail CLOSED (any doubt -> no trade); exits fail OPEN (keep trying to sell).
"""
from __future__ import annotations

import time
from datetime import date, timedelta

from sqlalchemy import select

from . import conditions as cmod
from . import db, learning, mailer
from .alpaca import Alpaca, AlpacaError
from .news import MAX_AGE_HOURS
from .risk import (Book, OpenTrade, Proposal, bracket_prices, breaches, check_entry, daily_pnl_pct, exit_actions,
                   in_entry_window, ledger_discrepancies, sweep_time, total_pnl_pct, untracked_symbols)
from .settings import settings
from .timeutil import ET, at_et, et_day_start_utc_iso, iso, now_et, now_utc, nth_session, parse_iso, weekday_sessions

OUTAGE_LOOKBACK_DAYS = 14  # a position with no buy fill in this window is past any holding limit

ENTRY_TTL_MIN = 20          # cancel an unfilled entry after this long (no chasing)
PROPOSAL_TTL_HOURS = 20     # a proposal not executed by then expires
ACTIVE = ("submitting", "submitted", "open", "exiting")
DUPLICATE_WINDOW_HOURS = 24  # one entry per company per 24h: five copies of one story are one event
KILL_KEY = "kill_switch"
RECON_KEY = "recon:last"
QUOTE_MAX_AGE_MIN = 15       # an entry needs a trade print this fresh; otherwise it waits (never the news-time price)
EXIT_ALERT_AFTER = 3         # failed exit attempts on one trade before the committee is emailed
OUTAGE_TAG = "outage-"       # client_order_id prefix of sells placed while the database was down
_OUTAGE_REASONS = {r.replace("_", ""): r for r in
                   ("flatten_instruction", "kill_switch", "cap_guard", "time_limit", "pilot_end")}


def halt_key(d: date) -> str:
    return f"daily_halt:{d.isoformat()}"


def assert_paper_account(acct: dict) -> None:
    """Second fence after the paper-URL check: Alpaca paper account numbers start with 'PA'."""
    if not str(acct.get("account_number") or "").upper().startswith("PA"):
        raise RuntimeError("Refusing to trade: the broker account is not a paper account")


def sessions_around(alp: Alpaca, d: date) -> list[date]:
    cached = db.kv_get(f"sessions:{d.isoformat()}")
    if cached:
        return [date.fromisoformat(x) for x in cached]
    try:
        s = alp.calendar(d - timedelta(days=10), d + timedelta(days=20))
    except Exception:
        s = weekday_sessions(d - timedelta(days=10), d + timedelta(days=20))
    db.kv_set(f"sessions:{d.isoformat()}", [x.isoformat() for x in s])
    return s


def session_closes(alp: Alpaca, d: date) -> dict[date, str]:
    """Session -> close time 'HH:MM' ET around d, so early-close days (13:00) move the sweep and the entry cutoff.
    Empty on any error: the committee's normal times apply."""
    key = f"closes:{d.isoformat()}"
    cached = db.kv_get(key)
    if cached:
        return {date.fromisoformat(k): v for k, v in cached.items()}
    try:
        closes = alp.calendar_closes(d - timedelta(days=10), d + timedelta(days=20))
    except Exception:
        return {}
    db.kv_set(key, {k.isoformat(): v for k, v in closes.items()})
    return closes


def build_book(alp: Alpaca) -> Book:
    acct = alp.account()
    assert_paper_account(acct)
    positions = {p["symbol"]: float(p["market_value"]) for p in alp.positions()}
    pending, pend_syms = 0.0, set()
    for o in alp.orders(status="open"):
        if o.get("side") == "buy" and o.get("limit_price"):
            remaining = float(o["qty"] or 0) - float(o.get("filled_qty") or 0)
            pending += remaining * float(o["limit_price"])
            pend_syms.add(o["symbol"])
    today_start = et_day_start_utc_iso(now_et().date())
    trades_today = len(db.rows(select(db.trades.c.id).where(db.trades.c.submitted_at >= today_start)
                               .where(db.trades.c.status.in_(ACTIVE + ("closed",)))))
    return Book(equity=float(acct["equity"]), cash=float(acct["cash"]), positions=positions,
                pending_buy_notional=pending, pending_symbols=pend_syms,
                day_start_equity=float(acct.get("last_equity") or acct["equity"]),
                pilot_start_equity=settings().pilot_start_equity, trades_today=trades_today,
                halted_today=bool(db.kv_get(halt_key(now_et().date()))), kill_latched=bool(db.kv_get(KILL_KEY)),
                ledger_mismatch=bool((db.kv_get(RECON_KEY) or {}).get("confirmed")))


def pilot_active(d: date) -> bool:
    s = settings()
    return s.pilot_start <= d <= s.pilot_end


# ---------------- entries ----------------

def enter_pending(alp: Alpaca) -> dict:
    stats = {"submitted": 0, "rejected": 0, "expired": 0}
    s = settings()
    now = now_et()
    if not s.trading_enabled or not pilot_active(now.date()):
        return stats
    cutoff = iso(now_utc() - timedelta(hours=PROPOSAL_TTL_HOURS))
    for p in db.rows(select(db.trades).where(db.trades.c.status == "proposed").where(db.trades.c.created_at < cutoff)):
        db.update_trade(p["id"], status="expired", reject_reason="proposal not executed within 20h")
        stats["expired"] += 1
    proposals = db.rows(select(db.trades).where(db.trades.c.status == "proposed")
                        .order_by(db.trades.c.score_total.desc()))
    if not proposals:
        return stats
    version, cond = cmod.current()
    close_today = session_closes(alp, now.date()).get(now.date())
    for p in proposals:
        # atomic claim
        if db.run(db.trades.update().where(db.trades.c.id == p["id"]).where(db.trades.c.status == "proposed")
                  .values(status="submitting", updated_at=iso(now_utc()))) != 1:
            continue
        sent = False
        try:
            # 0. an earlier attempt may have reached the broker even though we never heard back (timeout):
            #    adopt that order instead of risk-checking again (our own order would block the check)
            existing = alp.order_by_client_id(p["id"])
            if existing:
                _adopt(p, existing, version)
                stats["submitted"] += 1
                continue
            pub = parse_iso(p["published_at"]) if p["published_at"] else None
            if pub is None or now_utc() - pub > timedelta(hours=MAX_AGE_HOURS):
                db.update_trade(p["id"], status="expired", stage="risk",
                                reject_reason=f"news older than {MAX_AGE_HOURS}h when it could be executed")
                stats["expired"] += 1
                continue
            since = iso(now_utc() - timedelta(hours=DUPLICATE_WINDOW_HOURS))
            dup = db.one(select(db.trades.c.id).where(db.trades.c.ticker == p["ticker"]).where(db.trades.c.id != p["id"])
                         .where(db.trades.c.status.in_(ACTIVE + ("closed",))).where(db.trades.c.submitted_at >= since))
            if dup:
                db.update_trade(p["id"], status="rejected", stage="risk", conditions_version=version,
                                reject_reason=f"{p['ticker']} already traded in the last {DUPLICATE_WINDOW_HOURS}h "
                                              f"({dup['id']}): same event or duplicate story")
                stats["rejected"] += 1
                continue
            book = build_book(alp)
            snap = alp.snapshots([p["ticker"]]).get(p["ticker"]) or {}
            trade = snap.get("latestTrade") or {}
            traded_at = parse_iso(trade.get("t")) if trade.get("t") else None
            if not trade.get("p"):
                stale = "no live quote"
            elif traded_at and now_utc() - traded_at > timedelta(minutes=QUOTE_MAX_AGE_MIN):
                stale = f"last trade print is {int((now_utc() - traded_at).total_seconds() // 60)} min old"
            else:
                stale = None
            if stale:
                # never price a limit order off the news-time reference: wait for a live print (expires after 20h)
                db.update_trade(p["id"], status="proposed", reject_reason=f"waiting: {stale} for {p['ticker']}")
                continue
            last = trade["p"]
            ask = (snap.get("latestQuote") or {}).get("ap") or 0
            ref = max(float(last), float(ask or 0)) if ask and float(ask) < float(last) * 1.02 else float(last)
            limit_px = round(ref * 1.003, 2)
            prev_close = p["ref_price"] / (1 + (p["move_pct"] or 0) / 100) if p["ref_price"] else limit_px
            move_now = (float(last) / prev_close - 1) * 100 if prev_close else 0.0
            prop = Proposal(ticker=p["ticker"], score_total=p["score_total"] or 0, trust=p["trust_at_entry"] or 0.5,
                            price=limit_px, avg_dollar_volume=p["avg_dollar_volume"] or 0, move_pct=move_now,
                            event_type=p["event_type"] or "", sector=p["sector"] or "")
            dec = check_entry(prop, book, cond, now, is_last_day=(now.date() == s.pilot_end), close_et=close_today)
            if not dec.approved:
                waitable = ("outside the entry window", "max open positions", "cash floor", "daily loss halt",
                            "paused", "already holding or buying", "reconciliation mismatch")
                if all(any(w in r for w in waitable) for r in dec.reasons):
                    # temporary condition: keep the proposal alive (it expires after 20h)
                    db.update_trade(p["id"], status="proposed", reject_reason="waiting: " + "; ".join(dec.reasons))
                    continue
                db.update_trade(p["id"], status="rejected", stage="risk", reject_reason="; ".join(dec.reasons),
                                conditions_version=version)
                stats["rejected"] += 1
                continue
            stop_px, target_px = bracket_prices(limit_px, cond)
            # the checks above took broker round-trips: re-check the clock so a 12:59:59 decision
            # cannot reach Alpaca after the 13:00 cutoff
            if not in_entry_window(now_et(), cond, is_last_day=(now.date() == s.pilot_end), close_et=close_today):
                db.update_trade(p["id"], status="proposed", reject_reason="waiting: outside the entry window")
                continue
            sent = True  # from here on the broker may have the order even if the call fails
            order = alp.submit_bracket_buy(p["ticker"], dec.qty, limit_px, stop_px, target_px, p["id"])
            db.update_trade(p["id"], status="submitted", entry_order_id=order["id"], qty=dec.qty, size_pct=dec.size_pct,
                            limit_px=limit_px, stop_px=stop_px, target_px=target_px, submitted_at=iso(now_utc()),
                            conditions_version=version)
            stats["submitted"] += 1
        except AlpacaError as e:
            if 400 <= e.status < 500:
                db.update_trade(p["id"], status="rejected", stage="broker", reject_reason=f"broker refused: {e.body[:200]}")
                stats["rejected"] += 1
            else:
                _unclaim(p["id"], sent, e)
        except Exception as e:
            _unclaim(p["id"], sent, e)
    return stats


def _unclaim(trade_id: str, sent: bool, e: Exception) -> None:
    """Transient failure. If the order may have reached the broker, stay 'submitting' (tracked, so the position
    is never mistaken for a stray one); reconcile adopts the order or, after 3 minutes without one, re-queues it."""
    db.update_trade(trade_id, status="submitting" if sent else "proposed")
    db.log_event("warn", "entry_retry", f"{trade_id}: {'outcome unknown, will reconcile' if sent else 'retry'}: {e}")


def _adopt(p: dict, o: dict, version: int) -> None:
    legs = {leg.get("type"): leg for leg in (o.get("legs") or [])}
    db.update_trade(p["id"], status="submitted", entry_order_id=o["id"], qty=int(float(o.get("qty") or 0)),
                    limit_px=float(o.get("limit_price") or 0) or None,
                    stop_px=float((legs.get("stop") or {}).get("stop_price") or 0) or None,
                    target_px=float((legs.get("limit") or {}).get("limit_price") or 0) or None,
                    submitted_at=p.get("submitted_at") or iso(now_utc()), conditions_version=version)
    db.log_event("warn", "entry_adopted", f"{p['id']}: broker already had order {o['id']}; adopted, not resubmitted")


# ---------------- reconciliation ----------------

def _spy_return(alp: Alpaca, start_iso: str, end_iso: str) -> float | None:
    try:
        start, end = parse_iso(start_iso), parse_iso(end_iso)
        bars = alp.intraday_bars("SPY", start - timedelta(minutes=10), end + timedelta(minutes=1))
        if not bars:
            return None
        before = [b for b in bars if parse_iso(b["t"]) <= start] or bars[:1]
        after = [b for b in bars if parse_iso(b["t"]) <= end] or bars[-1:]
        return (after[-1]["c"] / before[-1]["c"] - 1) * 100
    except Exception:
        return None


def _exit_fill(alp: Alpaca, t: dict) -> tuple[float, str, str] | None:
    """(price, filled_at, reason) for the sell that closed this trade."""
    try:
        parent = alp.order(t["entry_order_id"], nested=True)
        for leg in parent.get("legs") or []:
            if leg.get("status") == "filled" and leg.get("side") == "sell":
                reason = "take_profit" if leg.get("type") == "limit" else "stop_loss"
                return float(leg["filled_avg_price"]), leg["filled_at"], reason
    except AlpacaError:
        pass
    sells = [o for o in alp.orders(status="closed", symbols=[t["ticker"]], after=t["entry_filled_at"])
             if o.get("side") == "sell" and o.get("status") == "filled"]
    if sells:
        o = max(sells, key=lambda x: x.get("filled_at") or "")
        cid = str(o.get("client_order_id") or "")
        if cid.startswith(OUTAGE_TAG):  # sold by the broker-only fallback: outage-<reason>-<symbol>-<stamp>
            tag = cid[len(OUTAGE_TAG):].split("-")[0]
            return float(o["filled_avg_price"]), o["filled_at"], _OUTAGE_REASONS.get(tag, "closed")
        return float(o["filled_avg_price"]), o["filled_at"], t.get("exit_reason") or "closed"
    return None


def reconcile(alp: Alpaca) -> dict:
    stats = {"filled": 0, "unfilled": 0, "closed": 0}
    s = settings()
    _, cond = cmod.current()
    positions = {p["symbol"]: p for p in alp.positions()}
    for t in db.rows(select(db.trades).where(db.trades.c.status.in_(("submitting", "submitted")))):
        o = alp.order_by_client_id(t["id"])
        if o is None:
            age = (now_utc() - (parse_iso(t["updated_at"]) or now_utc())).total_seconds()
            if t["status"] == "submitting" and age > 180:
                db.update_trade(t["id"], status="proposed")  # submission never reached the broker
            continue
        if t["status"] == "submitting":  # the broker has it although we never recorded the submit
            _adopt(t, o, t["conditions_version"] or 0)
            t = {**t, "submitted_at": t["submitted_at"] or iso(now_utc())}
        filled = float(o.get("filled_qty") or 0)
        if o["status"] == "filled" or (filled > 0 and o["status"] in ("canceled", "expired")):
            entry_at = parse_iso(o["filled_at"]) or now_utc()
            entry_day = entry_at.astimezone(ET).date()
            sess = sessions_around(alp, entry_day)
            deadline = min(nth_session(sess, entry_day, cond.max_hold_sessions), s.pilot_end)
            db.update_trade(t["id"], status="open", entry_order_id=o["id"], qty=int(filled),
                            entry_fill_px=float(o["filled_avg_price"]), entry_filled_at=iso(entry_at),
                            exit_deadline=deadline.isoformat())
            stats["filled"] += 1
            if o["status"] != "filled":
                _protect_partial(alp, t, o, int(filled))
        elif o["status"] in ("canceled", "expired", "rejected"):
            db.update_trade(t["id"], status="unfilled", reject_reason=f"entry order {o['status']} without a fill")
            stats["unfilled"] += 1
        elif t["submitted_at"] and (now_utc() - parse_iso(t["submitted_at"])).total_seconds() > ENTRY_TTL_MIN * 60:
            alp.cancel_order(o["id"])  # don't chase; next reconcile marks it unfilled or open (partial)
    for t in db.rows(select(db.trades).where(db.trades.c.status.in_(("open", "exiting")))):
        if t["ticker"] in positions:
            continue
        ex = _exit_fill(alp, t)
        if ex is None:
            continue
        px, at, reason = ex
        entry = float(t["entry_fill_px"])
        qty = int(t["qty"] or 0)
        ret = (px / entry - 1) * 100
        spy = _spy_return(alp, t["entry_filled_at"], iso(parse_iso(at)))
        abnormal = ret - (spy or 0.0)
        if reason == "kill_switch" and not db.kv_get(KILL_KEY):
            # the kill switch fired while the database was down: latch it now, so no entries resume
            db.kv_set(KILL_KEY, {"at": iso(parse_iso(at)), "total_pct": None, "during_outage": True})
            db.log_event("breach", "kill_switch", f"pilot loss kill switch fired during a database outage "
                         f"({t['ticker']} sold); latched: no new entries for the rest of the pilot")
        db.update_trade(t["id"], status="closed", exit_fill_px=px, exit_filled_at=iso(parse_iso(at)),
                        exit_reason=t["exit_reason"] or reason, pnl_usd=round((px - entry) * qty, 2),
                        ret_pct=round(ret, 3), spy_ret_pct=None if spy is None else round(spy, 3),
                        abnormal_ret_pct=round(abnormal, 3))
        if not t["trust_updated"]:
            key = learning.trust_key(t["source_name"], t["event_type"] or "")
            res, before, after = learning.record_outcome(key, t["id"], abnormal)
            db.update_trade(t["id"], trust_updated=True)
            db.log_event("info", "trust_update", f"{key}: {before:.2f} -> {after:.2f} after {t['ticker']} ({res}, "
                         f"abnormal {abnormal:+.2f}%)")
        stats["closed"] += 1
    stats["ledger_issues"] = check_ledger(alp)
    return stats


def _protect_partial(alp: Alpaca, t: dict, o: dict, filled: int) -> None:
    """A bracket entry that only partly filled was cancelled. Alpaca's stop/target legs were sized for the full
    order and may not work for the shares actually bought, so replace them with our own stop + target (OCO)
    for exactly the filled quantity. If that fails, the software stop/target backstop in exit_actions still
    sells at the same prices on the next tick."""
    if filled < 1 or not t.get("stop_px") or not t.get("target_px"):
        return
    try:
        _cancel_symbol_orders(alp, t["ticker"])
        alp.submit_oco_sell(t["ticker"], filled, float(t["stop_px"]), float(t["target_px"]), f"{t['id']}-oco")
        db.log_event("warn", "partial_fill_protected", f"{t['ticker']}: only {filled} of {o.get('qty')} shares filled; "
                     f"stop ${float(t['stop_px']):.2f} / target ${float(t['target_px']):.2f} re-placed for {filled}")
    except Exception as e:
        db.log_event("warn", "partial_fill_protected", f"{t['ticker']}: could not re-place stop/target for the "
                     f"{filled} filled shares ({e}); the software stop/target check covers it every tick")


def check_ledger(alp: Alpaca) -> int:
    """Broker vs our trade ledger, after every reconcile pass. A mismatch must show up on two consecutive
    checks (so an order filling between two API calls is not an alarm); then it is logged as an error,
    shown on the dashboard, and new entries wait until it clears. Exits are never blocked by it."""
    s = settings()
    acct = alp.account()
    broker_qty = {p["symbol"]: float(p.get("qty") or 0) for p in alp.positions()}
    trades = db.rows(select(db.trades).where(db.trades.c.status.in_(ACTIVE + ("closed",))))
    lots: dict[str, tuple[float, float]] = {}
    for t in trades:
        if t["status"] == "open" and t["entry_fill_px"]:
            q, px = lots.get(t["ticker"], (0.0, 0.0))
            add = float(t["qty"] or 0)
            nq = q + add
            lots[t["ticker"]] = (nq, (q * px + add * float(t["entry_fill_px"])) / nq if nq else 0.0)
    in_flight = {t["ticker"] for t in trades if t["status"] in ("submitting", "submitted", "exiting")}
    realised = sum(float(t["pnl_usd"] or 0) for t in trades if t["status"] == "closed")
    issues, ledger_cash = ledger_discrepancies(float(acct["cash"]), broker_qty, s.pilot_start_equity, realised,
                                               lots, in_flight)
    prev = db.kv_get(RECON_KEY) or {}
    confirmed = bool(issues) and prev.get("issues") == issues
    db.kv_set(RECON_KEY, {"at": iso(now_utc()), "issues": issues, "confirmed": confirmed,
                          "broker_cash": float(acct["cash"]), "ledger_cash": round(ledger_cash, 2),
                          "skipped": sorted(in_flight)})
    if confirmed and db.claim(f"recon:{now_et().date()}:{'|'.join(issues)[:150]}"):
        db.log_event("error", "reconciliation_mismatch", "; ".join(issues) + " - new entries wait until it clears")
    if prev.get("confirmed") and not issues:
        db.log_event("info", "reconciliation_ok", "broker and ledger agree again; entries may resume")
    return len(issues)


# ---------------- exits & guards ----------------

def _cancel_symbol_orders(alp: Alpaca, symbol: str) -> None:
    for o in alp.orders(status="open", symbols=[symbol]):
        alp.cancel_order(o["id"])


def _sell(alp: Alpaca, symbol: str) -> bool:
    """Never raises: a broker outage on one symbol must not stop the other exits. False = retry next tick."""
    try:
        _cancel_symbol_orders(alp, symbol)
    except Exception:
        pass  # close_position below still works; a still-open leg only makes it fail and retry
    for i in range(3):
        try:
            alp.close_position(symbol)
            return True
        except AlpacaError as e:
            if e.status == 404:
                return True  # already flat
            time.sleep(1 + i)  # legs may still be cancelling
        except Exception:
            time.sleep(1 + i)
    return False


def exits_and_guards(alp: Alpaca) -> dict:
    stats = {"exits": 0, "failed": 0, "breaches": 0}
    s = settings()
    now = now_et()
    version, cond = cmod.current()
    book = build_book(alp)
    # 1. breaches (should never happen): record loudly, halt entries
    for b in breaches(book, cond):
        stats["breaches"] += 1
        if db.claim(f"breach:{now.date()}:{b[:80]}"):
            db.log_event("breach", "rule_breach", b)
    if book.cash < 0 and not cond.paused:
        new, _, _ = cmod.apply_diff(cond, {"paused": True}, s.authorized_domain)
        cmod.save(new, None, "Automatic halt: cash went negative", {})
    # latch the loss switches so a bounce, a better-than-marked fill or a restart cannot re-open entries
    if not book.halted_today and daily_pnl_pct(book) <= -cond.daily_loss_halt_pct:
        db.kv_set(halt_key(now.date()), {"at": iso(now_utc()), "daily_pct": daily_pnl_pct(book)})
        db.log_event("breach", "daily_loss_halt", f"daily loss {daily_pnl_pct(book):.2f}%: no new entries today")
        book.halted_today = True
    if not book.kill_latched and total_pnl_pct(book) <= -cond.total_loss_flatten_pct:
        db.kv_set(KILL_KEY, {"at": iso(now_utc()), "total_pct": total_pnl_pct(book)})
        db.log_event("breach", "kill_switch", f"pilot loss {total_pnl_pct(book):.2f}%: selling everything, "
                     "no new entries for the rest of the pilot")
        book.kill_latched = True
    # 2. exits
    open_trades = db.rows(select(db.trades).where(db.trades.c.status.in_(("open", "exiting"))))
    sess = sessions_around(alp, now.date())
    closes = session_closes(alp, now.date())
    ots = [OpenTrade(t["id"], t["ticker"], parse_iso(t["entry_filled_at"]).astimezone(ET).date(),
                     date.fromisoformat(t["exit_deadline"]), book.positions.get(t["ticker"]),
                     qty=int(t["qty"] or 0), stop_px=t["stop_px"], target_px=t["target_px"])
           for t in open_trades if t["ticker"] in book.positions]
    actions = dict(exit_actions(ots, book, cond, now, sess, s.pilot_end, closes))
    for t in open_trades:
        if t["ticker"] not in book.positions:
            continue
        reason = actions.get(t["id"]) or (t["exit_reason"] if t["status"] == "exiting" else None)
        if not reason:
            continue
        if t["status"] != "exiting":
            db.update_trade(t["id"], status="exiting", exit_reason=reason)
        fail_key = f"exit_fail:{t['id']}"
        if _sell(alp, t["ticker"]):
            stats["exits"] += 1
            if db.kv_get(fail_key):
                db.kv_set(fail_key, 0)
        else:
            stats["failed"] += 1
            n = int(db.kv_get(fail_key, 0) or 0) + 1
            db.kv_set(fail_key, n)
            db.log_event("error", "exit_failed", f"could not close {t['ticker']} ({reason}); still held, will retry")
            if n >= EXIT_ALERT_AFTER and db.claim(f"exit_alert:{t['id']}:{now.date()}"):
                _alert_exit_failed(t, reason, n)
    # 3. positions the system does not recognise are closed (safety)
    tracked = {t["ticker"] for t in db.rows(select(db.trades.c.ticker).where(db.trades.c.status.in_(ACTIVE)))}
    for sym in untracked_symbols(book.positions, tracked):
        if db.claim(f"untracked:{now.date()}:{sym}"):
            db.log_event("warn", "untracked_position", f"closing {sym}: no trade record behind it")
        _sell(alp, sym)
    # 4. one-shot flatten instruction is consumed once everything is flat
    if cond.flatten_now and not book.positions:
        new, _, _ = cmod.apply_diff(cond, {"flatten_now": False}, s.authorized_domain)
        cmod.save(new, None, "Flatten instruction completed: all positions sold", {})
    return stats


def _alert_exit_failed(t: dict, reason: str, attempts: int) -> None:
    """Email the committee once a day per trade when an exit keeps failing. Never raises."""
    s = settings()
    if not s.mail_address or not s.mail_password:
        return
    _, cond = cmod.current()
    to = list(dict.fromkeys(s.report_to + list(cond.extra_report_recipients)))
    dash = f"\n\nDetail: {s.public_url}/risk" if s.public_url else ""
    try:
        mailer.send(to, f"[Anchorline] Exit failing: {t['ticker']} still held",
                    f"The pilot has tried {attempts} times to sell {t['ticker']} ({reason}) and the broker has not "
                    f"accepted the sale. It is still held and the system keeps retrying every 2 minutes; the stop-loss "
                    f"order at the broker remains in place.\n\nNo action is needed unless this continues past the "
                    f"close. You can close the position in the Alpaca paper dashboard if you prefer.{dash}"
                    "\n\n— Anchorline news-driven pilot (paper account, automated)")
        db.log_event("warn", "exit_alert_sent", f"committee emailed: {t['ticker']} exit failed {attempts} times")
    except Exception as e:
        db.log_event("error", "exit_alert_failed", f"could not email the committee about {t['ticker']}: {e}")


def snapshot_eod(alp: Alpaca) -> None:
    d = now_et().date()
    acct = alp.account()
    spy = None
    try:
        snap = alp.snapshots(["SPY"]).get("SPY") or {}
        spy = (snap.get("dailyBar") or {}).get("c") or (snap.get("latestTrade") or {}).get("p")
    except Exception:
        pass
    db.try_insert(db.snapshots, {"day": d.isoformat(), "equity": float(acct["equity"]), "cash": float(acct["cash"]),
                                 "spy_close": spy, "created_at": iso(now_utc())})


def spy_baseline(alp: Alpaca) -> float | None:
    """SPY close on the session before the pilot starts (benchmark reference)."""
    cached = db.kv_get("spy_baseline")
    if cached:
        return float(cached)
    try:
        bars = alp.daily_bars("SPY", days=15)
        start = settings().pilot_start.isoformat()
        before = [b for b in bars if b["t"][:10] < start]
        if before and now_et().date() >= settings().pilot_start:
            db.kv_set("spy_baseline", before[-1]["c"])
            return float(before[-1]["c"])
    except Exception:
        return None
    return None


# ---------------- database outage: broker-only exits ----------------

def _broker_entry_date(alp: Alpaca, symbol: str, now) -> date | None:
    """ET date of the latest filled buy for this symbol, from the broker's own order history.
    Raises on an API error (caller retries next tick); None = no buy within the lookback window."""
    after = iso(now_utc() - timedelta(days=OUTAGE_LOOKBACK_DAYS))
    fills = [o for o in alp.orders(status="closed", symbols=[symbol], after=after)
             if o.get("side") == "buy" and float(o.get("filled_qty") or 0) > 0 and o.get("filled_at")]
    if not fills:
        return None
    return parse_iso(max(fills, key=lambda o: o["filled_at"])["filled_at"]).astimezone(ET).date()


def exits_without_db(alp: Alpaca) -> dict:
    """Exits when the database is unreachable. Uses only the broker and the environment settings, never Neon.

    Enforces the committee's exit rules from broker data alone: total kill switch (equity vs pilot start),
    holding deadline (sessions from the broker calendar, counted from the broker's buy fill), pilot end and
    the per-stock cap. Stop-loss and take-profit stay with the bracket legs at the broker. No entries.
    Limits are the stricter of the committee defaults and the last conditions seen (outage_conditions).
    """
    s = settings()
    now = now_et()
    cond = cmod.outage_conditions()
    acct = alp.account()
    assert_paper_account(acct)
    equity = float(acct["equity"])
    positions = {p["symbol"]: float(p["market_value"]) for p in alp.positions()}
    stats: dict = {"mode": "broker_only", "exits": 0, "failed": 0, "skipped": 0, "sold": []}
    if not positions:
        return stats
    kill = s.pilot_start_equity > 0 and round((equity / s.pilot_start_equity - 1) * 100, 6) <= -cond.total_loss_flatten_pct
    try:
        sess = alp.calendar(now.date() - timedelta(days=OUTAGE_LOOKBACK_DAYS), now.date() + timedelta(days=20))
    except Exception:
        sess = weekday_sessions(now.date() - timedelta(days=OUTAGE_LOOKBACK_DAYS), now.date() + timedelta(days=20))
    try:
        closes = alp.calendar_closes(now.date(), now.date() + timedelta(days=20))
    except Exception:
        closes = {}
    qty = {p["symbol"]: float(p.get("qty") or 0) for p in alp.positions()}
    for sym, mv in sorted(positions.items()):
        reason = None
        if cond.flatten_now:
            reason = "flatten_instruction"
        elif kill:
            reason = "kill_switch"
        elif equity > 0 and round(mv / equity * 100, 6) >= round(cond.max_position_pct - 0.2, 6):
            reason = "cap_guard"
        else:
            try:
                entry = _broker_entry_date(alp, sym, now)
            except Exception:
                stats["skipped"] += 1  # can't tell how long it has been held: try again next tick
                continue
            if entry is None:
                reason = "time_limit"  # no buy fill in 14 days: older than any allowed hold
            else:
                dl = min(nth_session(sess, entry, cond.max_hold_sessions), s.pilot_end)
                if now >= at_et(dl, sweep_time(cond, closes.get(dl))) or now.date() > dl:
                    reason = "pilot_end" if dl == s.pilot_end else "time_limit"
        if not reason:
            continue
        if _sell_tagged(alp, sym, qty.get(sym, 0.0), f"{OUTAGE_TAG}{reason.replace('_', '')}-{sym}-{now:%m%d%H%M}"):
            stats["exits"] += 1
            stats["sold"].append(f"{sym}:{reason}")
        else:
            stats["failed"] += 1
    if stats["sold"] or stats["failed"]:
        print(f"[anchorline] database unreachable: broker-only exits {stats}", flush=True)
    return stats


def _sell_tagged(alp: Alpaca, symbol: str, qty: float, client_order_id: str) -> bool:
    """Outage sell carrying its reason in the client order id, so that when the database returns, reconcile
    records the right exit reason and latches the kill switch if that is why it sold. Falls back to the plain
    close-position call if the tagged order is refused. Never raises."""
    try:
        _cancel_symbol_orders(alp, symbol)
    except Exception:
        pass
    if qty > 0:
        for i in range(2):
            try:
                alp.submit_market_sell(symbol, qty, client_order_id)
                return True
            except Exception:
                time.sleep(1 + i)  # legs may still be cancelling
    return _sell(alp, symbol)
