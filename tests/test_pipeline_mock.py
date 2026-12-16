"""End-to-end trade lifecycle against a fake broker and a fake model (no network).

news candidate -> thesis -> code verification -> proposal -> risk check -> bracket order -> fill
-> 3-session time exit -> close -> P&L vs SPY -> source-trust update.
"""
import itertools
import json
import time
from datetime import date, datetime, timedelta

import pytest

from anchorline import db, execution, judge, learning
from anchorline.prompts import Scores, ThesisOut
from anchorline.settings import reload
from anchorline.timeutil import ET, iso, weekday_sessions

ARTICLE = ("Acme Industrial Corp today raised its full-year 2026 revenue guidance to $4.2 billion, up from $3.9 billion. "
           "The company cited stronger aerospace orders and said demand remained robust into the fourth quarter. " * 3)


class FakeAlpaca:
    def __init__(self):
        self.orders_ = {}
        self.pos = {}
        self.cash = 100_000.0
        self.ids = itertools.count(1)

    # account
    def account(self):
        eq = self.cash + sum(p["qty"] * p["px"] for p in self.pos.values())
        return {"equity": str(eq), "cash": str(self.cash), "last_equity": "100000", "account_number": "PA-FAKE"}

    def positions(self):
        return [{"symbol": s, "market_value": str(p["qty"] * p["px"]), "unrealized_pl": "0", "unrealized_plpc": "0",
                 "qty": str(p["qty"])} for s, p in self.pos.items()]

    def calendar(self, start, end):
        return weekday_sessions(start, end)

    def clock(self):
        return {"is_open": True}

    # data
    def asset(self, s):
        return {"tradable": True, "exchange": "NYSE", "name": "Acme Industrial Corp"}

    def snapshots(self, syms):
        return {s: {"latestTrade": {"p": 51.0}, "latestQuote": {"ap": 51.02}, "dailyBar": {"o": 50.6, "c": 51.0, "v": 1e5}}
                for s in syms}

    def daily_bars(self, s, days=35):
        start = date(2026, 11, 1)
        return [{"t": (start + timedelta(days=i)).isoformat() + "T05:00:00Z", "c": 50.0, "v": 2_000_000}
                for i in range(25)]

    def intraday_bars(self, s, start, end, timeframe="5Min"):
        return [{"t": iso(start), "c": 600.0}, {"t": iso(end - timedelta(minutes=1)), "c": 603.0}]

    def news_for_symbol(self, s, start, limit=20):
        return []

    # orders
    def order_by_client_id(self, cid):
        return next((o for o in self.orders_.values() if o["client_order_id"] == cid), None)

    def submit_bracket_buy(self, symbol, qty, limit_px, stop_px, target_px, client_order_id):
        assert self.order_by_client_id(client_order_id) is None, "duplicate client_order_id"
        oid = f"o{next(self.ids)}"
        self.orders_[oid] = {"id": oid, "client_order_id": client_order_id, "symbol": symbol, "qty": str(qty),
                             "filled_qty": "0", "side": "buy", "status": "new", "limit_price": str(limit_px),
                             "legs": [{"id": oid + "tp", "side": "sell", "type": "limit", "status": "held"},
                                      {"id": oid + "sl", "side": "sell", "type": "stop", "status": "held"}]}
        return self.orders_[oid]

    def fill(self, oid, px, at):
        o = self.orders_[oid]
        o.update(status="filled", filled_qty=o["qty"], filled_avg_price=str(px), filled_at=at)
        self.pos[o["symbol"]] = {"qty": int(o["qty"]), "px": px}
        self.cash -= int(o["qty"]) * px

    def order(self, oid, nested=True):
        return self.orders_[oid]

    def orders(self, status="open", symbols=None, after=None, nested=False, limit=200):
        out = [o for o in self.orders_.values() if (symbols is None or o["symbol"] in symbols)]
        if status == "open":
            return [o for o in out if o["status"] in ("new", "accepted")]
        return [o for o in out if o["status"] == "filled"]

    def cancel_order(self, oid):
        if oid in self.orders_ and self.orders_[oid]["status"] in ("new", "accepted"):
            self.orders_[oid]["status"] = "canceled"

    def calendar_closes(self, start, end):
        return {d: getattr(self, "early_closes", {}).get(d, "16:00") for d in weekday_sessions(start, end)}

    def submit_oco_sell(self, symbol, qty, stop_px, target_px, client_order_id):
        oid = f"o{next(self.ids)}"
        self.orders_[oid] = {"id": oid, "client_order_id": client_order_id, "symbol": symbol, "qty": str(qty),
                             "filled_qty": "0", "side": "sell", "status": "new", "order_class": "oco",
                             "stop_price": str(stop_px), "limit_price": str(target_px)}
        return self.orders_[oid]

    def submit_market_sell(self, symbol, qty, client_order_id):
        p = self.pos.pop(symbol)
        px = getattr(self, "sell_px", 53.0)
        self.cash += p["qty"] * px
        oid = f"o{next(self.ids)}"
        self.orders_[oid] = {"id": oid, "client_order_id": client_order_id, "symbol": symbol, "qty": str(qty),
                             "filled_qty": str(qty), "side": "sell", "status": "filled",
                             "filled_avg_price": str(px), "filled_at": "2026-12-16T20:31:00Z", "limit_price": None}
        return self.orders_[oid]

    def close_position(self, symbol):
        p = self.pos.pop(symbol)
        self.cash += p["qty"] * 53.0
        oid = f"o{next(self.ids)}"
        self.orders_[oid] = {"id": oid, "client_order_id": oid, "symbol": symbol, "qty": str(p["qty"]),
                             "filled_qty": str(p["qty"]), "side": "sell", "status": "filled",
                             "filled_avg_price": "53.0", "filled_at": "2026-12-16T20:31:00Z", "limit_price": None}
        return self.orders_[oid]


def fake_thesis(*args, **kw):
    return ThesisOut(
        ticker="ACME", company="Acme Industrial Corp", sector="Industrials", event_type="guidance_raise",
        direction="up", event_summary="it raised full-year revenue guidance 8% above prior",
        quote="Acme Industrial Corp today raised its full-year 2026 revenue guidance to $4.2 billion",
        thesis="Guidance raised well above consensus; post-announcement drift likely. Risk: macro sell-off.",
        scores=Scores(materiality=20, materiality_why="8% raise", surprise=15, surprise_why="above consensus",
                      source_quality=12, source_quality_why="company release", mechanism=12, mechanism_why="drift",
                      price_volume=11, price_volume_why="proportionate", risk_penalty=-2, risk_penalty_why="macro"),
        risk_flags=[], violates_condition=False, violation_note=""), 0.01


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("PILOT_START", "2026-12-14")
    monkeypatch.setenv("PILOT_END", "2026-12-18")
    monkeypatch.setenv("TRADING_ENABLED", "true")
    reload()
    db.use_engine("sqlite:///:memory:")
    monkeypatch.setattr(judge.llm, "call_json", fake_thesis)
    monkeypatch.setattr(judge, "check_url", lambda url: (True, "200"))
    return FakeAlpaca()


def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def test_full_trade_lifecycle(env, monkeypatch):
    alp = env
    db.try_insert(db.news_items, {"id": "alp:1", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/a",
                                  "symbols": json.dumps(["ACME"]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": "h1", "status": "candidate", "ticker": "ACME",
                                  "event_type": "guidance_raise", "attempts": 0})
    stats = judge.analyse_candidates(alp, time.time() + 100)
    assert stats["proposed"] == 1, stats
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "proposed" and t["score_total"] == 68 and "Link: https://example.com/a" in t["reason_text"]

    # entry at 10:00 ET Monday of the pilot
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 14), 10, 0))
    assert execution.enter_pending(alp)["submitted"] == 1
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "submitted" and t["size_pct"] <= 8 and t["qty"] * t["limit_px"] <= 10_000
    assert execution.enter_pending(alp)["submitted"] == 0  # idempotent: nothing left to submit

    alp.fill(t["entry_order_id"], 51.1, "2026-12-14T15:05:00Z")
    execution.reconcile(alp)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "open" and t["exit_deadline"] == "2026-12-16"

    # Tuesday: nothing to sell yet
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 15), 15, 45))
    assert execution.exits_and_guards(alp)["exits"] == 0
    # Wednesday 15:31 ET: third session -> time exit
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 16), 15, 31))
    assert execution.exits_and_guards(alp)["exits"] == 1
    execution.reconcile(alp)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "closed" and t["exit_reason"] == "time_limit"
    assert t["pnl_usd"] == pytest.approx((53.0 - 51.1) * t["qty"], abs=0.01)
    assert t["abnormal_ret_pct"] == pytest.approx(t["ret_pct"] - 0.5, abs=0.01)
    assert t["trust_updated"]
    assert learning.trust_for("benzinga") > 0.5  # beat SPY -> trust up


def test_fake_quote_is_rejected(env, monkeypatch):
    def bad(*a, **k):
        out, c = fake_thesis()
        out.quote = "Acme Industrial Corp today tripled its full-year revenue guidance to $12 billion"
        return out, c
    monkeypatch.setattr(judge.llm, "call_json", bad)
    db.try_insert(db.news_items, {"id": "alp:2", "source": "alpaca_news", "source_name": "benzinga",
                                  "headline": "Acme raises FY guidance", "summary": "", "url": "https://example.com/b",
                                  "symbols": json.dumps(["ACME"]), "published_at": iso(datetime.now(ET)),
                                  "content": ARTICLE, "content_hash": "h2", "status": "candidate", "ticker": "ACME",
                                  "event_type": "guidance_raise", "attempts": 0})
    judge.analyse_candidates(env, time.time() + 100)
    t = db.rows(db.trades.select())[0]
    assert t["status"] == "rejected" and "verbatim" in t["reject_reason"]


def test_untracked_position_is_closed(env, monkeypatch):
    env.pos["ROGUE"] = {"qty": 10, "px": 100.0}
    monkeypatch.setattr(execution, "now_et", lambda: at(date(2026, 12, 14), 11, 0))
    execution.exits_and_guards(env)
    assert "ROGUE" not in env.pos
