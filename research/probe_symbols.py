"""Sjekk hvor langt tilbake Yahoo har kurser for mulige referanseindekser."""
import time
from datetime import datetime, timezone
import requests

SYMS = ["OSEBX.OL", "^OSEAX", "OSEAX.OL", "^OSEBX", "OBX.OL", "^OBX", "OBXEDNB.OL", "SPY", "^GSPC", "ACWI", "URTH",
        "VT", "^990100-USD-STRD", "EFA", "IOO", "USDNOK=X", "NOK=X", "EQNR.OL", "DNB.OL"]
for s in SYMS:
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}", headers={"User-Agent": "Mozilla/5.0"},
                         params={"period1": 946684800, "period2": int(time.time()), "interval": "1mo"}, timeout=20)
        res = (r.json().get("chart", {}).get("result") or [None])[0]
        ts = (res or {}).get("timestamp") or []
        print(f"{s:<20} {r.status_code}  fra {datetime.fromtimestamp(ts[0], tz=timezone.utc).date() if ts else '-'}  ({len(ts)} mnd)", flush=True)
    except Exception as e:
        print(s, "feilet", e)
