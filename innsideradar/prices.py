"""Kursdata fra Yahoo Finance sitt åpne chart-endepunkt.

Brukes til: kursutvikling før innsidekjøpet (kjøp etter kursfall),
gjennomsnittlig daglig omsetning (likviditet / selskapsstørrelse) og
avkastning etter signalet (oppfølging og backtest).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

import requests

log = logging.getLogger(__name__)

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
HEADERS = {"User-Agent": "Mozilla/5.0"}


def yahoo_symbol(issuer_sign: str, overrides: dict[str, str] | None = None) -> str:
    if overrides and issuer_sign in overrides:
        return overrides[issuer_sign]
    return f"{issuer_sign}.OL"


class YahooPrices:
    def __init__(self, session: requests.Session | None = None, timeout: float = 15):
        self.session = session or requests.Session()
        self.session.headers.update(HEADERS)
        self.timeout = timeout

    def history(self, symbol: str, start: date, end: date | None = None) -> list[tuple[str, float, float]]:
        """[(ISO-dato, sluttkurs, volum)] – tom liste hvis symbolet ikke finnes."""
        end = end or date.today()
        p1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
        p2 = int(datetime(end.year, end.month, end.day, 23, 59, tzinfo=timezone.utc).timestamp())
        try:
            r = self.session.get(CHART_URL.format(symbol=symbol), timeout=self.timeout,
                                 params={"period1": p1, "period2": p2, "interval": "1d",
                                         "events": "div,splits"})
            if r.status_code == 404:
                return []
            r.raise_for_status()
            result = (r.json().get("chart", {}).get("result") or [None])[0]
            if not result or not result.get("timestamp"):
                return []
            quote = result["indicators"]["quote"][0]
            adj = (result["indicators"].get("adjclose") or [{}])[0].get("adjclose")
            closes = adj or quote["close"]
            rows = []
            for ts, c, v in zip(result["timestamp"], closes, quote["volume"]):
                if c is None or c <= 0:
                    continue
                d = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
                rows.append((d, float(c), float(v or 0)))
            return rows
        except Exception as exc:
            log.warning("Kursdata feilet for %s: %s", symbol, exc)
            return []


def clean_rows(rows: list[tuple[str, float, float]], up: float = 1.8, down: float = 0.55,
               band: tuple[float, float] = (0.7, 1.43), split: bool = True) -> list[tuple[str, float, float]]:
    """Rens åpenbare feil i Yahoo-data for små selskaper.

    * Enkeltdager som spretter opp/ned og tilbake (f.eks. 11 -> 324 -> 11) fjernes.
    * Varige hopp større enn ×2,5 eller mindre enn ×0,4 på én dag behandles som en
      ujustert aksjespleis/-splitt: tidligere kurser skaleres slik at serien henger sammen.
    """
    if len(rows) < 3:
        return rows
    out = [rows[0]]
    for i in range(1, len(rows)):
        d, c, v = rows[i]
        prev = out[-1][1]
        nxt = rows[i + 1][1] if i + 1 < len(rows) else None
        r = c / prev if prev else 1
        if nxt and (r > up or r < down) and band[0] < nxt / prev < band[1]:
            continue  # sprett og tilbake neste dag -> feil datapunkt
        if split and (r > 2.5 or r < 0.4):
            out = [(od, oc * r, ov / r if r else ov) for od, oc, ov in out]
        out.append((d, c, v))
    return out


def despike(rows: list[tuple[str, float, float]], tol: float = 0.05) -> list[tuple[str, float, float]]:
    """Medianfilter for valuta og indekser: punkter som avviker mer enn `tol` fra naboenes median erstattes."""
    from statistics import median

    closes = [c for _, c, _ in rows]
    out = []
    for i, (d, c, v) in enumerate(rows):
        nb = closes[max(0, i - 3):i] + closes[i + 1:i + 4]
        if len(nb) >= 2:
            med = median(nb)
            if med and abs(c / med - 1) > tol:
                c = med
        out.append((d, c, v))
    return out


# -- beregninger på lagrede kursserier ---------------------------------------

def _index_on_or_before(rows: list[tuple[str, float, float]], d: str) -> int | None:
    idx = None
    for i, (rd, _, _) in enumerate(rows):
        if rd <= d:
            idx = i
        else:
            break
    return idx


def _index_on_or_after(rows, d: str) -> int | None:
    for i, (rd, _, _) in enumerate(rows):
        if rd >= d:
            return i
    return None


def change_before(rows, d: str, trading_days: int = 60) -> float | None:
    """Kursendring de siste N handelsdagene før datoen (f.eks. -0.22 = -22 %)."""
    i = _index_on_or_before(rows, d)
    if i is None or i - trading_days < 0:
        return None
    then, now = rows[i - trading_days][1], rows[i][1]
    return now / then - 1 if then else None


def avg_daily_value(rows, d: str, trading_days: int = 20) -> float | None:
    """Gjennomsnittlig daglig omsetning i NOK før datoen."""
    i = _index_on_or_before(rows, d)
    if i is None:
        return None
    window = rows[max(0, i - trading_days + 1): i + 1]
    vals = [c * v for _, c, v in window if v and v > 0 and c > 0]
    return sum(vals) / len(vals) if vals else None


def forward_return(rows, d: str, trading_days: int) -> float | None:
    """Avkastning fra første sluttkurs ETTER publiseringsdagen og N handelsdager frem.

    Vi går inn dagen etter meldingen, siden meldinger ofte kommer etter børsslutt.
    """
    i = _index_on_or_after(rows, d)
    if i is None:
        return None
    if rows[i][0] == d:
        i += 1
    j = i + trading_days
    if i >= len(rows) or j >= len(rows):
        return None
    return rows[j][1] / rows[i][1] - 1


def return_between(rows, d_from: str, d_to: str) -> float | None:
    i = _index_on_or_after(rows, d_from)
    if i is not None and rows[i][0] == d_from:
        i += 1
    j = _index_on_or_before(rows, d_to)
    if i is None or j is None or j <= i or i >= len(rows):
        return None
    return rows[j][1] / rows[i][1] - 1
