"""Check every connection the pilot needs, without placing orders or sending mail (unless --send-test).

Usage:  python scripts/check_setup.py [--send-test]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline.settings import settings  # noqa: E402


def ok(name, fn):
    try:
        msg = fn()
        print(f"  OK   {name}: {msg}")
        return True
    except Exception as e:
        print(f"  FAIL {name}: {e.__class__.__name__}: {str(e)[:300]}")
        return False


def main():
    s = settings()
    print("Anchorline pilot — setup check")
    results = []

    from anchorline.alpaca import Alpaca

    def alpaca():
        a = Alpaca()
        acct = a.account()
        cfg = a.account_config()
        return (f"paper account {acct.get('account_number')} equity ${float(acct['equity']):,.2f} cash "
                f"${float(acct['cash']):,.2f}; margin multiplier {cfg.get('max_margin_multiplier')}, "
                f"no_shorting={cfg.get('no_shorting')}  (run scripts/setup_account.py to lock 1x / no shorting)")
    results.append(ok("Alpaca paper", alpaca))

    def data():
        a = Alpaca()
        bars = a.daily_bars("AAPL")
        snap = a.snapshots(["AAPL"]).get("AAPL", {})
        return f"{len(bars)} daily bars ({s.history_feed}); AAPL last {snap.get('latestTrade', {}).get('p')}"
    results.append(ok("Alpaca market data", data))

    def news():
        from datetime import timedelta
        from anchorline.timeutil import now_utc
        n = Alpaca().news(now_utc() - timedelta(hours=6))
        return f"{len(n.get('news', []))} news items in the last 6h"
    results.append(ok("Alpaca news", news))

    def gemini():
        from anchorline.llm import client
        names = [m.name.replace("models/", "") for m in client().models.list()]
        gem = [n for n in names if n.startswith("gemini")]
        missing = [m for m in (s.gemini_fast_model, s.gemini_strong_model) if m not in names]
        return (f"{len(gem)} gemini models available; configured fast={s.gemini_fast_model}, "
                f"strong={s.gemini_strong_model}" + (f"; NOT FOUND: {missing}. Available: {gem[:15]}" if missing else ""))
    results.append(ok("Gemini", gemini))

    def gemini_call():
        from pydantic import BaseModel
        from anchorline import llm

        class Ping(BaseModel):
            answer: str
        out, cost = llm.call_json("setup_check", "fast", "Reply with JSON.", "Say OK.", Ping)
        if out is None:
            raise RuntimeError("no valid response")
        return f"fast model replied '{out.answer}' (cost ${cost:.6f})"
    results.append(ok("Gemini call + cost log", gemini_call))

    def database():
        from anchorline import conditions, db
        db.engine()
        v, c = conditions.current()
        return f"{db.engine().url.get_backend_name()} ready; conditions v{v}"
    results.append(ok("Database", database))

    def imap():
        from anchorline import mailer
        msgs, uid = mailer.fetch_new(10**9)  # reads nothing new, just logs in
        return f"logged in to {s.imap_host} as {s.mail_address}"
    results.append(ok("Email read (IMAP)", imap))

    def smtp():
        import smtplib, ssl
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ssl.create_default_context(), timeout=20) as srv:
            srv.login(s.mail_address, s.mail_password)
        if "--send-test" in sys.argv:
            from anchorline import mailer
            mailer.send([s.mail_address], "Anchorline pilot: test email", "If you can read this, sending works.")
            return "login ok; test email sent to the system's own address"
        return "login ok (add --send-test to send one to the system's own address)"
    results.append(ok("Email send (SMTP)", smtp))

    def edgar():
        from anchorline.news import cik_ticker_map
        return f"{len(cik_ticker_map())} SEC tickers mapped (User-Agent: {s.sec_user_agent})"
    results.append(ok("SEC EDGAR", edgar))

    print()
    print("Other settings:", f"reports -> {s.report_to}; authorised senders -> {s.authorized_senders};",
          f"pilot {s.pilot_start}..{s.pilot_end}; cron secret {'set' if s.cron_secret else 'MISSING'};",
          f"public url {s.public_url or 'MISSING'}")
    print("ALL GOOD" if all(results) else "Some checks failed — fix them before the shakedown.")


if __name__ == "__main__":
    main()
