"""Read-only view models for the terminal dashboards.

Nothing in this module writes to the database, places orders, or changes conditions. It only reads the
same tables the trading engine writes (and a few read-only Alpaca endpoints) and shapes them for display.
"""
from __future__ import annotations

import json
import time as _time
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from . import db
from .settings import settings
from .timeutil import ET, IST, fmt_et, iso, now_et, now_utc, parse_iso, weekday_sessions

_CACHE: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float, fn):
    hit = _CACHE.get(key)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception as e:  # broker down etc. -> show as unavailable, never crash a page
        val = {"error": str(e)[:200]}
    _CACHE[key] = (_time.time(), val)
    return val


def _alp():
    from .report import _alp as r_alp

    return r_alp()


# ---------------- broker status ----------------

def market_clock() -> dict:
    def get():
        alp = _alp()
        if not alp:
            return {"error": "broker not configured"}
        c = alp.clock()
        return {"is_open": bool(c.get("is_open")), "next_open": c.get("next_open"), "next_close": c.get("next_close")}

    return _cached("clock", 30, get)


def account_flags() -> dict:
    def get():
        alp = _alp()
        if not alp:
            return {"error": "broker not configured"}
        a = alp.account()
        cfg = {}
        try:
            cfg = alp._req("GET", f"{alp.t}/v2/account/configurations")
        except Exception:
            pass
        return {"multiplier": float(a.get("multiplier") or 1), "account_number": a.get("account_number"),
                "status": a.get("status"), "shorting_enabled": a.get("shorting_enabled"),
                "no_shorting": cfg.get("no_shorting"), "initial_margin": float(a.get("initial_margin") or 0),
                "buying_power": float(a.get("buying_power") or 0)}

    return _cached("acct", 60, get)


def heartbeats() -> dict:
    out = {}
    for j in ("fast", "think", "analyse"):
        b = db.kv_get(f"heartbeat:{j}")
        dt = parse_iso(b) if b else None
        out[j] = {"at": dt, "mins": round((now_utc() - dt).total_seconds() / 60, 1) if dt else None}
    return out


def _beat_state(mins: float | None, expect: float) -> str:
    if mins is None:
        return "down"
    if mins <= expect * 2.5:
        return "ok"
    if mins <= expect * 10:
        return "warn"
    return "down"


# ---------------- pilot calendar ----------------

def countdown(cond) -> dict:
    s = settings()
    today = now_utc().astimezone(ET).date()
    sessions = weekday_sessions(s.pilot_start, s.pilot_end)
    left = [d for d in sessions if d > today]
    in_progress = today in sessions
    deadline = datetime.combine(s.pilot_end, datetime.strptime(cond.exit_sweep_et, "%H:%M").time(), ET)
    last_entry = datetime.combine(s.pilot_end, datetime.strptime(cond.last_day_entry_cutoff_et, "%H:%M").time(), ET)
    now = now_utc()
    return {"last_entry": last_entry, "entries_closed": now >= last_entry,
            "last_entry_txt": f"{last_entry:%a %d %b %H:%M} ET ({last_entry.astimezone(IST):%H:%M} IST)",
            "deadline_short": f"{deadline:%a %d %b %H:%M} ET ({deadline.astimezone(IST):%a %H:%M} IST)",
            "entry_window": f"{cond.entry_start_et}–{cond.entry_cutoff_et} ET",
"total": len(sessions), "left_after_today": len(left), "today_is_session": in_progress,
            "session_no": (sessions.index(today) + 1) if in_progress else None,
            "deadline": deadline, "deadline_txt": f"{deadline:%a %d %b %H:%M} ET / {deadline.astimezone(IST):%H:%M} IST",
            "started": today >= s.pilot_start, "ended": today > s.pilot_end}


# ---------------- funnel ----------------

FUNNEL = [
    ("collected", "News collected", "Every article and SEC 8-K filing pulled in"),
    ("screened", "News screened", "Fast AI triage has looked at it"),
    ("relevant", "Relevant events", "Company-specific and fresh (listing not yet checked)"),
    ("analysed", "Opportunities analysed", "US-listing, price and liquidity pre-check run"),
    ("thesis", "Theses generated", "Strong model wrote a buy thesis"),
    ("verified", "Source & quote verified", "Quote found verbatim in the article"),
    ("scored", "Scored 65+", "Passed the committee's score bar"),
    ("approved", "Risk approved", "Deterministic risk engine said yes"),
    ("executed", "Orders filled", "Alpaca paper fill received"),
]


def reached(t: dict) -> int:
    """Index into FUNNEL (3..8) of the furthest stage an idea reached."""
    if t.get("entry_filled_at"):
        return 8
    stage, status = t.get("stage"), t.get("status")
    if stage == "precheck" or (stage == "verify" and not t.get("thesis")):
        return 3
    if stage == "verify":
        return 4
    if stage == "score":
        return 5
    if status == "proposed" or stage == "risk":
        return 6
    return 7  # approved: submitting/submitted/unfilled/broker-refused


def decision(t: dict) -> tuple[str, str]:
    st = t.get("status")
    if t.get("entry_filled_at"):
        return "Executed", "exec"
    if st in ("submitting", "submitted"):
        return "Approved", "ok"
    if st == "proposed":
        return "Pending risk check", "pend"
    return "Rejected", "rej"


def funnel(since: str) -> list[dict]:
    news = defaultdict(int)
    for r in db.rows(select(db.news_items.c.status, func.count().label("n")).where(db.news_items.c.fetched_at >= since)
                     .group_by(db.news_items.c.status)):
        news[r["status"]] = r["n"]
    collected = sum(news.values())
    screened = collected - news["pending_triage"] - news["needs_content"]
    relevant = news["candidate"] + news["claimed"] + news["analysed"]
    trades = db.rows(select(db.trades).where(db.trades.c.created_at >= since))
    counts = [collected, screened, relevant] + [sum(1 for t in trades if reached(t) >= i) for i in range(3, 9)]
    out = []
    for i, (key, label, hint) in enumerate(FUNNEL):
        prev = counts[i - 1] if i else None
        out.append({"key": key, "idx": i, "label": label, "hint": hint, "n": counts[i],
                    "conv": (counts[i] / prev * 100) if prev else None})
    return out


# ---------------- news ----------------

def news(since: str, limit: int = 400) -> list[dict]:
    q = (select(db.news_items.c.id, db.news_items.c.source, db.news_items.c.source_name, db.news_items.c.headline,
                db.news_items.c.summary, db.news_items.c.url, db.news_items.c.symbols, db.news_items.c.published_at,
                db.news_items.c.fetched_at, db.news_items.c.status, db.news_items.c.status_reason,
                db.news_items.c.ticker, db.news_items.c.event_type)
         .where(db.news_items.c.fetched_at >= since).order_by(db.news_items.c.published_at.desc()).limit(limit))
    now = now_utc()
    out = []
    for r in db.rows(q):
        try:
            r["symbols_list"] = json.loads(r["symbols"] or "[]")
        except Exception:
            r["symbols_list"] = []
        pub = parse_iso(r["published_at"])
        r["age_h"] = round((now - pub).total_seconds() / 3600, 1) if pub else None
        r["published_txt"] = fmt_et(pub)
        out.append(r)
    return out


SOURCE_TIER = {"SEC 8-K": ("Primary filing", 3), "businesswire": ("Company wire", 3), "globenewswire": ("Company wire", 3),
               "prnewswire": ("Company wire", 3), "benzinga": ("Newswire", 2)}


def source_tier(name: str | None) -> tuple[str, int]:
    if not name:
        return ("Unknown", 1)
    for k, v in SOURCE_TIER.items():
        if k.lower() in name.lower():
            return v
    return ("Secondary", 1)


# ---------------- jobs, AI, email ----------------

def job_history(limit: int = 300) -> list[dict]:
    rows = db.rows(select(db.job_runs).order_by(db.job_runs.c.id.desc()).limit(limit))
    for r in rows:
        a, b = parse_iso(r["started_at"]), parse_iso(r["finished_at"])
        r["secs"] = round((b - a).total_seconds(), 1) if a and b else None
    return rows


def job_stats(rows: list[dict]) -> dict:
    by = defaultdict(lambda: {"runs": 0, "failed": 0, "secs": []})
    for r in rows:
        j = by[r["job"]]
        j["runs"] += 1
        j["failed"] += 0 if r["ok"] else 1
        if r["secs"] is not None:
            j["secs"].append(r["secs"])
    out = {}
    for k, v in by.items():
        s = sorted(v["secs"])
        out[k] = {"runs": v["runs"], "failed": v["failed"], "avg": sum(s) / len(s) if s else None,
                  "p95": s[int(len(s) * .95) - 1] if len(s) >= 2 else (s[0] if s else None), "max": s[-1] if s else None}
    return out


def llm_stats(since: str) -> dict:
    rows = db.rows(select(db.llm_calls).where(db.llm_calls.c.at >= since).order_by(db.llm_calls.c.id.desc()))
    by_model = defaultdict(lambda: {"calls": 0, "errors": 0, "cost": 0.0, "tin": 0, "tout": 0, "lat": []})
    by_purpose = defaultdict(lambda: {"calls": 0, "cost": 0.0})
    for r in rows:
        m = by_model[r["model"] or "?"]
        m["calls"] += 1
        m["errors"] += 0 if r["ok"] else 1
        m["cost"] += float(r["cost_usd"] or 0)
        m["tin"] += r["tokens_in"] or 0
        m["tout"] += r["tokens_out"] or 0
        if r["latency_s"]:
            m["lat"].append(r["latency_s"])
        p = by_purpose[r["purpose"] or "?"]
        p["calls"] += 1
        p["cost"] += float(r["cost_usd"] or 0)
    for m in by_model.values():
        m["avg_lat"] = sum(m["lat"]) / len(m["lat"]) if m["lat"] else None
        del m["lat"]
    last_ok = next((r for r in rows if r["ok"]), None)
    last_err = next((r for r in rows if not r["ok"]), None)
    return {"calls": len(rows), "errors": sum(1 for r in rows if not r["ok"]),
            "cost": sum(float(r["cost_usd"] or 0) for r in rows), "by_model": dict(by_model),
            "by_purpose": dict(by_purpose), "last_ok": last_ok, "last_err": last_err, "recent": rows[:40]}


def services(g: dict, beats: dict, llm: dict) -> list[dict]:
    clock = market_clock()
    acct_live = g["account"].get("live")
    ev = g["events"]
    last_report = next((e for e in ev if e["kind"] == "report_sent"), None)
    last_report_err = next((e for e in ev if e["kind"] in ("report_failed", "email_error")), None)
    items = [
        {"name": "Think job", "desc": "News, triage, reports · every 3 min",
         "state": _beat_state(beats["think"]["mins"], 3), "at": beats["think"]["at"]},
        {"name": "Fast job", "desc": "Orders, exits, risk · every 2 min",
         "state": _beat_state(beats["fast"]["mins"], 2), "at": beats["fast"]["at"]},
        {"name": "Analyse job", "desc": "Theses, 4 in parallel · every 2 min",
         "state": _beat_state(beats["analyse"]["mins"], 2), "at": beats["analyse"]["at"]},
        {"name": "Alpaca paper", "desc": "Broker and market data",
         "state": "ok" if acct_live and "error" not in clock else "down", "at": g["now"] if acct_live else None},
        {"name": "Gemini", "desc": f"{llm['calls']} calls · {llm['errors']} errors (24 h)",
         "state": "ok" if llm["last_ok"] and (not llm["last_err"] or llm["last_ok"]["id"] > llm["last_err"]["id"]) else ("warn" if llm["last_ok"] else "idle"),
         "at": parse_iso(llm["last_ok"]["at"]) if llm["last_ok"] else None},
        {"name": "Neon database", "desc": "Single source of truth", "state": "ok", "at": g["now"]},
        {"name": "Email (Gmail)", "desc": "Reports and committee inbox",
         "state": "warn" if last_report_err and (not last_report or last_report_err["at"] > last_report["at"]) else "ok",
         "at": parse_iso(last_report["at"]) if last_report else None},
    ]
    return items


# ---------------- risk ----------------

def risk_view(g: dict, flags: dict) -> dict:
    a, cond = g["account"], g["cond"]
    eq = a["equity"] or 0
    weights = [(t["ticker"], t.get("weight_pct") or 0) for t in g["open"]]
    largest = max(weights, key=lambda x: x[1]) if weights else (None, 0.0)
    day_pct = (eq / a["last_equity"] - 1) * 100 if a.get("last_equity") else 0.0
    total_pct = a["pilot_ret_pct"]
    margin = flags.get("multiplier") if isinstance(flags, dict) and "error" not in flags else None
    invested = sum(t.get("market_value") or 0 for t in g["open"])
    breaches = [e for e in g["events"] if e["level"] == "breach"]

    def row(key, label, measure, measure_txt, limit_txt, ok, near=False, explain="", triggered=None, rule=""):
        return {"key": key, "label": label, "measure": measure, "measure_txt": measure_txt, "limit_txt": limit_txt,
                "state": "ok" if ok and not near else ("warn" if ok else "bad"), "explain": explain,
                "triggered": triggered or [], "rule": rule}

    rows = [
        row("max_pos", "Maximum single-stock allocation", largest[1], f"{largest[1]:.1f}%" + (f" ({largest[0]})" if largest[0] else ""),
            f"≤ {cond.max_position_pct:g}%", largest[1] <= cond.max_position_pct, largest[1] > cond.max_position_pct - 1.5,
            "Largest open position's market value ÷ portfolio equity. New entries are capped lower so price moves cannot push a stock past the limit.",
            rule=f"New entries ≤ {cond.max_entry_pct:g}%"),
        row("entry", "Entry allocation", None, "4% · 6% · 8%", "by score & source trust", True, False,
            f"Score {cond.min_score}–74 → 4%, 75–84 → 6%, 85+ → 8%, then × source-trust multiplier (0.8×–1.2×) × size multiplier {cond.size_multiplier:g}, capped at {cond.max_entry_pct:g}%."),
        row("cash", "Cash floor", a["cash_pct"], f"{a['cash_pct']:.1f}%", f"≥ {cond.min_cash_pct:g}%",
            a["cash_pct"] >= cond.min_cash_pct, a["cash_pct"] < cond.min_cash_pct + 5,
            "Cash ÷ equity. An order is refused if it would push cash below the floor."),
        row("score", "Minimum investment score", None, f"{cond.min_score}", f"≥ {cond.min_score} / 100", True, False,
            "Six-part rubric: materiality 25, surprise 20, source 15, mechanism 15, price/volume 15, minus risk penalty."),
        row("stop", "Stop-loss", None, f"−{cond.stop_loss_pct:g}%", "bracket order at broker", True, False,
            "Placed with every entry as a server-side bracket leg at Alpaca, so it works even if our jobs stop."),
        row("target", "Take-profit", None, f"+{cond.take_profit_pct:g}%", "bracket order at broker", True, False,
            "Placed with every entry as the take-profit leg of the bracket."),
        row("hold", "Maximum holding period", None, f"{cond.max_hold_sessions} sessions", "sell by 15:30 ET", True, False,
            f"Held for at most {cond.max_hold_sessions} trading sessions, counting the entry day as session 1 (weekends and holidays don't count); sold at {cond.exit_sweep_et} ET on the last one."),
        row("daily", "Daily kill switch", day_pct, f"{day_pct:+.2f}%", f"halt at −{cond.daily_loss_halt_pct:g}%",
            day_pct > -cond.daily_loss_halt_pct, day_pct < -cond.daily_loss_halt_pct * 0.6,
            "Equity ÷ yesterday's closing equity − 1. At the limit, new entries stop for the day."),
        row("total", "Total kill switch", total_pct, f"{total_pct:+.2f}%", f"flatten at −{cond.total_loss_flatten_pct:g}%",
            total_pct > -cond.total_loss_flatten_pct, total_pct < -cond.total_loss_flatten_pct * 0.6,
            "Equity ÷ pilot starting equity − 1. At the limit, every position is sold and entries stop."),
        row("margin", "No margin", margin, "1× (cash only)" if margin == 1 else (f"{margin:g}×" if margin else "unknown"),
            "1×", margin in (1, None), margin is None,
            "Paper account locked to 1× buying power; orders are also sized from cash, never borrowed money."),
        row("short", "No short selling", None, "disabled" if flags.get("no_shorting") or flags.get("shorting_enabled") is False else "check account",
            "long only", True, False, "Account configuration no_shorting = true, and the engine only ever sends buy-to-open orders."),
        row("window", "Entry window", None, f"{cond.entry_start_et}–{cond.entry_cutoff_et} ET",
            f"last day: no new buys after {cond.last_day_entry_cutoff_et} ET", True, False,
            f"New positions are only opened between {cond.entry_start_et} and {cond.entry_cutoff_et} ET. On the final day "
            f"(Fri {settings().pilot_end:%d %b}) the cutoff is {cond.last_day_entry_cutoff_et} ET, so nothing is bought that "
            f"cannot be held at least briefly before the {cond.exit_sweep_et} ET sell-all."),
    ]
    recon = db.kv_get("recon:last") or {}
    if recon:
        rows.append(row("ledger", "Broker vs ledger", None,
                        "matches" if not recon.get("issues") else f"{len(recon['issues'])} difference(s)",
                        f"checked {_hm_et(recon.get('at'))} ET", not recon.get("confirmed"), bool(recon.get("issues")),
                        "Alpaca's cash and share counts are compared with what our own trade records imply after "
                        "every reconcile. A difference seen twice in a row is logged and new entries wait.",
                        rule="; ".join(recon.get("issues") or [])[:160]))
    kill = "armed"
    if day_pct <= -cond.daily_loss_halt_pct or db.kv_get(f"daily_halt:{now_et().date().isoformat()}"):
        kill = "daily halt active"
    if total_pct <= -cond.total_loss_flatten_pct or db.kv_get("kill_switch"):
        kill = "flatten triggered"
    if cond.paused:
        kill = "paused by committee"
    filters = (f"price ≥ ${cond.min_price:g} · avg volume ≥ ${cond.min_avg_dollar_volume/1e6:g}M/day · "
               f"move since prior close {cond.min_move_pct:g}% to +{cond.max_move_pct:g}% · ≤ {cond.max_open_positions} "
               f"open positions · ≤ {cond.max_new_trades_per_day} new trades/day · one entry per company per 24 h")
    return {"rows": rows, "largest": largest, "day_pct": day_pct, "total_pct": total_pct, "kill": kill,
            "filters": filters, "recon": recon,
            "invested": invested, "exposure_pct": invested / eq * 100 if eq else 0, "margin": margin,
            "breaches": breaches}


# ---------------- committee ----------------

def condition_diffs(history: list[dict]) -> list[dict]:
    """history is newest first; diff each version against the one before it."""
    out = []
    for i, h in enumerate(history):
        cur = json.loads(h["json"] or "{}")
        prev = json.loads(history[i + 1]["json"] or "{}") if i + 1 < len(history) else None
        changes = []
        if prev is not None:
            for k in sorted(set(cur) | set(prev)):
                if cur.get(k) != prev.get(k):
                    changes.append({"key": k, "before": prev.get(k), "after": cur.get(k)})
        out.append({**h, "changes": changes, "is_initial": prev is None})
    return out


# ---------------- narrative ----------------

def briefing(g: dict, fun: list[dict], clock: dict, risk: dict) -> dict:
    p, a = g["pilot"], g["account"]
    f = {x["key"]: x["n"] for x in fun}
    lines = []
    head = []
    if p.get("spy_ret_pct") is not None:
        diff = a["pilot_ret_pct"] - p["spy_ret_pct"]
        head.append(f"Portfolio {a['pilot_ret_pct']:+.2f}% against the S&P 500's {p['spy_ret_pct']:+.2f}% "
                    f"since the pilot began, {'ahead' if diff >= 0 else 'behind'} by {abs(diff):.2f} points.")
    else:
        head.append(f"Portfolio {a['pilot_ret_pct']:+.2f}% since the pilot began.")
    lines.append(f"{f['collected']:,} news items and filings collected; {f['screened']:,} screened, "
                 f"{f['relevant']:,} judged company-specific and relevant.")
    rej = f["analysed"] - f["executed"] - (len(g["submitted"]))
    lines.append(f"{f['analysed']} opportunities evaluated, {f['scored']} cleared the score bar of {g['cond'].min_score}, "
                 f"{f['executed']} filled" + (f", {max(rej, 0)} rejected with reasons." if f["analysed"] else "."))
    if g["open"]:
        lines.append(f"{len(g['open'])} position{'s' if len(g['open']) != 1 else ''} open, "
                     f"{a['cash_pct']:.0f}% of capital in cash.")
    else:
        lines.append("No positions open: capital remains fully in cash.")
    best = max(g["rejected"], key=lambda t: t.get("score_total") or 0) if g["rejected"] else None
    if best and best.get("score_total"):
        lines.append(f"Closest call: {best['ticker']} scored {best['score_total']} ({best.get('reject_reason') or 'rejected'}).")
    attention = []
    if risk["breaches"]:
        attention.append(f"{len(risk['breaches'])} rule breach event(s) recorded — review Risk & Compliance.")
    if risk["kill"] != "armed":
        attention.append(f"Kill switch: {risk['kill']}.")
    errs = [e for e in g["events"] if e["level"] == "error"]
    if errs:
        attention.append(f"{len(errs)} system error event(s) in the last 24 h (latest: {errs[0]['kind']}).")
    if risk.get("recon", {}).get("confirmed"):
        attention.append("Broker and ledger disagree: " + "; ".join(risk["recon"]["issues"])[:200] +
                         ". New entries wait until it clears.")
    if g["cond"].paused:
        attention.append("Trading is paused by committee instruction.")
    status = "All risk controls operational." if not attention else "Needs attention."
    return {"headline": head[0], "lines": lines, "attention": attention, "status": status}


def diary(g: dict) -> list[dict]:
    """Chronological list of the day's decisions (ET day)."""
    today = now_utc().astimezone(ET).date()
    items = []
    for t in g["trades"]:
        for when, kind, txt in ((t.get("created_at"), "idea", None), (t.get("entry_filled_at"), "entry", None),
                                (t.get("exit_filled_at"), "exit", None)):
            dt = parse_iso(when)
            if not dt or dt.astimezone(ET).date() != today:
                continue
            if kind == "idea":
                lab, cls = decision(t)
                txt = (f"{t['ticker']}: {lab.lower()}"
                       + (f" — {t['reject_reason']}" if t.get("reject_reason") else "")
                       + (f" (score {t['score_total']})" if t.get("score_total") else ""))
            elif kind == "entry":
                cls, txt = "exec", f"Bought {t['qty']} {t['ticker']} at ${t['entry_fill_px']:,.2f} ({t.get('size_pct') or 0:.1f}% of portfolio)"
            else:
                cls, txt = ("pos" if (t.get("pnl_usd") or 0) >= 0 else "neg"), \
                    f"Sold {t['ticker']} ({t.get('exit_reason') or 'exit'}): {t.get('ret_pct') or 0:+.2f}%, ${t.get('pnl_usd') or 0:+,.2f}"
            items.append({"at": dt, "cls": cls, "txt": txt, "id": t["id"]})
    for e in g["events"]:
        dt = parse_iso(e["at"])
        if dt and dt.astimezone(ET).date() == today and e["kind"] in ("conditions_changed", "report_sent", "rule_breach"):
            items.append({"at": dt, "cls": "info", "txt": e["message"], "id": None})
    return sorted(items, key=lambda x: x["at"])


def activity(g: dict, news_rows: list[dict], limit: int = 60) -> list[dict]:
    """Live feed: trades, events, emails and notable news, newest first."""
    out = []
    for t in g["trades"]:
        dt = parse_iso(t.get("created_at"))
        if dt and t["created_at"] >= g["since"]:
            lab, cls = decision(t)
            if t.get("stage") == "precheck":
                txt = f"Opportunity rejected at pre-check: {t.get('reject_reason')}"
            elif lab == "Rejected":
                txt = f"Opportunity rejected ({t.get('stage')}): {t.get('reject_reason')}"
            else:
                txt = f"Investment thesis generated — score {t.get('score_total')}, {lab.lower()}"
            out.append({"at": dt, "tag": "AI", "cls": cls, "ticker": t["ticker"], "txt": txt, "id": t["id"]})
        for when, tag, txt, cls in ((t.get("submitted_at"), "ORDER", f"Order sent to Alpaca: {t.get('qty')} sh, limit ${t.get('limit_px') or 0:,.2f}", "ok"),
                                    (t.get("entry_filled_at"), "FILL", "Position entered", "exec"),
                                    (t.get("exit_filled_at"), "EXIT", f"Position exited · {t.get('exit_reason')}", "info")):
            d2 = parse_iso(when)
            if d2 and when >= g["since"]:
                out.append({"at": d2, "tag": tag, "cls": cls, "ticker": t["ticker"], "txt": txt, "id": t["id"]})
    kind_tag = {"report_sent": "MAIL", "conditions_changed": "RULE", "rule_breach": "RISK", "trust_update": "LEARN"}
    for e in g["events"]:
        out.append({"at": parse_iso(e["at"]), "tag": kind_tag.get(e["kind"], e["level"].upper()),
                    "cls": {"error": "rej", "breach": "rej", "warn": "pend"}.get(e["level"], "info"),
                    "ticker": "", "txt": f"{e['kind'].replace('_', ' ')}: {e['message'][:160]}", "id": None})
    for n in news_rows[:120]:
        if n["source"] == "edgar":
            out.append({"at": parse_iso(n["fetched_at"]), "tag": "SEC", "cls": "info", "ticker": n.get("ticker") or "",
                        "txt": f"SEC filing detected: {n['headline'][:120]}", "id": None, "url": n.get("url")})
    for e in g["emails"]:
        dt = parse_iso(e["received_at"])
        if dt and e["received_at"] >= g["since"]:
            out.append({"at": dt, "tag": "EMAIL", "cls": "ok" if e["authenticated"] else "rej", "ticker": "",
                        "txt": f"Committee email {'verified' if e['authenticated'] else 'rejected'}: {e['subject'][:80]}", "id": None})
    out = [x for x in out if x["at"]]
    return sorted(out, key=lambda x: x["at"], reverse=True)[:limit]


def notifications(g: dict, hours: float = 48) -> list[dict]:
    since = iso(now_utc() - timedelta(hours=hours))
    out = []
    for t in g["trades"]:
        if (t.get("entry_filled_at") or "") >= since:
            out.append({"at": parse_iso(t["entry_filled_at"]), "cls": "exec", "title": f"New position · {t['ticker']}",
                        "body": f"{t['qty']} sh at ${t['entry_fill_px']:,.2f}", "id": t["id"]})
        if (t.get("exit_filled_at") or "") >= since:
            out.append({"at": parse_iso(t["exit_filled_at"]), "cls": "info", "title": f"Exit · {t['ticker']}",
                        "body": f"{t.get('exit_reason')} · {t.get('ret_pct') or 0:+.2f}%", "id": t["id"]})
    rows = db.rows(select(db.events).where(db.events.c.at >= since).order_by(db.events.c.at.desc()).limit(200))
    titles = {"rule_breach": "Risk threshold breached", "conditions_changed": "Committee rule change",
              "report_failed": "Report delivery failed", "email_error": "Email processing failed",
              "exit_failed": "Exit order failed", "broker_unreachable": "Broker unreachable",
              "llm_budget": "AI budget reached", "untracked_position": "Untracked position closed",
              "reconciliation_mismatch": "Broker and ledger disagree", "reconciliation_ok": "Broker and ledger agree again",
              "kill_switch": "Total kill switch triggered", "daily_loss_halt": "Daily loss halt triggered",
              "reply_failed": "Committee confirmation not sent", "entry_adopted": "Order adopted after timeout"}
    for e in rows:
        if e["kind"] in titles or e["kind"].startswith("step_"):
            out.append({"at": parse_iso(e["at"]), "cls": "rej" if e["level"] in ("error", "breach") else "pend",
                        "title": titles.get(e["kind"], "Job step failed"), "body": e["message"][:140], "id": None})
    return sorted([n for n in out if n["at"]], key=lambda x: x["at"], reverse=True)[:30]


def freshness(g: dict, beats: dict) -> dict:
    last_news = db.one(select(func.max(db.news_items.c.fetched_at).label("m")))
    snaps = g["curve"]
    return {"portfolio": g["now"] if g["account"].get("live") else None,
            "news": parse_iso(last_news["m"]) if last_news and last_news["m"] else None,
            "prices": beats["fast"]["at"], "snapshot": snaps[-1]["day"] if snaps else None}


# ---------------- analytics ----------------

def analytics(g: dict) -> dict:
    closed = g["closed_all"]
    daily = []
    prev_e = g["pilot"]["start_equity"]
    prev_s = g["spy_base"]
    for c in g["curve"]:
        daily.append({"day": c["day"], "ret": (c["equity"] / prev_e - 1) * 100 if prev_e else None,
                      "spy": (c["spy"] / prev_s - 1) * 100 if prev_s and c.get("spy") else None})
        prev_e, prev_s = c["equity"], c.get("spy") or prev_s

    def group(key):
        by = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0, "abn": []})
        for t in closed:
            b = by[t.get(key) or "unknown"]
            b["n"] += 1
            b["wins"] += 1 if (t.get("pnl_usd") or 0) > 0 else 0
            b["pnl"] += t.get("pnl_usd") or 0
            if t.get("abnormal_ret_pct") is not None:
                b["abn"].append(t["abnormal_ret_pct"])
        return sorted([{"k": k, **v, "avg_abn": sum(v["abn"]) / len(v["abn"]) if v["abn"] else None}
                       for k, v in by.items()], key=lambda x: -x["pnl"])

    holds = []
    for t in closed:
        a, b = parse_iso(t.get("entry_filled_at")), parse_iso(t.get("exit_filled_at"))
        if a and b:
            holds.append((b - a).total_seconds() / 3600)
    scores = [t["score_total"] for t in closed if t.get("score_total")]
    unreal = sum(t.get("unrealized_pl") or 0 for t in g["open"])
    return {"daily": daily, "by_source": group("source_name"), "by_event": group("event_type"),
            "avg_hold_h": sum(holds) / len(holds) if holds else None,
            "avg_score": sum(scores) / len(scores) if scores else None,
            "wins": sum(1 for t in closed if (t.get("pnl_usd") or 0) > 0),
            "losses": sum(1 for t in closed if (t.get("pnl_usd") or 0) <= 0),
            "realized": g["pilot"]["realized_pnl"], "unrealized": unreal}


# ---------------- charts (JSON) ----------------

def curve(range_: str) -> dict:
    """Equity curve vs SPY. 1D/1W use Alpaca's own portfolio history (real fills/marks); PILOT uses daily snapshots."""
    s = settings()
    alp = _alp()
    if range_ in ("1D", "1W") and alp:
        try:
            tf = "5Min" if range_ == "1D" else "15Min"
            h = alp._req("GET", f"{alp.t}/v2/account/portfolio/history",
                         params={"period": range_, "timeframe": tf, "extended_hours": "false"})
            pts = [(ts, e) for ts, e in zip(h.get("timestamp") or [], h.get("equity") or []) if e]
            # The pilot account only exists from the pilot start: earlier marks are not this strategy.
            pilot_open = datetime.combine(s.pilot_start, datetime.min.time(), tzinfo=ET).replace(hour=9, minute=30)
            pts = [(ts, e) for ts, e in pts if ts >= pilot_open.timestamp()]
            # Drop broker marks that contradict the account's own equity (cash-only account, kill switch at -6%):
            # Alpaca has returned aggregated marks at double the real value for some timeframes.
            live_eq = None
            try:
                live_eq = float(alp.account().get("equity") or 0) or None
            except Exception:
                pass
            dropped = 0
            if live_eq:
                keep = [(ts, e) for ts, e in pts if abs(e / live_eq - 1) <= 0.25]
                dropped = len(pts) - len(keep)
                pts = keep
            if len(pts) >= 2:
                start = datetime.fromtimestamp(pts[0][0], tz=ET)
                bars = alp.intraday_bars("SPY", start - timedelta(minutes=5), now_utc(), tf)
                spy = {}
                for b in bars:
                    t = parse_iso(b["t"])
                    spy[int(t.timestamp())] = b["c"]
                keys = sorted(spy)
                out, j = [], 0
                for ts, e in pts:
                    while j + 1 < len(keys) and keys[j + 1] <= ts:
                        j += 1
                    sp = spy[keys[j]] if keys and keys[j] <= ts + 900 else None
                    out.append({"t": datetime.fromtimestamp(ts, tz=ET).strftime("%a %d %b %H:%M ET"),
                                "equity": round(e, 2), "spy": sp})
                # 1D is measured from the previous session's close, like every "today" figure on the site.
                if range_ == "1D":
                    prev_eq = float(h.get("base_value") or 0) or None
                    day0 = start.date().isoformat()
                    prev = [b for b in alp.daily_bars("SPY", days=10) if b["t"][:10] < day0]
                    if prev_eq and live_eq and abs(prev_eq / live_eq - 1) > 0.25:
                        prev_eq = None
                    if prev:
                        out.insert(0, {"t": "Previous close", "equity": round(prev_eq or out[0]["equity"], 2), "spy": prev[-1]["c"]})
                first_spy = next((o["spy"] for o in out if o["spy"]), None)
                base_e = out[0]["equity"]
                for o in out:
                    o["spy_eq"] = round(o["spy"] / first_spy * base_e, 2) if o["spy"] and first_spy else None
                note = (f"Alpaca portfolio history, {tf} marks, since the pilot began"
                        + (" (measured from the previous close)" if range_ == "1D" else "")
                        + "; SPY rebased to the same starting value."
                        + (f" {dropped} broker mark(s) inconsistent with the account's equity were left out." if dropped else ""))
                return {"range": range_, "points": out, "base": base_e, "note": note}
        except Exception as e:
            fallback_note = f"Intraday history unavailable ({str(e)[:80]}); showing daily closes."
        else:
            fallback_note = ("Alpaca's intraday marks for this range did not match the account's actual equity, so daily closes are shown."
                             if dropped else "No intraday history yet; showing daily closes.")
    else:
        fallback_note = "Daily closing snapshots since the pilot began; last point is live."
    from .report import gather as _g

    g = _g(since_hours=24)
    start = g["pilot"]["start_equity"]
    base = g["spy_base"]
    pts = [{"t": f"Start ({s.pilot_start:%a %d %b})", "equity": start, "spy_eq": start if base else None}]
    for c in g["curve"]:
        pts.append({"t": c["day"], "equity": c["equity"], "spy_eq": round(c["spy"] / base * start, 2) if base and c.get("spy") else None})
    pts.append({"t": "Now", "equity": g["account"]["equity"],
                "spy_eq": round(g["spy_now"] / base * start, 2) if base and g.get("spy_now") else None})
    return {"range": "PILOT", "points": pts, "base": start, "note": fallback_note}


def bars_for_trade(t: dict) -> dict:
    alp = _alp()
    if not alp:
        return {"points": [], "note": "broker not configured"}
    start = parse_iso(t.get("entry_filled_at") or t.get("submitted_at") or t.get("created_at"))
    if not start:
        return {"points": [], "note": "no timestamps"}
    end = parse_iso(t.get("exit_filled_at")) or now_utc()
    try:
        bars = alp.intraday_bars(t["ticker"], start - timedelta(hours=6), min(end + timedelta(hours=2), now_utc() - timedelta(minutes=16)), "15Min")
    except Exception as e:
        return {"points": [], "note": f"price history unavailable ({str(e)[:80]})"}
    pts = [{"t": parse_iso(b["t"]).astimezone(ET).strftime("%d %b %H:%M"), "c": b["c"]} for b in bars]
    return {"points": pts, "entry": t.get("entry_fill_px"), "exit": t.get("exit_fill_px"), "stop": t.get("stop_px"),
            "target": t.get("target_px"), "note": "15-minute bars, US Eastern time (Alpaca market data)."}


def _hm_et(s) -> str:
    dt = parse_iso(s) if isinstance(s, str) else s
    return dt.astimezone(ET).strftime("%d %b %H:%M") if dt else "—"
