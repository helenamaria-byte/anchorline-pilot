"""Audit items that were still open after the first fix round (docs/EDGE_CASE_AUDIT.md, "Closed in round 2").

#9 failed-exit alert, #11 partial-fill protection, #36 early close, #52 contradictory email,
#61 price as-of label, #64 invested share beside the excess return, #79 no live quote, and the kill switch
fired during a database outage being latched on recovery. Fake broker, fake model, no network.
"""
from datetime import date, datetime, timedelta

from sqlalchemy.exc import OperationalError

from anchorline import alpaca as alpaca_mod
from anchorline import db, execution, inbox, jobs, mailer, report
from anchorline.alpaca import AlpacaError
from anchorline.conditions import Conditions
from anchorline.prompts import ChangeItem, EmailOut
from anchorline.risk import OpenTrade, check_entry, entry_cutoff, exit_actions, in_entry_window, sweep_time
from anchorline.timeutil import ET, iso, now_utc, weekday_sessions

from test_edge_audit import book, clock, env, open_trade, prop, propose, trade  # noqa: F401  (env is a fixture)
from test_pipeline_mock import FakeAlpaca

MON, WED = date(2026, 12, 14), date(2026, 12, 16)
XMAS_EVE = date(2026, 12, 24)  # NYSE closes at 13:00
C = Conditions()
SESSIONS = weekday_sessions(date(2026, 12, 10), date(2027, 1, 8))


def et(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def events(kind):
    return [e for e in db.rows(db.events.select()) if e["kind"] == kind]


# ---------------- #36 early close ----------------

def test_36_sweep_and_entry_cutoff_move_earlier_on_an_early_close():
    assert sweep_time(C) == "15:30" and sweep_time(C, "16:00") == "15:30"
    assert sweep_time(C, "13:00") == "12:30"
    assert entry_cutoff(C, False, "16:00") == "15:00"
    assert entry_cutoff(C, False, "13:00") == "12:00"
    assert in_entry_window(et(XMAS_EVE, 11, 59), C, False, "13:00")
    assert not in_entry_window(et(XMAS_EVE, 12, 0), C, False, "13:00")
    d = check_entry(prop(), book(), C, et(XMAS_EVE, 12, 10), close_et="13:00")
    assert not d.approved and "outside the entry window" in d.reasons


def test_36_position_due_on_an_early_close_day_is_sold_before_the_close():
    ot = OpenTrade("T1", "ABC", date(2026, 12, 22), XMAS_EVE, market_value=5_000)  # Tue entry, 3rd session = Thu
    closes = {XMAS_EVE: "13:00"}
    end = date(2026, 12, 31)
    assert exit_actions([ot], book(), C, et(XMAS_EVE, 12, 29), SESSIONS, end, closes) == []
    assert exit_actions([ot], book(), C, et(XMAS_EVE, 12, 31), SESSIONS, end, closes) == [("T1", "time_limit")]
    # without the calendar it would have waited for 15:30, two and a half hours after the market shut
    assert exit_actions([ot], book(), C, et(XMAS_EVE, 12, 31), SESSIONS, end) == []


def test_36_exit_job_reads_the_broker_calendar(env, monkeypatch):
    env.early_closes = {MON: "13:00"}
    open_trade(env, "T1", "ABC", deadline="2026-12-14")
    clock(monkeypatch, MON, 12, 29)
    assert execution.exits_and_guards(env)["exits"] == 0
    clock(monkeypatch, MON, 12, 31)
    assert execution.exits_and_guards(env)["exits"] == 1 and "ABC" not in env.pos


# ---------------- #79 no live quote ----------------

def _with_snapshot(snap):
    class Alp(FakeAlpaca):
        def snapshots(self, syms):
            return {s: snap for s in syms} if snap is not None else {}
    return Alp()


def test_79_empty_snapshot_means_wait_not_trade_at_the_news_price(env, monkeypatch):
    alp = _with_snapshot(None)
    propose("T1")
    clock(monkeypatch, MON, 10, 0)
    assert execution.enter_pending(alp)["submitted"] == 0
    t = trade("T1")
    assert t["status"] == "proposed" and "no live quote" in t["reject_reason"] and not alp.orders_


def test_79_stale_trade_print_means_wait(env, monkeypatch):
    old = iso(now_utc() - timedelta(minutes=40))
    alp = _with_snapshot({"latestTrade": {"p": 51.0, "t": old}, "latestQuote": {"ap": 51.02}})
    propose("T1")
    clock(monkeypatch, MON, 10, 0)
    execution.enter_pending(alp)
    assert trade("T1")["status"] == "proposed" and "min old" in trade("T1")["reject_reason"] and not alp.orders_


def test_79_fresh_print_trades(env, monkeypatch):
    fresh = iso(now_utc() - timedelta(minutes=1))
    alp = _with_snapshot({"latestTrade": {"p": 51.0, "t": fresh}, "latestQuote": {"ap": 51.02}})
    propose("T1")
    clock(monkeypatch, MON, 10, 0)
    assert execution.enter_pending(alp)["submitted"] == 1


# ---------------- #9 failed exits alert the committee ----------------

def test_09_committee_is_emailed_once_after_three_failed_exits(env, monkeypatch):
    monkeypatch.setenv("MAIL_ADDRESS", "pilot@example.com")
    monkeypatch.setenv("MAIL_APP_PASSWORD", "test-only")
    monkeypatch.setenv("REPORT_TO", "committee@example.com")
    from anchorline.settings import reload
    reload()
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subj, text, *a, **k: sent.append((to, subj, text)))

    class Down(FakeAlpaca):
        down = True

        def close_position(self, symbol):
            if self.down:
                raise AlpacaError(503, "service unavailable")
            return super().close_position(symbol)
    alp = Down()
    open_trade(alp, "TA", "AAA", deadline="2026-12-14")
    clock(monkeypatch, MON, 15, 31)
    for _ in range(2):
        execution.exits_and_guards(alp)
    assert sent == []                                   # two misses: dashboard only
    execution.exits_and_guards(alp)
    assert len(sent) == 1 and "AAA" in sent[0][1] and sent[0][0][0] == "committee@example.com"
    execution.exits_and_guards(alp)
    assert len(sent) == 1                               # once per trade per day, not every 2 minutes
    assert events("exit_alert_sent")
    alp.down = False
    assert execution.exits_and_guards(alp)["exits"] == 1
    assert not db.kv_get("exit_fail:TA")                # counter reset after the sale


def test_09_alert_email_failure_never_stops_the_exit_loop(env, monkeypatch):
    monkeypatch.setenv("MAIL_ADDRESS", "pilot@example.com")
    monkeypatch.setenv("MAIL_APP_PASSWORD", "test-only")
    from anchorline.settings import reload
    reload()

    def boom(*a, **k):
        raise RuntimeError("smtp down")
    monkeypatch.setattr(mailer, "send", boom)
    monkeypatch.setattr(FakeAlpaca, "close_position", lambda self, s: (_ for _ in ()).throw(AlpacaError(503, "x")))
    alp = FakeAlpaca()
    open_trade(alp, "TA", "AAA", deadline="2026-12-14")
    clock(monkeypatch, MON, 15, 31)
    for _ in range(3):
        assert execution.exits_and_guards(alp)["failed"] == 1
    assert events("exit_alert_failed")


# ---------------- #11 partial fill ----------------

def test_11_partial_fill_gets_its_own_stop_and_target_for_the_filled_shares(env, monkeypatch):
    propose("T1")
    clock(monkeypatch, MON, 10, 0)
    execution.enter_pending(env)
    t = trade("T1")
    o = env.orders_[t["entry_order_id"]]
    o.update(status="canceled", filled_qty="40", filled_avg_price="51.1", filled_at="2026-12-14T15:01:00Z")
    env.pos["ACME"] = {"qty": 40, "px": 51.1}
    execution.reconcile(env)
    t = trade("T1")
    assert t["status"] == "open" and t["qty"] == 40
    oco = env.order_by_client_id("T1-oco")
    assert oco and oco["qty"] == "40" and oco["side"] == "sell"
    assert float(oco["stop_price"]) == t["stop_px"] and float(oco["limit_price"]) == t["target_px"]
    assert events("partial_fill_protected")


def test_11_full_fill_keeps_the_bracket_legs(env, monkeypatch):
    propose("T1")
    clock(monkeypatch, MON, 10, 0)
    execution.enter_pending(env)
    env.fill(trade("T1")["entry_order_id"], 51.1, "2026-12-14T15:01:00Z")
    execution.reconcile(env)
    assert env.order_by_client_id("T1-oco") is None


def test_11_if_the_replacement_order_fails_the_software_stop_still_sells(env, monkeypatch):
    class NoOco(FakeAlpaca):
        def submit_oco_sell(self, *a, **k):
            raise AlpacaError(422, "rejected")
    alp = NoOco()
    propose("T1")
    clock(monkeypatch, MON, 10, 0)
    execution.enter_pending(alp)
    t = trade("T1")
    alp.orders_[t["entry_order_id"]].update(status="canceled", filled_qty="40", filled_avg_price="51.1",
                                            filled_at="2026-12-14T15:01:00Z")
    alp.pos["ACME"] = {"qty": 40, "px": 51.1}
    execution.reconcile(alp)
    assert "could not re-place" in events("partial_fill_protected")[0]["message"]
    alp.pos["ACME"]["px"] = t["stop_px"] - 0.01        # price falls through the stop
    clock(monkeypatch, MON, 11, 0)
    assert execution.exits_and_guards(alp)["exits"] == 1 and trade("T1")["exit_reason"] == "stop_loss"


# ---------------- kill switch during a database outage ----------------

def test_kill_switch_fired_during_outage_is_latched_when_the_database_returns(env, monkeypatch):
    alp = env
    propose("T1", ticker="NET")
    clock(monkeypatch, MON, 10, 0)
    execution.enter_pending(alp)
    alp.fill(trade("T1")["entry_order_id"], 51.1, "2026-12-14T15:01:00Z")
    execution.reconcile(alp)
    alp.cash -= 7_000  # pilot equity now about -7%

    real_engine = db.engine
    monkeypatch.setattr(db, "engine", lambda: (_ for _ in ()).throw(OperationalError("x", {}, Exception("down"))))
    monkeypatch.setattr(alpaca_mod, "Alpaca", lambda: alp)
    clock(monkeypatch, MON, 11, 0)
    assert jobs.fast_tick()["exits"]["sold"] == ["NET:kill_switch"]
    sell = [o for o in alp.orders_.values() if o["side"] == "sell"][0]
    assert sell["client_order_id"].startswith("outage-killswitch-NET-")

    monkeypatch.setattr(db, "engine", real_engine)
    alp.cash += 2_000  # a better fill: equity back above -6%, which alone would re-open entries
    execution.reconcile(alp)
    assert trade("T1")["exit_reason"] == "kill_switch"
    assert db.kv_get(execution.KILL_KEY) and events("kill_switch")
    b = execution.build_book(alp)
    assert b.kill_latched
    assert not check_entry(prop(), b, C, et(MON, 11, 5)).approved


def test_outage_time_limit_sale_is_recorded_with_its_reason(env, monkeypatch):
    alp = env
    propose("T1", ticker="NET")
    clock(monkeypatch, MON, 10, 0)
    execution.enter_pending(alp)
    alp.fill(trade("T1")["entry_order_id"], 51.1, "2026-12-14T15:01:00Z")
    execution.reconcile(alp)
    real_engine = db.engine
    monkeypatch.setattr(db, "engine", lambda: (_ for _ in ()).throw(OperationalError("x", {}, Exception("down"))))
    monkeypatch.setattr(alpaca_mod, "Alpaca", lambda: alp)
    clock(monkeypatch, WED, 15, 31)
    jobs.fast_tick()
    monkeypatch.setattr(db, "engine", real_engine)
    execution.reconcile(alp)
    assert trade("T1")["exit_reason"] == "time_limit" and not db.kv_get(execution.KILL_KEY)


# ---------------- #52 contradictory email ----------------

def _model(changes):
    out = EmailOut(intent="CONDITION_CHANGE", changes=[ChangeItem(key=k, value_json=v) for k, v in changes],
                   free_text_rule="", interpretation="raise the minimum score", ambiguous=False, question="")
    return lambda *a, **k: (out, 0.0)


def test_52_two_values_for_one_setting_change_nothing(env, monkeypatch):
    monkeypatch.setattr(inbox.llm, "call_json", _model([("min_score", "70"), ("min_score", "65")]))
    out = inbox.classify("Score", "Raise the minimum score to 70. Actually keep it at 65.")
    assert out.changes == [] and out.ambiguous and "more than one value for min_score" in out.interpretation
    assert inbox.to_diff(out)[0] == {}


def test_52_repeated_identical_value_is_not_a_contradiction(env, monkeypatch):
    monkeypatch.setattr(inbox.llm, "call_json", _model([("min_score", "70"), ("min_score", "70.0")]))
    assert len(inbox.classify("Score", "min score 70, yes 70").changes) == 2


def test_52_other_keys_are_untouched_by_the_guard(env, monkeypatch):
    monkeypatch.setattr(inbox.llm, "call_json", _model([("min_score", "70"), ("max_hold_sessions", "2")]))
    assert len(inbox.classify("Two changes", "min score 70 and hold 2 sessions").changes) == 2


# ---------------- #61 / #64 dashboard honesty ----------------

def test_61_prices_carry_an_as_of_label(env, monkeypatch):
    monkeypatch.setattr(report, "_alp", lambda: env)
    assert report.gather()["account"]["price_note"].startswith("Alpaca marks as of")

    class Closed(FakeAlpaca):
        def clock(self):
            return {"is_open": False}
    monkeypatch.setattr(report, "_alp", lambda: Closed())
    assert "market closed" in report.gather()["account"]["price_note"]

    class Down(FakeAlpaca):
        def account(self):
            raise AlpacaError(503, "down")
    db.try_insert(db.snapshots, {"day": "2026-12-15", "equity": 100_500.0, "cash": 90_000.0, "spy_close": None,
                                 "created_at": iso(now_utc())})
    monkeypatch.setattr(report, "_alp", lambda: Down())
    assert report.gather()["account"]["price_note"] == "broker unreachable: showing the 2026-12-15 closing snapshot"


def test_64_invested_share_is_reported_beside_the_excess_return(env, monkeypatch):
    db.try_insert(db.snapshots, {"day": "2026-12-14", "equity": 100_000.0, "cash": 100_000.0, "spy_close": None,
                                 "created_at": iso(now_utc())})          # day 1: all cash
    open_trade(env, "T1", "ABC", qty=100, px=200.0)                       # now: 20% invested
    monkeypatch.setattr(report, "_alp", lambda: env)
    p = report.gather()["pilot"]
    assert abs(p["invested_avg_pct"] - 10.0) < 1e-6                       # average of 0% and 20%
