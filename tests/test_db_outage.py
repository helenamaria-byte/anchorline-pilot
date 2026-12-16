"""Checklist #73: Neon unavailable -> no entries, but exits keep being attempted from broker data alone.

The outage is simulated by making every database call raise, so these tests also prove the fallback
never touches the database.
"""
from datetime import date, datetime

import pytest
from sqlalchemy.exc import OperationalError

from anchorline import alpaca as alpaca_mod
from anchorline import conditions as cmod
from anchorline import db, execution, jobs
from anchorline.conditions import Conditions
from anchorline.timeutil import ET

from test_edge_audit import env, propose, trade  # noqa: F401  (env is a fixture)
from test_pipeline_mock import FakeAlpaca


def buy(alp, sym, qty, px, filled_at, tid=None):
    o = alp.submit_bracket_buy(sym, qty, px, px * 0.95, px * 1.08, tid or f"T-{sym}")
    alp.fill(o["id"], px, filled_at)
    return o


def at(monkeypatch, d, hh, mm):
    monkeypatch.setattr(execution, "now_et", lambda: datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET))


@pytest.fixture()
def outage(env, monkeypatch):  # noqa: F811
    def down(*a, **k):
        raise OperationalError("SELECT 1", {}, Exception("could not connect to Neon"))
    monkeypatch.setattr(cmod, "_last_known", None)
    monkeypatch.setattr(db, "engine", down)
    monkeypatch.setattr(alpaca_mod, "Alpaca", lambda: env)
    return env


MON, TUE, WED = date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)


def test_fast_tick_sells_a_due_position_with_the_database_down(outage, monkeypatch):
    buy(outage, "NET", 18, 326.10, "2026-12-14T14:46:00Z")
    at(monkeypatch, WED, 15, 31)  # third session (Mon, Tue, Wed), after the 15:30 sweep
    res = jobs.fast_tick()
    assert res["database"].startswith("ERROR unreachable")
    assert res["exits"]["sold"] == ["NET:time_limit"] and "NET" not in outage.pos


def test_nothing_is_sold_before_the_deadline(outage, monkeypatch):
    buy(outage, "NET", 18, 326.10, "2026-12-14T14:46:00Z")
    at(monkeypatch, TUE, 15, 45)
    assert jobs.fast_tick()["exits"]["exits"] == 0 and "NET" in outage.pos


def test_no_entries_are_placed_during_an_outage(outage, monkeypatch):
    at(monkeypatch, MON, 10, 0)
    jobs.fast_tick()
    assert outage.orders_ == {}  # proposals live in the database, so nothing can be bought


def test_total_kill_switch_sells_everything_from_broker_equity(outage, monkeypatch):
    buy(outage, "NET", 18, 326.10, "2026-12-16T14:46:00Z")
    buy(outage, "ORCL", 37, 107.39, "2026-12-16T14:46:00Z")
    outage.cash -= 6_000.0  # equity now 94,000: exactly -6%
    at(monkeypatch, WED, 11, 0)
    sold = jobs.fast_tick()["exits"]["sold"]
    assert sorted(sold) == ["NET:kill_switch", "ORCL:kill_switch"] and outage.pos == {}


def test_cap_guard_from_broker_values(outage, monkeypatch):
    buy(outage, "BIG", 100, 98.0, "2026-12-16T14:46:00Z")  # 9,800 of 100,000 = 9.8%
    at(monkeypatch, WED, 11, 0)
    assert jobs.fast_tick()["exits"]["sold"] == ["BIG:cap_guard"]


def test_position_with_no_recent_buy_is_treated_as_overdue(outage, monkeypatch):
    outage.pos["OLD"] = {"qty": 10, "px": 50.0}  # no buy fill in the last 14 days
    at(monkeypatch, WED, 11, 0)
    assert jobs.fast_tick()["exits"]["sold"] == ["OLD:time_limit"]


def test_unknown_holding_period_is_retried_not_guessed(outage, monkeypatch):
    buy(outage, "NET", 18, 326.10, "2026-12-14T14:46:00Z")

    def orders(status="open", **k):
        if status == "closed":
            raise alpaca_mod.AlpacaError(503, "unavailable")
        return []
    monkeypatch.setattr(outage, "orders", orders)
    at(monkeypatch, WED, 15, 31)
    ex = jobs.fast_tick()["exits"]
    assert ex["skipped"] == 1 and "NET" in outage.pos


def test_market_closed_does_nothing(outage, monkeypatch):
    buy(outage, "NET", 18, 326.10, "2026-12-14T14:46:00Z")
    monkeypatch.setattr(outage, "clock", lambda: {"is_open": False})
    at(monkeypatch, WED, 17, 0)
    assert "exits" not in jobs.fast_tick() and "NET" in outage.pos


def test_outage_limits_are_never_looser_than_the_last_known_ones(monkeypatch):
    monkeypatch.setattr(cmod, "_last_known", Conditions(max_hold_sessions=1, total_loss_flatten_pct=8.0,
                                                        exit_sweep_et="14:00", flatten_now=True))
    c = cmod.outage_conditions()
    assert (c.max_hold_sessions, c.total_loss_flatten_pct, c.exit_sweep_et, c.flatten_now) == (1, 6.0, "14:00", True)
    monkeypatch.setattr(cmod, "_last_known", None)
    assert cmod.outage_conditions().max_hold_sessions == 3  # nothing seen yet: committee defaults


def test_logging_never_raises_when_the_database_is_down(outage):
    db.log_event("error", "anything", "message")  # would previously have crashed the error handler


def test_after_recovery_the_ledger_catches_up(env, monkeypatch):  # noqa: F811
    """Sold during the outage -> the next normal tick closes the trade from the broker's fill."""
    alp = env
    propose("T1", ticker="NET")
    at(monkeypatch, MON, 10, 0)
    execution.enter_pending(alp)
    alp.fill(trade("T1")["entry_order_id"], 51.1, "2026-12-14T15:01:00Z")  # the fake quotes $51
    execution.reconcile(alp)
    assert trade("T1")["status"] == "open"

    real_engine = db.engine
    monkeypatch.setattr(db, "engine", lambda: (_ for _ in ()).throw(OperationalError("x", {}, Exception("down"))))
    monkeypatch.setattr(alpaca_mod, "Alpaca", lambda: alp)
    at(monkeypatch, WED, 15, 31)
    assert jobs.fast_tick()["exits"]["sold"] == ["NET:time_limit"]

    monkeypatch.setattr(db, "engine", real_engine)  # Neon is back
    execution.reconcile(alp)
    t = trade("T1")
    assert t["status"] == "closed" and t["exit_fill_px"] == 53.0
