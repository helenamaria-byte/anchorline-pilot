"""Checklist #62: broker vs ledger reconciliation (pure function, then the full tick against a fake broker)."""
from datetime import date

from anchorline import db, execution
from anchorline.risk import ledger_discrepancies

from test_edge_audit import clock, env, open_trade, propose, trade  # noqa: F401  (env is a fixture)

MON = date(2026, 12, 14)
# The live book on 16 Dec 2026: ORCL 37 @ $107.39 and NET 18 @ $326.10, no closed trades, broker cash $90,156.77
LIVE_LOTS = {"ORCL": (37, 107.39), "NET": (18, 326.10)}
LIVE_QTY = {"ORCL": 37, "NET": 18}


def test_live_book_reconciles():
    issues, ledger_cash = ledger_discrepancies(90_156.77, LIVE_QTY, 100_000, 0.0, LIVE_LOTS, set())
    assert issues == [] and round(ledger_cash, 2) == 90_156.77


def test_cash_gap_beyond_tolerance_is_flagged():
    assert ledger_discrepancies(90_161.00, LIVE_QTY, 100_000, 0.0, LIVE_LOTS, set())[0] == []  # $4.23: rounding
    issues, _ = ledger_discrepancies(90_256.77, LIVE_QTY, 100_000, 0.0, LIVE_LOTS, set())
    assert len(issues) == 1 and "difference $+100.00" in issues[0]


def test_share_count_and_untracked_positions_are_flagged():
    issues, _ = ledger_discrepancies(90_156.77, {"ORCL": 30, "NET": 18, "XYZ": 5}, 100_000, 0.0, LIVE_LOTS, set())
    assert "ORCL: broker holds 30 shares, ledger says 37" in issues
    assert "XYZ: broker holds 5 shares, ledger says 0" in issues


def test_symbols_with_working_orders_are_not_judged_mid_fill():
    issues, _ = ledger_discrepancies(80_000.00, {"ORCL": 37, "NET": 18, "NEW": 10}, 100_000, 0.0, LIVE_LOTS, {"NEW"})
    assert issues == []  # NEW is filling; cash is not compared until nothing is in flight


def test_realised_pnl_counts_toward_ledger_cash():
    issues, ledger_cash = ledger_discrepancies(100_250.00, {}, 100_000, 250.0, {}, set())
    assert issues == [] and ledger_cash == 100_250.0


def test_mismatch_confirmed_twice_holds_entries_but_not_exits_then_clears(env, monkeypatch):  # noqa: F811
    alp = env
    open_trade(alp, "T1", "AAA", qty=10, px=100.0, deadline="2026-12-14")
    clock(monkeypatch, MON, 10, 0)
    assert execution.check_ledger(alp) == 0

    alp.cash += 500.0  # money appears that no trade explains
    execution.check_ledger(alp)
    assert not db.kv_get(execution.RECON_KEY)["confirmed"]          # first sighting: could be a fill in progress
    execution.check_ledger(alp)
    assert db.kv_get(execution.RECON_KEY)["confirmed"]
    execution.check_ledger(alp)
    assert sum(e["kind"] == "reconciliation_mismatch" for e in db.rows(db.events.select())) == 1  # logged once

    propose("P1", ticker="ACME")
    execution.enter_pending(alp)
    assert trade("P1")["status"] == "proposed" and "reconciliation mismatch" in trade("P1")["reject_reason"]

    clock(monkeypatch, MON, 15, 31)
    assert execution.exits_and_guards(alp)["exits"] == 1             # exits never wait on reconciliation
    # the sale settled at the fake broker's $53: record it in the ledger as reconcile would
    db.update_trade("T1", status="closed", exit_fill_px=53.0, pnl_usd=(53.0 - 100.0) * 10)
    alp.cash -= 500.0  # the unexplained $500 is corrected at the broker
    execution.check_ledger(alp)
    rec = db.kv_get(execution.RECON_KEY)
    assert rec["issues"] == [] and not rec["confirmed"]
    assert any(e["kind"] == "reconciliation_ok" for e in db.rows(db.events.select()))
    clock(monkeypatch, MON, 10, 30)
    execution.enter_pending(alp)
    assert trade("P1")["status"] == "submitted"                     # entries resume once it clears
