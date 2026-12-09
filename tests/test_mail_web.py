"""Email authentication (Critical) and dashboard/report smoke tests on a seeded local database."""
import email
import os

import pytest

os.environ.setdefault("CRON_SECRET", "test-secret")
os.environ["ALPACA_API_KEY_ID"] = ""  # no broker in tests -> dashboards fall back to snapshots

from anchorline import db  # noqa: E402
from anchorline.mailer import authenticate, body_text  # noqa: E402
from anchorline.settings import reload  # noqa: E402

AUTH = ["squad_1@pg27.mesaschool.co"]
GOOD = ("mx.google.com; dkim=pass header.i=@pg27.mesaschool.co header.s=google header.b=abc; "
        "spf=pass (google.com: domain of squad_1@pg27.mesaschool.co designates 1.2.3.4 as permitted sender) "
        "smtp.mailfrom=squad_1@pg27.mesaschool.co; dmarc=pass (p=NONE) header.from=pg27.mesaschool.co")


def test_authentic_sender_passes():
    ok, why = authenticate("Squad_1@pg27.mesaschool.co", [GOOD], AUTH)
    assert ok, why


def test_unknown_sender_rejected():
    assert not authenticate("anand.owner@gmail.com", [GOOD], AUTH)[0]


def test_spoofed_from_rejected():
    spoof = "mx.google.com; dkim=fail header.i=@pg27.mesaschool.co; spf=softfail smtp.mailfrom=x@evil.com; dmarc=fail header.from=pg27.mesaschool.co"
    assert not authenticate("squad_1@pg27.mesaschool.co", [spoof], AUTH)[0]


def test_only_our_server_header_is_trusted():
    forged_lower = "evil.example; dkim=pass header.i=@pg27.mesaschool.co"
    real_top = "mx.google.com; dkim=none; spf=fail smtp.mailfrom=x@evil.com; dmarc=fail header.from=pg27.mesaschool.co"
    assert not authenticate("squad_1@pg27.mesaschool.co", [real_top, forged_lower], AUTH)[0]


def test_quoted_history_is_dropped():
    raw = ("From: a@b.c\nContent-Type: text/plain\n\nKeep 30% cash from now on.\n\n"
           "On Mon, 14 Dec 2026, Pilot wrote:\n> old instruction: go all in\n")
    text = body_text(email.message_from_string(raw))
    assert "30% cash" in text and "all in" not in text


@pytest.fixture()
def client():
    reload()
    db.use_engine("sqlite:///:memory:")
    from anchorline.timeutil import iso, now_utc
    now = iso(now_utc())
    db.try_insert(db.snapshots, {"day": "2026-12-14", "equity": 100_420.0, "cash": 61_000.0, "spy_close": 600.0, "created_at": now})
    db.try_insert(db.trades, dict(
        id="T20261214-ABC-aaaaaa", news_id="alp:1", ticker="ABC", company="Acme Corp", sector="Industrials",
        source_name="benzinga", source_url="https://example.com/acme", published_at=now, event_type="guidance_raise",
        headline="Acme raises FY guidance", quote="Acme Corp today raised its full-year revenue guidance to $4.2 billion",
        thesis="Guidance raised 8%; drift likely.", reason_text="Bought ABC because ...", scores_json=None,
        score_total=78, trust_at_entry=0.5, conditions_version=1, qty=100, size_pct=5.0, entry_fill_px=50.0,
        entry_filled_at=now, exit_fill_px=52.0, exit_filled_at=now, status="closed", exit_reason="take_profit",
        pnl_usd=200.0, ret_pct=4.0, spy_ret_pct=0.5, abnormal_ret_pct=3.5, created_at=now, updated_at=now))
    db.try_insert(db.trades, dict(id="T-REJ", news_id="alp:2", ticker="XYZ", source_name="SEC 8-K",
                                  source_url="https://www.sec.gov/x", status="rejected", stage="score",
                                  reject_reason="score 58 below minimum 65", score_total=58, created_at=now, updated_at=now))
    from fastapi.testclient import TestClient
    from anchorline.web import app
    return TestClient(app)


@pytest.mark.parametrize("path", ["/", "/karthik", "/family/07", "/owner", "/health"])
def test_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]


def test_family_view_shows_only_its_share(client):
    r = client.get("/family/07")
    assert "6.5%" in r.text and "Family 01" not in r.text


def test_vercel_rewrite_path_restored(client):
    r = client.get("/api/index?__p=/family/07&t=x")
    assert r.status_code == 200 and "Family 07" in r.text
    assert client.get("/api/index?__p=/").status_code == 200
    assert client.get("/api/index?__p=/health").json()["paper_only"] is True


def test_cron_requires_secret(client):
    assert client.get("/api/cron/fast").status_code == 401
    assert client.get("/api/cron/fast", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_report_builds_from_db(client):
    from anchorline.report import build_report
    subj, text = build_report("daily")
    assert "Daily report" in subj and "PORTFOLIO" in text and "CONDITIONS IN FORCE" in text


def test_admin_endpoints_need_secret(client):
    assert client.get("/api/admin/check").status_code in (401, 503)
    assert client.post("/api/admin/lock-account").status_code in (401, 503)
    assert client.get("/api/admin/evals").status_code in (401, 503)


def test_eval_cases_load():
    from evals.run_evals import all_cases
    kinds = {k for k, _ in all_cases()}
    assert kinds == {"email", "news"} and len(all_cases()) >= 28
