"""Lock the PAPER account to cash-only, long-only: margin multiplier 1, shorting disabled.

Run once per paper account (shakedown and pilot):  python scripts/setup_account.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline.alpaca import Alpaca  # noqa: E402

a = Alpaca()
before = a.account_config()
after = a.set_account_config({"max_margin_multiplier": "1", "no_shorting": True})
print("before:", {k: before.get(k) for k in ("max_margin_multiplier", "no_shorting")})
print("after: ", {k: after.get(k) for k in ("max_margin_multiplier", "no_shorting")})
acct = a.account()
print(f"account {acct.get('account_number')} equity ${float(acct['equity']):,.2f} buying power "
      f"${float(acct['buying_power']):,.2f} (should now equal cash)")
