"""Kombinasjonsmodell: momentum + innsidekjøp, med få og store handler.

Regler (se config.yaml -> model):
  * Univers: aksjer på Oslo Børs/Expand/Growth med kurs > 1 kr og > 2 MNOK daglig omsetning.
  * Momentum: kursutvikling siste 12 måneder, utenom siste måned, omregnet til
    persentil 0–100 innenfor universet.
  * Innsidepoeng: selskapets innsidescore (0–100) fra rangeringen.
  * Modellscore = momentum-persentil + 50 × innsidescore/100 − 10 ved netto innsidesalg.
  * Handler bare ved kvartalsslutt (mars, juni, september, desember), dagen etter.
  * Antall aksjer N = porteføljeverdi / minstebeløp (10 000 kr), maks 8. Da utgjør
    minstekurtasjen (29 kr) under 0,3 % av hver handel.
  * En aksje beholdes så lenge den er blant de 2N beste (buffer), slik at det blir få bytter.
  * Månedlig sparing går i et indeksfond (ingen kurtasje) og brukes til kjøp ved neste kvartalsslutt.
"""

from __future__ import annotations

import bisect
from collections import Counter
import calendar
import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import yaml

from .prices import yahoo_symbol
from .scoring import rank_companies
from .store import Store

DEFAULTS = {
    "weight_insider": 50,
    "net_sell_penalty": 10,
    "lookback_days": 252,
    "skip_days": 21,
    "min_avg_daily_value": 2_000_000,
    "min_price": 1.0,
    "rebalance_months": [3, 6, 9, 12],
    "max_positions": 8,
    "min_position": 10_000,
    "buffer": 2,
    "monthly_saving": 7_500,
    "deposit_day": 29,            # dag i måneden sparebeløpet overføres (lønningsdag)
    "brokerage_pct": 0.0015,
    "brokerage_min": 29,
    "spread_pct": 0.003,
    "ask_filter": True,
    "ask_growth_from": "2027-01-01",
    "ask_overrides": {},
    "parking": "global",          # global | osebx
    "fund_fee": 0.002,
}

EEA = set("AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE IS LI NO".split())


def model_cfg(cfg: dict) -> dict:
    m = dict(DEFAULTS)
    m.update(cfg.get("model") or {})
    return m


def fee(amount: float, m: dict) -> float:
    return max(m["brokerage_min"], m["brokerage_pct"] * amount) + m["spread_pct"] * amount


class Universe:
    """Kurser for alle aksjer (renset), med raske oppslag på dato."""

    def __init__(self, store: Store, cfg: dict):
        self.cfg = cfg
        bench = {d: c for d, c, _ in store.prices(cfg["benchmark"])}
        # Før OSEBX-serien hos Yahoo starter (2013) skjøtes den med OBX (fra 2004)
        obx = {d: c for d, c, _ in store.prices("OBX.OL")}
        if bench and obx:
            first = min(bench)
            joint = next((d for d in sorted(obx) if d >= first and d in bench), None)
            if joint:
                k = bench[joint] / obx[joint]
                for d, c in obx.items():
                    if d < first:
                        bench[d] = c * k
        self.bench = bench
        self.bdays = sorted(bench)
        self.px: dict[str, dict[str, tuple[float, float]]] = {}
        for (sym,) in store.conn.execute("SELECT DISTINCT symbol FROM prices WHERE symbol LIKE '%.OL' AND symbol <> ?",
                                         (cfg["benchmark"],)):
            rows = store.prices(sym)
            if len(rows) > 260:
                self.px[sym] = {d: (c, v) for d, c, v in rows}
        self._drop_index_only_days()
        self.instruments = store.instruments()
        self.markets = store.issuer_markets()
        upd = next(iter(self.instruments.values()), {}).get("updated") if self.instruments else None
        # Aksjer som ikke står på dagens liste er avnotert: med i historikken, ikke kjøpbare nå
        self.live_from = (date.fromisoformat(upd) - timedelta(days=30)).isoformat() if upd else None
        # Parkeringsfond: globalt (ACWI omregnet til NOK) eller OSEBX
        m = model_cfg(cfg)
        self.parking_name = "OSEBX-indeksfond"
        self.park = dict(self.bench)
        if m["parking"] == "global":
            acwi = {d: c for d, c, _ in store.prices("ACWI")}
            fx = {d: c for d, c, _ in store.prices("USDNOK=X")}
            # Før ACWI (2008): MSCI World prisindeks + ca. 2 % utbytte per år, skjøtet inn
            msci = {d: c for d, c, _ in store.prices("^990100-USD-STRD")}
            if acwi and msci:
                first = min(acwi)
                joint = next((d for d in sorted(msci) if d >= first and d in acwi), None)
                if joint:
                    d0 = date.fromisoformat(joint)
                    for d, c in msci.items():
                        if d < first:
                            yrs = (d0 - date.fromisoformat(d)).days / 365.25
                            acwi[d] = c * (acwi[joint] / msci[joint]) / (1.02 ** yrs)
            if acwi and fx:
                ka, kf = sorted(acwi), sorted(fx)
                park = {}
                for d in self.bdays:
                    ia, i_f = bisect.bisect_right(ka, d) - 1, bisect.bisect_right(kf, d) - 1
                    if ia >= 0 and i_f >= 0:
                        park[d] = acwi[ka[ia]] * fx[kf[i_f]]
                recent = [d for d in self.bdays if d >= "2021-01-01"]  # krav: komplette data i nyere tid
                if recent and all(d in park for d in recent):
                    # Før globale data finnes (lenge før testperioden) brukes OSEBX-serien skalert
                    first = min(park)
                    scale = park[first] / self.bench[first]
                    self.park = {d: park.get(d) or self.bench[d] * scale for d in self.bdays}
                    self.parking_name = "globalt indeksfond"

    def _drop_index_only_days(self) -> None:
        """Fjern dager der indeksen har kurs, men (nesten) ingen aksjer har det.

        Yahoo legger av og til inn en indekskurs på dager børsen er stengt (f.eks. julaften 2026).
        Uten dette blir en slik dag «siste handelsdag», og hele kandidatlisten blir tom.
        """
        if len(self.px) < 20:
            return
        n = Counter(d for p in self.px.values() for d in p)
        ok: list[str] = []
        for d in self.bdays:
            ref = sorted(n[x] for x in ok[-20:])
            if not ref or n[d] >= 0.5 * ref[len(ref) // 2]:
                ok.append(d)
        self.bench = {d: self.bench[d] for d in ok}
        self.bdays = ok

    def ask_ok(self, sym: str, d: str) -> bool:
        """Kan aksjen ligge på aksjesparekonto (EØS-selskap, og Growth først fra angitt dato)?"""
        m = model_cfg(self.cfg)
        if not m["ask_filter"]:
            return True
        ticker = sym[:-3] if sym.endswith(".OL") else sym
        if ticker in (m["ask_overrides"] or {}):
            return bool(m["ask_overrides"][ticker])
        i = self.instruments.get(ticker)
        if not i:
            # Ikke på dagens liste = avnotert. Ikke kjøpbar nå; i historikken brukes markedsplass fra Newsweb.
            if self.live_from is not None and d >= self.live_from:
                return False
            mk = self.markets.get(ticker, "")
            growth = "MERK" in mk and "XOSL" not in mk and "XOAX" not in mk
            return not (growth and d < str(m["ask_growth_from"]))
        if (i.get("isin") or "")[:2] not in EEA:
            return False
        if "Growth" in (i.get("market") or "") and d < str(m["ask_growth_from"]):
            return False
        return True

    def price(self, sym: str, d: str) -> float | None:
        x = self.px.get(sym, {}).get(d)
        return x[0] if x else None

    def last_price(self, sym: str, d: str) -> float | None:
        p = self.px.get(sym)
        if not p:
            return None
        i = bisect.bisect_right(self.bdays, d) - 1
        for j in range(i, max(i - 10, -1), -1):
            if self.bdays[j] in p:
                return p[self.bdays[j]][0]
        return None

    def momentum(self, sym: str, d: str, m: dict) -> float | None:
        i = bisect.bisect_right(self.bdays, d) - 1
        if i - m["lookback_days"] < 0:
            return None
        p0 = self.price(sym, self.bdays[i - m["lookback_days"]])
        p1 = self.price(sym, self.bdays[i - m["skip_days"]])
        pn = self.price(sym, d)
        if not p0 or not p1 or not pn or pn < m["min_price"]:
            return None
        window = [self.px[sym].get(self.bdays[j]) for j in range(max(0, i - 19), i + 1)]
        vals = [c * v for x in window if x for c, v in [x]]
        if not vals or sum(vals) / len(vals) < m["min_avg_daily_value"]:
            return None
        return p1 / p0 - 1


@dataclass
class Candidate:
    symbol: str
    ticker: str
    name: str
    momentum: float
    momentum_pct: float
    insider: float
    net_selling: bool
    score: float
    reasons: tuple = ()


def rank(universe: Universe, trades: list[dict], d: str, cfg: dict, names: dict[str, str] | None = None,
         price_rows=None) -> list[Candidate]:
    m = model_cfg(cfg)
    # Momentum-persentil måles mot hele børsen; ASK-filteret brukes etterpå (testet: mer stabilt)
    moms = sorted((mo, s) for s in universe.px if (mo := universe.momentum(s, d, m)) is not None)
    if len(moms) < 2:
        return []
    pct = {s: 100 * i / (len(moms) - 1) for i, (_, s) in enumerate(moms)}
    mom = {s: mo for mo, s in moms}
    dd = date.fromisoformat(d)
    visible = [t for t in trades if t["trade_date"] <= d
               and (dd - date.fromisoformat(t["trade_date"])).days <= cfg["ranking_window_days"]]
    rows = price_rows or (lambda s: [])
    ins = {}
    for c in rank_companies(visible, dd, cfg, rows, history=visible, score_cache={}):
        ins[yahoo_symbol(c.issuer_sign, cfg.get("symbol_overrides"))] = (
            c.score, c.sell_value > c.buy_value, c.issuer_name, tuple(c.reasons[:3]), tuple(c.warnings[:2]))
    out = []
    for s, p in pct.items():
        if not universe.ask_ok(s, d):
            continue
        i_sc, net_sell, nm, why, warn = ins.get(s, (0.0, False, None, (), ()))
        score = p + m["weight_insider"] * i_sc / 100 - (m["net_sell_penalty"] if net_sell else 0)
        ticker = s[:-3] if s.endswith(".OL") else s
        out.append(Candidate(s, ticker, nm or (names or {}).get(ticker, ticker), mom[s], p, i_sc, net_sell, score,
                             why + warn))
    out.sort(key=lambda c: -c.score)
    return out


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(y, month, day)


def _closed(d: date) -> bool:
    """Oslo Børs stengt: helg, jul/nyttår, 1. og 17. mai, påske, Kr. himmelfart, 2. pinsedag."""
    if d.weekday() >= 5:
        return True
    if (d.month, d.day) in {(1, 1), (5, 1), (5, 17), (12, 24), (12, 25), (12, 26), (12, 31)}:
        return True
    e = _easter(d.year)
    return d in {e - timedelta(days=3), e - timedelta(days=2), e + timedelta(days=1),
                 e + timedelta(days=39), e + timedelta(days=50)}


def last_trading_day(y: int, mo: int) -> date:
    last = date(y, mo, calendar.monthrange(y, mo)[1])
    while _closed(last):
        last -= timedelta(days=1)
    return last


def is_rebalance_signal_day(d: date, m: dict) -> bool:
    """Siste handelsdag i en rebalanseringsmåned (signaldag; handel neste handelsdag)."""
    return d.month in m["rebalance_months"] and d == last_trading_day(d.year, d.month)


def next_rebalance(d: date, m: dict) -> date:
    y, mo = d.year, d.month
    for _ in range(13):
        if mo in m["rebalance_months"]:
            last = last_trading_day(y, mo)
            if last >= d:
                return last
        mo += 1
        if mo > 12:
            mo, y = 1, y + 1
    return d


def target_count(value: float, m: dict) -> int:
    return max(1, min(m["max_positions"], int(value // m["min_position"])))


def orders(cands: list[Candidate], holdings: dict[str, float], fund_value: float, cash: float,
           prices: dict[str, float], m: dict) -> dict:
    """Konkrete kjøp/salg for en portefølje, etter modellens regler."""
    hold_value = {t: n * prices.get(t, 0) for t, n in holdings.items()}
    total = fund_value + cash + sum(hold_value.values())
    n = target_count(total, m)
    ranked = [c.ticker for c in cands]
    keep = set(ranked[: int(n * m["buffer"])])
    sells = [{"ticker": t, "shares": holdings[t], "value": hold_value[t]} for t in holdings if t not in keep]
    kept = [t for t in holdings if t in keep]
    available = fund_value + cash + sum(s["value"] for s in sells)
    target = total / n
    buys = []
    for c in cands:
        if len(kept) + len(buys) >= n:
            break
        if c.ticker in holdings:
            continue
        amount = min(target, available)
        if amount < m["min_position"]:
            break
        price = prices.get(c.ticker)
        fee = max(m["brokerage_min"], amount * m["brokerage_pct"])  # kurtasjen må også få plass i beløpet
        buys.append({"ticker": c.ticker, "name": c.name, "amount": amount,
                     "shares": math.floor((amount - fee) / price) if price else None, "price": price})
        available -= amount
    return {"n": n, "total": total, "target": target, "sells": sells, "keep": kept, "buys": buys,
            "left_in_fund": available}


def simulate(store: Store, cfg: dict, universe: Universe, start: str, end: str) -> dict:
    """Spareplan med modellens regler: månedlig sparing i indeksfond, kvartalsvis handel."""
    m = model_cfg(cfg)
    trades = sorted(store.trades(), key=lambda t: t["trade_date"])
    names = issuer_names(store)
    rows_cache: dict[str, list] = {}

    def rows(s):
        if s not in rows_cache:
            rows_cache[s] = store.prices(s)
        return rows_cache[s]

    days = [d for d in universe.bdays if start <= d <= end]
    B = universe.park
    units, sh, log = 0.0, {}, []
    flows, values, unit_val, index_units, index_val = [], [], [], 0.0, []
    tw_units = 0.0  # tidsvektet: andeler i strategien
    pending = None
    costs = 0.0
    for i, d in enumerate(days):
        if i:
            units *= 1 - m["fund_fee"] / 252
            index_units *= 1 - m["fund_fee"] / 252
        val = units * B[d] + sum(n * (universe.last_price(s, d) or 0) for s, n in sh.items())
        if i == 0 or d[:7] != days[i - 1][:7]:
            nav = val / tw_units if tw_units else 1.0
            tw_units += m["monthly_saving"] / nav
            units += m["monthly_saving"] / B[d]
            index_units += m["monthly_saving"] / B[d]
            flows.append((d, -m["monthly_saving"]))
            val += m["monthly_saving"]
        if pending is not None:
            V = val
            n = target_count(V, m)
            ranked = [c.symbol for c in pending]
            keep = set(ranked[: int(n * m["buffer"])])
            for s in list(sh):
                if s not in keep:
                    p = universe.last_price(s, d) or 0
                    v = sh[s] * p
                    f = fee(v, m)
                    units += (v - f) / B[d]
                    costs += f
                    buy = next((x for x in reversed(log) if x["symbol"] == s and x["action"] == "buy"), None)
                    log.append({"date": d, "action": "sell", "symbol": s, "amount": v,
                                "ret": (v / buy["amount"] - 1) if buy else None})
                    del sh[s]
            target = V / n
            for c in pending:
                if len(sh) >= n:
                    break
                if c.symbol in sh:
                    continue
                p = universe.price(c.symbol, d)
                if not p:
                    continue
                amt = min(target, units * B[d])
                if amt < m["min_position"]:
                    break
                f = fee(amt, m)
                units -= amt / B[d]
                costs += f
                sh[c.symbol] = (amt - f) / p
                log.append({"date": d, "action": "buy", "symbol": c.symbol, "name": c.name, "amount": amt,
                            "momentum": c.momentum, "insider": c.insider})
            pending = None
        if i + 1 < len(days) and days[i + 1][:7] != d[:7] and int(d[5:7]) in m["rebalance_months"]:
            pending = rank(universe, trades, d, cfg, names=names, price_rows=rows)
        val = units * B[d] + sum(n * (universe.last_price(s, d) or 0) for s, n in sh.items())
        values.append(val)
        unit_val.append(val / tw_units if tw_units else 1.0)
        index_val.append(index_units * B[d])
    flows.append((days[-1], values[-1]))
    return {"days": days, "values": values, "nav": unit_val, "index_values": index_val,
            "flows": flows, "log": log, "costs": costs, "holdings": {s: n for s, n in sh.items()}}


def xirr(flows: list[tuple[str, float]]) -> float:
    d0 = date.fromisoformat(flows[0][0])

    def npv(r):
        return sum(cf / (1 + r) ** ((date.fromisoformat(d) - d0).days / 365.25) for d, cf in flows)

    lo, hi = -0.9, 3.0
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if npv(mid) > 0 else (lo, mid)
    return mid


def issuer_names(store: Store) -> dict[str, str]:
    return {r[0]: r[1] for r in store.conn.execute(
        "SELECT issuer_sign, issuer_name FROM messages GROUP BY issuer_sign")}


def load_portfolio(path: Path) -> dict | None:
    if not path.exists():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data.setdefault("holdings", {})
    data["holdings"] = {str(k).upper(): float(v) for k, v in (data["holdings"] or {}).items()}
    data["index_fund_value"] = float(data.get("index_fund_value") or 0)
    data["cash"] = float(data.get("cash") or 0)
    t = data.get("deposits_through")
    data["deposits_through"] = str(t)[:10] if t else None
    return data


# ---------------------------------------------------------------------------
# Nettside: anbefaling + historisk test
# ---------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html><html lang="no"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="apple-mobile-web-app-title" content="Innsideradar"><meta name="theme-color" content="#1f5f8b">
<title>Innsideradar – neste handledag {{ fmt_date(next_reb) }}</title>
<style>
.viz-root{color-scheme:light;--bg:#f6f6f3;--surface-1:#fff;--text-primary:#191919;--text-secondary:#66665f;--line:#e4e3de;--grid:#ecebe6;
--series-1:#257de0;--bench:#8a8a85;--buy:#1e7a46;--buy-bg:#eaf6ef;--sell:#b3401a;--sell-bg:#fbeee8;--keep-bg:#f1f1ee;--accent:#1f5f8b;--hero:#16486b;--hero-fg:#fff}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;--bg:#141413;--surface-1:#1e1e1d;--text-primary:#efefef;--text-secondary:#a0a09a;--line:#2d2d2b;--grid:#2a2a28;
--series-1:#338ced;--bench:#8b8b85;--buy:#4cc783;--buy-bg:#16271d;--sell:#f08a64;--sell-bg:#2e1c15;--keep-bg:#232321;--accent:#6fb0dd;--hero:#173a55;--hero-fg:#fff}}
*{box-sizing:border-box}body{margin:0}
.viz-root{background:var(--bg);color:var(--text-primary);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;min-height:100vh}
main{max-width:760px;margin:0 auto;padding:18px 16px 60px}a{color:var(--accent);text-decoration:none}
.brand{margin-bottom:12px}.brand b{font-size:20px;display:block}.brand span{font-size:13px;color:var(--text-secondary)}
.hero{background:var(--hero);color:var(--hero-fg);border-radius:16px;padding:18px 18px 16px}
.hero .lab{font-size:13px;opacity:.8;text-transform:uppercase;letter-spacing:.05em}.hero .date{font-size:30px;font-weight:750;line-height:1.15;margin:2px 0}
.hero .cd{font-size:15px;opacity:.9}.hero .status{display:inline-block;margin-top:10px;font-size:13px;background:rgba(255,255,255,.16);padding:3px 10px;border-radius:99px}
.steps{margin:14px 0 0;padding:0;list-style:none;font-size:14px}.steps li{display:flex;gap:10px;padding:6px 0;border-top:1px solid rgba(255,255,255,.15)}
.steps li b{min-width:92px;opacity:.85}
h2{font-size:17px;margin:26px 0 10px;display:flex;align-items:center;gap:8px}h2 .cnt{font-size:13px;font-weight:500;color:var(--text-secondary)}
.pill{font-size:12px;font-weight:700;padding:2px 9px;border-radius:99px;letter-spacing:.03em}
.pill.buy{background:var(--buy-bg);color:var(--buy)}.pill.sell{background:var(--sell-bg);color:var(--sell)}.pill.keep{background:var(--keep-bg);color:var(--text-secondary)}
.order{background:var(--surface-1);border:1px solid var(--line);border-left:4px solid var(--line);border-radius:12px;padding:12px 14px;margin:8px 0}
.order.buy{border-left-color:var(--buy)}.order.sell{border-left-color:var(--sell)}
.order .top{display:flex;justify-content:space-between;gap:10px;align-items:baseline}.order .nm{font-weight:650}.order .tk{color:var(--text-secondary);font-size:13px}
.order .amt{font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}.order .sub{font-size:13px;color:var(--text-secondary);margin-top:3px}
.why{margin:6px 0 0;padding-left:16px;font-size:13px;color:var(--text-secondary)}.why li{margin:1px 0}
.empty{background:var(--surface-1);border:1px dashed var(--line);border-radius:12px;padding:12px 14px;color:var(--text-secondary);font-size:14px}
.banner{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:12px 14px;font-size:14px;margin-top:12px}
.btn{display:inline-block;margin-top:8px;padding:7px 12px;border-radius:8px;background:var(--accent);color:#fff;font-size:14px;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-size:12px;color:var(--text-secondary);font-weight:600;text-transform:uppercase;letter-spacing:.03em}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.tk{color:var(--text-secondary);font-size:12px}
tr.zone-buy td:first-child{box-shadow:inset 3px 0 var(--buy)}tr.zone-keep td:first-child{box-shadow:inset 3px 0 var(--line)}
.zone-label td{background:var(--bg);font-size:12px;color:var(--text-secondary);font-weight:600;padding:5px 6px}
.scroll{overflow-x:auto;background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:2px 8px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.tile{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:12px 14px}.tile .k{font-size:13px;color:var(--text-secondary)}
.tile .v{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums}.tile .s{font-size:13px;color:var(--text-secondary)}
.card{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:12px;margin-top:10px;position:relative}#plot{width:100%;overflow:hidden}#plot svg{display:block;max-width:100%}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:var(--text-secondary);margin:0 0 6px}
.legend i{display:inline-block;width:16px;border-top:2px solid;vertical-align:middle;margin-right:6px}
.axis text{fill:var(--text-secondary);font-size:11px}.gridl{stroke:var(--grid)}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:13px;display:none;white-space:nowrap;box-shadow:0 4px 14px rgba(0,0,0,.12)}
.tip i{display:inline-block;width:10px;height:2px;margin-right:6px;vertical-align:middle}
.pos{color:var(--buy)}.neg{color:var(--sell)}
.chg-sel{font:inherit;font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.03em;color:var(--accent);background:transparent;border:1px solid var(--line);border-radius:6px;padding:2px 4px;cursor:pointer}
.note{font-size:13px;color:var(--text-secondary);border-left:3px solid var(--line);padding:4px 12px;margin-top:22px}.note li{margin:3px 0}
details{margin-top:10px}summary{cursor:pointer;color:var(--accent);font-size:14px}
.seg{display:flex;background:var(--surface-1);border:1px solid var(--line);border-radius:10px;padding:3px;gap:3px}
.seg button{flex:1;border:0;background:transparent;color:var(--text-primary);font:inherit;font-size:14px;font-weight:600;padding:7px 0;border-radius:7px;cursor:pointer}
.seg button.on{background:var(--accent);color:#fff}
.runbar{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--text-secondary);margin:-6px 0 12px;flex-wrap:wrap}
.dot{width:8px;height:8px;border-radius:50%;background:var(--bench);display:inline-block}.dot.ok{background:var(--buy)}.dot.run{background:#e0a020;animation:pulse 1s infinite}.dot.err{background:var(--sell)}
@keyframes pulse{50%{opacity:.3}}
.mini{border:1px solid var(--line);background:var(--surface-1);color:var(--accent);font:inherit;font-size:13px;font-weight:600;padding:4px 10px;border-radius:8px;cursor:pointer}
.mini.hl{background:var(--accent);color:#fff;border-color:var(--accent)}
.act{margin-top:8px;border:1px solid var(--line);background:var(--bg);color:var(--text-primary);font:inherit;font-size:13px;font-weight:600;padding:6px 10px;border-radius:8px;cursor:pointer}
.order.buy .act{border-color:var(--buy);color:var(--buy)}.order.sell .act{border-color:var(--sell);color:var(--sell)}
.steps .act{margin:4px 0 0;background:rgba(255,255,255,.15);color:#fff;border-color:rgba(255,255,255,.4)}
.pf{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.pf label{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 0;font-size:14px}
.pf input,.dlg input{font:inherit;font-size:15px;padding:6px 8px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text-primary);width:140px;text-align:right}
.pf .row{display:flex;gap:8px;align-items:center;padding:4px 0}.pf .row input.tk-in{width:90px;text-align:left;text-transform:uppercase}
.pf input,.dlg input{box-sizing:border-box}.pf .row input.n-in{flex:1;width:auto;min-width:0}.pf .rm{border:0;background:none;color:var(--sell);font-size:18px;cursor:pointer}
.ov-top{display:flex;justify-content:space-between;align-items:flex-start}.ov-k{font-size:13px;color:var(--text-secondary)}
.ov-total{font-size:28px;font-weight:700;line-height:1.2;font-variant-numeric:tabular-nums}
.ov-row{display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-top:1px solid var(--line);font-size:15px}.ov-row:first-child{margin-top:8px}
.ov-row b{font-variant-numeric:tabular-nums;white-space:nowrap}.ov-row small{display:block;font-size:12px;color:var(--text-secondary)}
.ov-note{font-size:13px;color:var(--text-secondary);border-top:1px solid var(--line);padding-top:8px}.ov-note.warn{color:var(--text-primary);font-weight:600;margin-top:8px}
#pf-panel{border-top:1px solid var(--line);margin-top:10px;padding-top:8px}
.btnrow{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}.btn2{border:0;border-radius:8px;padding:8px 14px;font:inherit;font-size:14px;font-weight:600;cursor:pointer;background:var(--accent);color:#fff}
.btn2.sec{background:var(--bg);color:var(--text-primary);border:1px solid var(--line)}
.dlg-bg{position:fixed;inset:0;background:rgba(0,0,0,.45);display:none;align-items:flex-end;justify-content:center;z-index:20}
.dlg{background:var(--surface-1);width:100%;max-width:520px;border-radius:16px 16px 0 0;padding:16px 18px 22px}
.dlg h3{margin:0 0 4px;font-size:17px}.dlg p{margin:0 0 10px;font-size:13px;color:var(--text-secondary)}
.dlg label{display:flex;justify-content:space-between;align-items:center;padding:6px 0;font-size:14px}
.toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:#222;color:#fff;padding:9px 14px;border-radius:10px;font-size:14px;display:none;z-index:30;max-width:92%}
.conn{font-size:14px}.conn ol{padding-left:18px;margin:6px 0}.conn li{margin:3px 0}
</style></head><body class="viz-root"><main>
<div class="brand"><b>Innsideradar</b><span>Momentum + innsidekjøp · kursdata til og med {{ fmt_date(as_of) }}</span></div>
<div class="runbar"><span class="dot" id="run-dot"></span><span id="run-status">Siden ble laget {{ generated_label }}</span>{% if repo %}<button class="mini" id="run-now">Kjør modellen nå</button>{% endif %}</div>

<section class="hero">
 <div class="lab">{{ 'Handledag' if trade_now else 'Neste handledag' }}</div>
 <div class="date">{{ weekday(trade_day) }} {{ fmt_date(trade_day) }}</div>
 <div class="cd">{% if trade_now %}Gjennomfør ordrene under i dag.{% elif days_left == 1 %}I morgen{% else %}Om {{ days_left }} dager{% endif %}</div>
 <div class="status">{% if trade_now %}Endelige ordre{% elif days_left <= 7 %}Snart – ordrene kan fortsatt endre seg litt{% else %}Foreløpige ordre – listen oppdateres daglig{% endif %}</div>
 <ul class="steps">
  {% if need_from_fund > 0 %}<li><b>{{ 'Snarest' if prep_late else fmt_short(prep_day) }}</b><span>Selg ca. {{ kr(need_from_fund) }} i indeksfondet. Pengene kan bruke 1–5 virkedager.{% if repo %}<br><button class="act" data-kind="fund" data-amount="{{ need_from_fund|round|int }}">Registrer fondssalg</button>{% endif %}</span></li>{% endif %}
  {% if planned %}{% set dp = planned[0] %}<li><b>{{ fmt_short(dp.date) }}</b><span>Overfør {{ kr(dp.amount) }} til Nordnet. {% if dp.to == 'cash' %}La pengene stå som kontanter til handledagen.{% else %}Kjøp indeksfond for dem.{% endif %}{% if repo %}<br><button class="act" data-kind="deposit" data-to="{{ dp.to }}" data-date="{{ dp.date.isoformat() }}" data-amount="{{ dp.amount|round|int }}">Registrer innskudd</button>{% endif %}</span></li>{% endif %}
  <li><b>{{ fmt_short(trade_day) }}</b><span>{% if od.sells %}Selg {{ od.sells|length }}, kjøp{% else %}Kjøp{% endif %} {{ od.buys|length }} aksje{{ 'r' if od.buys|length != 1 }} (limitordre). Oppdater porteføljen etterpå.</span></li>
  <li><b>Hver måned</b><span>Overfør {{ kr(saving) }} den {{ m.deposit_day }}. Kjøp indeksfond for dem, unntatt i {{ months }}: da venter pengene til handledagen.</span></li>
 </ul>
</section>

{% if repo %}
<h2>Min portefølje</h2>
<div class="pf" id="pf">
 <div class="ov-top"><div><div class="ov-k">Totalt</div><div class="ov-total" id="ov-total">{{ kr(pf_total) }}</div></div><button class="mini" id="ov-edit" aria-expanded="false">Endre</button></div>
 <div id="ov-rows"></div>
 <div class="ov-note" id="ov-note"></div>
 <div class="ov-note warn" id="ov-stale" style="display:none">Endret etter siste kjøring. Trykk «Kjør modellen nå» for å oppdatere ordrene.</div>
 <div id="pf-panel" style="display:none">
 <div id="pf-conn" class="conn" style="display:none">
  <b>Koble til GitHub (én gang)</b> – da kan du registrere handler og oppdatere porteføljen her, og starte modellen.
  <ol>
   <li>Åpne <a href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noopener">github.com → Fine-grained token</a>.</li>
   <li>Navn: <i>innsideradar</i>, utløp: 1 år, Repository access: <i>Only select repositories</i> → <i>{{ repo }}</i>.</li>
   <li>Permissions → Repository: <i>Contents: Read and write</i> og <i>Actions: Read and write</i>. Trykk <i>Generate token</i>.</li>
   <li>Kopier tokenet og lim det inn her. Det lagres bare i denne nettleseren.</li>
  </ol>
  <label>Token <input id="tok" type="password" placeholder="github_pat_..." style="width:62%;text-align:left"></label>
  <div class="btnrow"><button class="btn2" id="tok-save">Koble til</button></div>
 </div>
 <div id="pf-edit">
  <label>Indeksfond (kr) <input id="pf-fund" inputmode="numeric"></label>
  <label>Kontanter (kr) <input id="pf-cash" inputmode="numeric"></label>
  <div style="font-size:13px;color:var(--text-secondary);margin-top:6px">Aksjer (ticker og antall)</div>
  <div id="pf-rows"></div>
  <label id="dep-row" style="display:none"><span id="dep-lab"></span><input type="checkbox" id="dep-inc" checked style="width:22px;height:22px"></label>
  <div class="btnrow"><button class="btn2 sec" id="pf-add">+ Legg til aksje</button><button class="btn2" id="pf-save">Lagre portefølje</button></div>
  <div style="font-size:12px;color:var(--text-secondary);margin-top:8px" id="pf-meta"></div>
 </div>
</div>
</div>
{% endif %}

{% if example %}
<div class="banner">Du har ikke lagt inn porteføljen din ennå. Ordrene under er et <b>eksempel med {{ kr(od.total) }}</b>.
<br><a class="btn" href="{{ edit_url }}">Legg inn porteføljen</a></div>
{% endif %}

<h2><span class="pill buy">KJØP</span> Anbefalt kjøpt <span class="cnt">{{ od.buys|length }}</span></h2>
{% for b in od.buys %}{% set c = cand[b.ticker] %}
<div class="order buy">
 <div class="top"><div><span class="nm">{{ b.name }}</span> <span class="tk">{{ b.ticker }}</span></div><div class="amt">{{ kr(b.amount) }}</div></div>
 <div class="sub">{% if b.shares %}ca. {{ b.shares }} aksjer à {{ nok_price(b.price) }} · {% endif %}#{{ c.rank }} på listen · score {{ "%.0f"|format(c.score) }}</div>
 <ul class="why"><li>Kurs siste 12 mnd: {{ pct(c.momentum) }} (bedre enn {{ "%.0f"|format(c.momentum_pct) }} % av børsen)</li>
 {% for r in c.reasons[:2] %}<li>{{ r }}</li>{% endfor %}{% if not c.reasons %}<li>Ingen innsidekjøp siste {{ window }} dager</li>{% endif %}</ul>
 {% if repo and not example %}<button class="act" data-kind="buy" data-ticker="{{ b.ticker }}" data-name="{{ b.name }}" data-shares="{{ b.shares or '' }}" data-amount="{{ b.amount|round|int }}">✓ Registrer kjøp</button>{% endif %}
</div>{% else %}<div class="empty">Ingen nye kjøp {{ 'nå' if trade_now else 'denne gangen' }}{% if od.total < min_pos %} – porteføljen må være minst {{ kr(min_pos) }} før første kjøp{% endif %}.</div>{% endfor %}

<h2><span class="pill sell">SELG</span> Anbefalt solgt <span class="cnt">{{ od.sells|length }}</span></h2>
{% for s in od.sells %}{% set c = cand.get(s.ticker) %}
<div class="order sell">
 <div class="top"><div><span class="nm">{{ names.get(s.ticker, s.ticker) }}</span> <span class="tk">{{ s.ticker }}</span></div><div class="amt">{{ "%.0f"|format(s.shares) }} aksjer</div></div>
 <div class="sub">ca. {{ kr(s.value) }} · {% if c %}#{{ c.rank }} på listen – utenfor de {{ keep_n }} beste{% else %}oppfyller ikke lenger kravene (likviditet/kurs){% endif %}</div>
 {% if repo %}<button class="act" data-kind="sell" data-ticker="{{ s.ticker }}" data-name="{{ names.get(s.ticker, s.ticker) }}" data-shares="{{ s.shares|round|int }}" data-amount="{{ s.value|round|int }}">✓ Registrer salg</button>{% endif %}
</div>{% else %}<div class="empty">{{ 'Ingen salg – du eier ingen aksjer ennå.' if not holdings else 'Ingen salg – alle aksjene dine er fortsatt blant de ' ~ keep_n ~ ' beste.' }}</div>{% endfor %}

{% if od.keep %}
<h2><span class="pill keep">BEHOLD</span> Beholdes <span class="cnt">{{ od.keep|length }}</span></h2>
{% for t in od.keep %}{% set c = cand.get(t) %}<div class="order"><div class="top"><div><span class="nm">{{ names.get(t, t) }}</span> <span class="tk">{{ t }}</span></div><div class="tk">#{{ c.rank if c else '–' }}</div></div></div>{% endfor %}
{% endif %}

<p style="font-size:13px;color:var(--text-secondary);margin-top:10px">{{ 'Ventet portefølje på handledagen' if planned else 'Portefølje' }} {{ kr(od.total) }} → {{ od.n }} aksje{{ 'r' if od.n != 1 }} à ca. {{ kr(od.target) }}. Igjen i indeksfondet etter handel: {{ kr(od.left_in_fund) }}. {% if not example %}<a href="{{ edit_url }}">Oppdater portefølje</a>{% endif %}</p>

{% if repo %}
<div class="dlg-bg" id="dlg-bg"><div class="dlg">
 <h3 id="dlg-title"></h3><p id="dlg-text"></p>
 <label id="dlg-tk-row">Ticker <input id="dlg-tk" style="text-transform:uppercase"></label>
 <label id="dlg-n-row">Antall aksjer <input id="dlg-n" inputmode="numeric"></label>
 <label>Beløp (kr) <input id="dlg-amt" inputmode="numeric"></label>
 <div class="btnrow"><button class="btn2" id="dlg-ok">Lagre</button><button class="btn2 sec" id="dlg-cancel">Avbryt</button></div>
</div></div>
<div class="toast" id="toast"></div>
{% endif %}

<h2>Listen akkurat nå</h2>
<div class="scroll"><table>
<tr><th>#</th><th>Selskap</th><th class="n"><select id="chg-sel" class="chg-sel" aria-label="Kursendring for periode">
 <option value="m">Modell</option><option value="d1">I dag</option><option value="w1">1 uke</option><option value="m1">1 mnd</option><option value="m3">3 mnd</option><option value="m6">6 mnd</option><option value="m12">12 mnd</option></select></th><th class="n">Innside</th><th class="n">Score</th></tr>
<tr class="zone-label"><td colspan="5">Kjøpssone – de {{ od.n }} beste</td></tr>
{% for c in top %}{% if loop.index == od.n + 1 %}<tr class="zone-label"><td colspan="5">Beholdsone – aksjer du eier, beholdes til og med #{{ keep_n }}</td></tr>{% endif %}
{% if loop.index == keep_n + 1 %}<tr class="zone-label"><td colspan="5">Utenfor – selges hvis du eier dem</td></tr>{% endif %}
<tr class="{{ 'zone-buy' if loop.index <= od.n else ('zone-keep' if loop.index <= keep_n else '') }}"><td>{{ loop.index }}</td>
<td>{{ c.name }} <span class="tk">{{ c.ticker }}</span>{% if c.net_selling %}<br><span class="tk neg">netto innsidesalg</span>{% endif %}{% if c.ticker in holdings %}<br><span class="tk">du eier</span>{% endif %}</td>
{% set r = rets.get(c.ticker, {}) %}<td class="n chg"{% for k, v in r.items() %} data-{{ k }}="{{ pct(v) }}"{% endfor %} data-m="{{ pct(c.momentum) }}">{{ pct(c.momentum) }}</td><td class="n">{{ "%.0f"|format(c.insider) if c.insider else "–" }}</td><td class="n"><b>{{ "%.0f"|format(c.score) }}</b></td></tr>{% endfor %}
</table></div>
<p style="font-size:12px;color:var(--text-secondary);margin:6px 0 0" id="chg-note">«Modell» er kursendringen modellen rangerer på: siste 12 måneder, men uten den siste måneden (det gir mer stabile signaler).</p>

<h2>Historisk test</h2>
<div class="seg" id="seg">{% for p in periods %}<button data-k="{{ p.key }}" class="{{ 'on' if p.key == default_period }}">{{ p.label }}</button>{% endfor %}</div>
<p id="h-sub" style="margin:8px 0 10px;font-size:14px;color:var(--text-secondary)"></p>
<div class="tiles">
 <div class="tile"><div class="k">Med modellen</div><div class="v" id="t-model"></div><div class="s" id="t-model-s"></div></div>
 <div class="tile"><div class="k">Bare {{ parking_name }}</div><div class="v" id="t-index"></div><div class="s" id="t-index-s"></div></div>
 <div class="tile"><div class="k">Innbetalt</div><div class="v" id="t-contrib"></div><div class="s" id="t-trades"></div></div>
 <div class="tile"><div class="k">Største fall</div><div class="v" id="t-mdd"></div><div class="s" id="t-mdd-s"></div></div>
</div>
<div class="card" id="chart">
 <div class="legend"><span><i style="border-color:var(--series-1)"></i>Modellen</span><span><i style="border-color:var(--bench);border-top-style:dashed"></i>Bare {{ parking_name }}</span></div>
 <div id="plot"></div><div class="tip" id="tip"></div>
</div>
<details><summary>År for år</summary><div class="scroll" style="margin-top:8px"><table>
<thead><tr><th>År</th><th class="n">Modellen</th><th class="n">{{ parking_name|capitalize }}</th></tr></thead><tbody id="yearly"></tbody>
</table></div></details>
<details><summary id="trades-sum">Alle handler i perioden</summary><div class="scroll" style="margin-top:8px"><table>
<thead><tr><th>Dato</th><th></th><th>Aksje</th><th class="n">Beløp</th><th class="n">Resultat</th></tr></thead><tbody id="trades"></tbody>
</table></div></details>

<div class="note"><b>Slik virker modellen</b><ul>
<li><b>Score</b> = momentum (kursutvikling siste 12 mnd utenom siste måned, som persentil 0–100) + inntil {{ m.weight_insider }} poeng for innsidekjøp − {{ m.net_sell_penalty }} ved netto innsidesalg. Bare aksjer over {{ m.min_price|int }} kr med mer enn {{ kr(m.min_avg_daily_value) }} i daglig omsetning.</li>
<li><b>Handler kun fire ganger i året</b>, første handelsdag etter siste handelsdag i {{ months }}.</li>
<li><b>Antall aksjer</b> = porteføljeverdi / {{ kr(min_pos) }}, maks {{ m.max_positions }}. En aksje du eier, beholdes så lenge den er blant de {{ m.buffer|int }} × N beste. Aksjer fylles ikke opp eller trimmes.</li>
<li><b>Sparing</b> går i et {{ parking_name }} (ingen kurtasje) og brukes ved neste handledag. Ha fond og aksjer på samme aksjesparekonto (ASK).</li>
<li><b>Bare ASK-aksjer:</b> Selskaper hjemmehørende utenfor EØS er utelatt{% if growth_blocked %}, og Euronext Growth-aksjer tas først med fra {{ fmt_date(m.ask_growth_from) }}{% endif %}.</li>
<li><b>Data:</b> Innsidemeldinger fra Newsweb og kurser fra Yahoo Finance{% if data_from %} fra {{ data_from }}{% endif %}. Før 2008 er det globale fondet anslått med MSCI World (pluss ca. 2 % utbytte i året), og før 2013 er OSEBX erstattet med OBX. ASK og Euronext Growth fantes ikke hele perioden, men filteret er brukt som om det gjaldt.</li>
<li><b>Forbehold:</b> Jo lenger tilbake, jo flere avnoterte og konkursrammede selskaper mangler i kursdataene. Det trekker særlig 10- og 20-årstallene opp. Noen få aksjer med svært stor oppgang betyr mye. Modellen faller mer enn indeksen i dårlige perioder. Historisk avkastning er ingen garanti, og dette er ikke investeringsråd.</li></ul></div>
{% if repo %}<details style="margin-top:14px"><summary>Innstillinger</summary><div class="btnrow"><button class="btn2 sec" id="tok-forget">Koble fra GitHub på denne enheten</button></div></details>{% endif %}
</main>
<script>
(function(){
 const P = {{ data_json }};
 const plot = document.getElementById('plot'), tip = document.getElementById('tip'), card = document.getElementById('chart'), NS = 'http://www.w3.org/2000/svg';
 const kr = v => Math.round(v).toLocaleString('nb-NO') + ' kr';
 const pc = (v, sign = true) => v === null || v === undefined ? '' : ((sign && v > 0 ? '+' : '') + (v * 100).toFixed(1).replace('.', ',').replace('-', '−') + ' %');
 const $ = id => document.getElementById(id);
 let D = null;
 function el(t, a, p){ const e = document.createElementNS(NS, t); for (const k in a) e.setAttribute(k, a[k]); if (p) p.appendChild(e); return e; }
 function draw(){
  plot.innerHTML = '';
  const S = [['a','var(--series-1)','','Modellen'],['b','var(--bench)','5 4',P.parking]];
  const W = Math.floor(plot.getBoundingClientRect().width), nar = W < 500, H = nar ? 240 : 300, L = 46, R = nar ? 50 : 60, T = 10, B = 24, pw = W - L - R, ph = H - T - B, n = D.days.length;
  const hi = Math.max(...D.a, ...D.b) * 1.05;
  const x = i => L + i * pw / (n - 1), y = v => T + (hi - v) / hi * ph;
  const svg = el('svg', {width: W, height: H}, plot), g = el('g', {'class': 'axis'}, svg);
  const step = [10000,20000,25000,50000,100000,200000,250000,500000,1000000,2000000,2500000,5000000].find(s => hi / s <= 5);
  for (let v = 0; v < hi; v += step) { el('line', {'class': 'gridl', x1: L, x2: W - R, y1: y(v), y2: y(v)}, g); el('text', {x: L - 6, y: y(v) + 4, 'text-anchor': 'end'}, g).textContent = (v >= 1e6 ? (v/1e6).toLocaleString('nb-NO') + ' M' : (v/1000) + 'k'); }
  const years = [...new Set(D.days.map(d => d.slice(0,4)))], every = Math.ceil(years.length / (nar ? 5 : 8));
  const MN = ['jan','feb','mar','apr','mai','jun','jul','aug','sep','okt','nov','des'];
  if (n < 600) {  // korte perioder: noen få måneder som etiketter
   [0.1, 0.5, 0.9].forEach(f => { const i = Math.round(f * (n - 1)), d = D.days[i]; el('text', {x: x(i), y: H - 6, 'text-anchor': 'middle'}, g).textContent = MN[+d.slice(5,7) - 1] + ' ' + d.slice(2,4); });
  } else {
   const seen = {}; D.days.forEach((d, i) => { const yr = d.slice(0,4); if (i > 0 && !seen[yr] && d.slice(5,7) === '01' && years.indexOf(yr) % every === 0) { seen[yr] = 1; el('text', {x: x(i), y: H - 6, 'text-anchor': 'middle'}, g).textContent = yr; } });
  }
  S.slice().reverse().forEach(([k, c, dash]) => el('path', {d: 'M' + D[k].map((v, i) => x(i).toFixed(1) + ',' + y(v).toFixed(1)).join(' L'), fill: 'none', stroke: c, 'stroke-width': 2, 'stroke-dasharray': dash}, svg));
  const used = []; S.forEach(([k]) => { let ey = y(D[k][n-1]); while (used.some(u => Math.abs(u - ey) < 14)) ey += 14; used.push(ey);
   const v = D[k][n-1]; el('text', {x: L + pw + 5, y: ey + 4, 'font-size': nar ? 10.5 : 12, 'font-weight': 600, fill: 'var(--text-primary)'}, svg).textContent = v >= 1e6 ? (v/1e6).toFixed(1).replace('.', ',') + ' M' : Math.round(v/1000) + 'k'; });
  const xh = el('line', {y1: T, y2: H - B, stroke: 'var(--text-secondary)', opacity: 0}, svg);
  const dots = S.map(([k, c]) => el('circle', {r: 4, fill: c, stroke: 'var(--surface-1)', 'stroke-width': 2, opacity: 0}, svg));
  const hit = el('rect', {x: L, y: T, width: pw, height: ph, fill: 'transparent'}, svg);
  function show(ev){ const e = ev.touches ? ev.touches[0] : ev, r = svg.getBoundingClientRect();
   let i = Math.round((e.clientX - r.left - L) / pw * (n - 1)); i = Math.max(0, Math.min(n - 1, i));
   xh.setAttribute('x1', x(i)); xh.setAttribute('x2', x(i)); xh.setAttribute('opacity', .5);
   S.forEach(([k], j) => { dots[j].setAttribute('cx', x(i)); dots[j].setAttribute('cy', y(D[k][i])); dots[j].setAttribute('opacity', 1); });
   tip.innerHTML = '<div style="color:var(--text-secondary)">' + D.days[i] + ' · innbetalt ' + kr(D.c[i]) + '</div>' + S.map(([k, c, d, lab]) => '<div><i style="background:' + c + '"></i>' + lab + ' <b>' + kr(D[k][i]) + '</b></div>').join('');
   tip.style.display = 'block'; const cr = card.getBoundingClientRect(), px = r.left - cr.left + x(i);
   let left = px + 14; if (left + tip.offsetWidth > cr.width - 4) left = px - tip.offsetWidth - 14; tip.style.left = Math.max(4, left) + 'px'; tip.style.top = '36px'; }
  function hide(){ tip.style.display = 'none'; xh.setAttribute('opacity', 0); dots.forEach(d => d.setAttribute('opacity', 0)); }
  hit.addEventListener('mousemove', show); hit.addEventListener('mouseleave', hide);
  hit.addEventListener('touchstart', show, {passive: true}); hit.addEventListener('touchmove', show, {passive: true}); hit.addEventListener('touchend', () => setTimeout(hide, 1500));
 }
 function select(k){
  D = P.periods[k];
  document.querySelectorAll('#seg button').forEach(b => b.classList.toggle('on', b.dataset.k === k));
  $('h-sub').textContent = 'Spar ' + kr(P.saving) + ' i måneden fra ' + D.start_label + ', med alle regler, kurtasje og spread' + (D.limited ? ' (data finnes bare fra ' + D.start_label + ')' : '') +
   (D.n_universe < 80 ? '. NB: Ved start hadde bare ' + D.n_universe + ' aksjer kursdata (avnoterte selskaper mangler), så resultatet er trolig for godt.' : '');
  const big = v => v >= 1e6 ? (v / 1e6).toFixed(2).replace('.', ',') + ' mill. kr' : kr(v);
  const rate = (fin, irr) => k === '1' ? pc(fin / D.contrib - 1) + ' gevinst på innskuddene' : pc(irr) + ' per år';
  $('t-model').textContent = big(D.final_model); $('t-model-s').textContent = rate(D.final_model, D.irr_model);
  $('t-index').textContent = big(D.final_index); $('t-index-s').textContent = rate(D.final_index, D.irr_index);
  $('t-contrib').textContent = big(D.contrib); $('t-trades').textContent = D.n_buys + ' kjøp · ' + D.n_sells + ' salg';
  $('t-mdd').textContent = pc(D.mdd_model); $('t-mdd-s').textContent = P.parking + ': ' + pc(D.mdd_index);
  $('yearly').innerHTML = D.yearly.map(([y, a, b]) => '<tr><td>' + y + '</td><td class="n ' + (a > 0 ? 'pos' : 'neg') + '">' + pc(a) + '</td><td class="n ' + (b > 0 ? 'pos' : 'neg') + '">' + pc(b) + '</td></tr>').join('');
  $('trades-sum').textContent = 'Alle handler i perioden (' + D.trades.length + ')';
  $('trades').innerHTML = D.trades.slice().reverse().map(t => '<tr><td style="white-space:nowrap">' + t[0] + '</td><td>' + (t[1] === 'buy' ? 'Kjøp' : 'Salg') + '</td><td>' + t[2] + '</td><td class="n">' + kr(t[3]) + '</td><td class="n ' + ((t[4] || 0) > 0 ? 'pos' : 'neg') + '">' + (t[4] === null ? '' : pc(t[4])) + '</td></tr>').join('');
  draw();
 }
 document.querySelectorAll('#seg button').forEach(b => b.addEventListener('click', () => select(b.dataset.k)));
 select(P.default);
 let t; window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(draw, 150); });
})();
</script>
<script>
(function(){
 const sel = document.getElementById('chg-sel'); if (!sel) return;
 const note = document.getElementById('chg-note');
 const apply = () => { const k = sel.value;
  document.querySelectorAll('td.chg').forEach(td => { const v = td.dataset[k] || '–'; td.textContent = v; td.classList.toggle('neg', v.startsWith('-') || v.startsWith('−')); });
  note.style.display = k === 'm' ? '' : 'none';
  try { localStorage.setItem('ir_chg', k); } catch(e){} };
 try { const k = localStorage.getItem('ir_chg'); if (k && sel.querySelector('option[value="' + k + '"]')) sel.value = k; } catch(e){}
 sel.addEventListener('change', apply); apply();
})();
</script>
{% if repo %}<script>
(function(){
 const REPO = {{ repo_json }}, WF = 'innsideradar.yml', EMBED = {{ pf_json }}, QUOTES = {{ quotes_json }}, MINPOS = {{ min_pos }}, MAXPOS = {{ m.max_positions }}, DEP = {{ dep_json }};
 const $ = id => document.getElementById(id);
 const store = { get(k){ try { return localStorage.getItem(k); } catch(e){ return null; } }, set(k, v){ try { localStorage.setItem(k, v); } catch(e){} }, del(k){ try { localStorage.removeItem(k); } catch(e){} } };
 let token = store.get('ir_token'), sha = null, PF = null;
 const toast = (msg, ms = 3500) => { const t = $('toast'); t.textContent = msg; t.style.display = 'block'; clearTimeout(toast._t); toast._t = setTimeout(() => t.style.display = 'none', ms); };
 const num = v => { const x = parseFloat(String(v).replace(/\s/g, '').replace(',', '.')); return isNaN(x) ? 0 : x; };
 const kr = v => Math.round(v).toLocaleString('nb-NO') + ' kr';
 async function api(path, opts = {}){
  const h = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'};
  if (token) h['Authorization'] = 'Bearer ' + token;
  if (opts.body) h['Content-Type'] = 'application/json';
  const r = await fetch('https://api.github.com/repos/' + REPO + path, {...opts, headers: h, cache: 'no-store'});
  if (!r.ok && r.status !== 204) { let m = r.status + ''; try { m += ' ' + (await r.json()).message; } catch(e){} throw new Error(m); }
  return r.status === 204 ? null : r.json();
 }
 // ---------- YAML (enkelt format for portfolio.yaml)
 function parseYaml(txt){
  const pf = {index_fund_value: 0, cash: 0, holdings: {}}; let inH = false;
  txt.split('\n').forEach(line => {
   const l = line.replace(/#.*$/, '').replace(/\s+$/, ''); if (!l.trim()) return;
   const m = l.match(/^(\s*)([A-Za-z0-9_.\-]+)\s*:\s*(.*)$/); if (!m) return;
   const [, ind, key, val] = m;
   if (!ind.length) {
    inH = key === 'holdings';
    if (key === 'holdings' && val.trim().startsWith('{')) {
     val.replace(/[{}]/g, '').split(',').forEach(p => { const [a, b] = p.split(':'); if (a && a.trim()) pf.holdings[a.trim().toUpperCase()] = num(b); });
    } else if (key === 'deposits_through') pf[key] = /^\d{4}-\d\d-\d\d/.test(val) ? val.slice(0, 10) : null;
    else if (key !== 'holdings') pf[key] = num(val);
   } else if (inH) pf.holdings[key.toUpperCase()] = num(val);
  });
  return pf;
 }
 function toYaml(pf){
  const h = Object.entries(pf.holdings).filter(([t, n]) => t && n > 0);
  return '# Din portefølje – oppdateres fra nettsiden eller her.\n' +
   '# index_fund_value: verdien av indeksfondet (parkeringsplassen), cash: ledige penger, holdings: ticker: antall aksjer\n\n' +
   'index_fund_value: ' + Math.round(pf.index_fund_value) + '\n' + 'cash: ' + Math.round(pf.cash) + '\n' +
   (pf.deposits_through ? '# deposits_through: innskudd til og med denne datoen er med i tallene over\ndeposits_through: ' + pf.deposits_through + '\n' : '') + '\n' +
   (h.length ? 'holdings:\n' + h.map(([t, n]) => '  ' + t + ': ' + Math.round(n)).join('\n') + '\n' : 'holdings: {}\n');
 }
 const b64d = s => decodeURIComponent(escape(atob(s.replace(/\n/g, ''))));
 const b64e = s => btoa(unescape(encodeURIComponent(s)));
 async function loadPF(){
  try { const r = await api('/contents/portfolio.yaml?ref=main'); sha = r.sha; PF = parseYaml(b64d(r.content)); }
  catch(e){ PF = PF || JSON.parse(JSON.stringify(EMBED)); }
  renderPF();
 }
 async function savePF(msg, rerun = true){
  if (!token) { showConn(); toast('Koble til GitHub først'); return false; }
  try {
   if (!sha) { const r = await api('/contents/portfolio.yaml?ref=main'); sha = r.sha; }
   const r = await api('/contents/portfolio.yaml', {method: 'PUT', body: JSON.stringify({message: msg, content: b64e(toYaml(PF)), sha, branch: 'main'})});
   sha = r.content.sha; renderPF();
   toast(rerun ? 'Lagret ✓ – oppdaterer modellen' : 'Lagret ✓ – trykk «Kjør modellen nå» når du er ferdig, så oppdateres anbefalingene', rerun ? 3500 : 6000);
   if (rerun) runNow(true); else { const rn = $('run-now'); if (rn) rn.classList.add('hl'); }
   return true;
  } catch(e){ toast('Kunne ikke lagre: ' + e.message, 6000); if (String(e.message).startsWith('409')) { sha = null; } return false; }
 }
 // ---------- porteføljeskjema
 function renderPF(){
  if (!PF) return;
  $('pf-fund').value = Math.round(PF.index_fund_value); $('pf-cash').value = Math.round(PF.cash);
  const rows = $('pf-rows'); rows.innerHTML = '';
  Object.entries(PF.holdings).forEach(([t, n]) => addRow(t, n));
  if (!Object.keys(PF.holdings).length) rows.innerHTML = '<div style="font-size:13px;color:var(--text-secondary);padding:4px 0" id="pf-none">Ingen aksjer ennå.</div>';
  renderOverview();
  $('pf-meta').textContent = token ? 'Koblet til GitHub · lagres i portfolio.yaml' : 'Ikke koblet til GitHub';
 }
 const iso = d => d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
 const short = s => +s.slice(8) + '.' + +s.slice(5, 7) + '.';
 function planned(pf){
  const out = [], from = pf.deposits_through || iso(new Date()); let y = +from.slice(0, 4), m = +from.slice(5, 7);
  for (let i = 0; i < 24; i++) {
   const d = iso(new Date(y, m - 1, Math.min(DEP.day, new Date(y, m, 0).getDate())));
   if (d >= DEP.trade) break;
   if (d > from) out.push(d);
   if (++m > 12) { m = 1; y++; }
  }
  return out;
 }
 function renderOverview(){
  const box = $('ov-rows'); box.innerHTML = ''; let total = PF.index_fund_value + PF.cash;
  const row = (name, sub, val) => { const d = document.createElement('div'); d.className = 'ov-row';
   const l = document.createElement('span'), b = document.createElement('b'); l.textContent = name;
   if (sub) { const sm = document.createElement('small'); sm.textContent = sub; l.appendChild(sm); }
   b.textContent = val; d.append(l, b); box.appendChild(d); };
  row('Indeksfond', '', kr(PF.index_fund_value)); row('Kontanter', '', kr(PF.cash));
  const hs = Object.entries(PF.holdings);
  hs.forEach(([t, n]) => { const q = QUOTES[t], v = q && q[1] ? q[1] * n : null; if (v) total += v;
   row(q ? q[0] : t, Math.round(n) + ' aksjer' + (v ? ' à ' + q[1].toLocaleString('nb-NO', {maximumFractionDigits: 2}) + ' kr' : ''), v ? kr(v) : 'mangler kurs'); });
  if (!hs.length) row('Aksjer', '', 'Ingen ennå');
  $('ov-total').textContent = kr(total);
  const plan = planned(PF); plan.forEach(d => row('Fast innskudd ' + short(d), d <= iso(new Date()) ? 'ikke registrert ennå' : 'planlagt', '+ ' + kr(DEP.amount)));
  total += plan.length * DEP.amount;
  if (plan.length) row('Ventet på handledagen ' + short(DEP.trade), '', kr(total));
  const due = plan.filter(d => d <= iso(new Date())).pop(); $('dep-row').style.display = due ? 'flex' : 'none';
  if (due) { $('dep-inc').dataset.date = due; $('dep-lab').textContent = 'Innskuddet ' + short(due) + ' er med i tallene'; }
  const slots = Math.min(MAXPOS, Math.floor(total / MINPOS));
  $('ov-note').textContent = slots < 1 ? 'Mangler ' + kr(MINPOS - total) + ' før modellen foreslår første aksjekjøp (minst ' + kr(MINPOS) + ').' : 'Stor nok til ' + slots + (slots === 1 ? ' aksje' : ' ulike aksjer') + ' i alt (minst ' + kr(MINPOS) + ' i hver).';
  const key = p => JSON.stringify([p.deposits_through || null, Math.round(p.index_fund_value), Math.round(p.cash), Object.entries(p.holdings).map(([t, n]) => [String(t).toUpperCase(), +n]).sort()]);
  $('ov-stale').style.display = key(PF) === key(EMBED) ? 'none' : '';
 }
 function panel(open){ $('pf-panel').style.display = open ? '' : 'none'; $('ov-edit').textContent = open ? 'Lukk' : 'Endre'; $('ov-edit').setAttribute('aria-expanded', open); }
 $('ov-edit').onclick = () => panel($('pf-panel').style.display === 'none');
 function addRow(t = '', n = ''){
  const none = $('pf-none'); if (none) none.remove();
  const d = document.createElement('div'); d.className = 'row';
  d.innerHTML = '<input class="tk-in" placeholder="TICKER" value="' + t + '"><input class="n-in" inputmode="numeric" placeholder="antall" value="' + (n === '' ? '' : Math.round(n)) + '"><button class="rm" title="Fjern">×</button>';
  d.querySelector('.rm').onclick = () => d.remove();
  $('pf-rows').appendChild(d);
 }
 function readForm(){
  PF.index_fund_value = num($('pf-fund').value); PF.cash = num($('pf-cash').value); PF.holdings = {};
  document.querySelectorAll('#pf-rows .row').forEach(r => { const t = r.querySelector('.tk-in').value.trim().toUpperCase(), n = num(r.querySelector('.n-in').value); if (t && n > 0) PF.holdings[t] = (PF.holdings[t] || 0) + n; });
 }
 $('pf-add').onclick = () => addRow();
 $('pf-save').onclick = () => { readForm(); if ($('dep-row').style.display !== 'none' && $('dep-inc').checked) PF.deposits_through = $('dep-inc').dataset.date; savePF('Portefølje oppdatert fra nettsiden', false); };
 // ---------- tilkobling
 function showConn(){ $('pf-conn').style.display = 'block'; panel(true); $('pf').scrollIntoView({behavior: 'smooth'}); }
 if (!token) $('pf-conn').style.display = 'block';
 $('tok-save').onclick = async () => {
  token = $('tok').value.trim(); if (!token) return;
  try { await api(''); store.set('ir_token', token); $('pf-conn').style.display = 'none'; toast('Koblet til ✓'); loadPF(); }
  catch(e){ token = null; toast('Tokenet virket ikke: ' + e.message, 6000); }
 };
 const fg = $('tok-forget'); if (fg) fg.onclick = () => { store.del('ir_token'); token = null; showConn(); renderPF(); toast('Koblet fra'); };
 // ---------- registrer handler
 let pending = null;
 document.querySelectorAll('.act').forEach(b => b.addEventListener('click', () => {
  const k = b.dataset.kind; pending = {kind: k, ticker: b.dataset.ticker || '', to: b.dataset.to, date: b.dataset.date};
  $('dlg-title').textContent = k === 'buy' ? 'Registrer kjøp' : k === 'sell' ? 'Registrer salg' : k === 'deposit' ? 'Registrer innskudd' : 'Registrer fondssalg';
  $('dlg-text').textContent = k === 'buy' ? (b.dataset.name + ' – juster til det du faktisk kjøpte. Beløpet trekkes fra kontanter, deretter fra fondet.') :
   k === 'sell' ? (b.dataset.name + ' – juster til det du faktisk solgte. Beløpet legges til kontanter.') : k === 'deposit' ? (pending.to === 'cash' ? 'Beløpet legges til kontanter.' : 'Beløpet legges til indeksfondet, siden du kjøper fond for det.') : 'Beløpet flyttes fra indeksfondet til kontanter.';
  $('dlg-tk-row').style.display = k === 'fund' || k === 'deposit' ? 'none' : 'flex'; $('dlg-n-row').style.display = k === 'fund' || k === 'deposit' ? 'none' : 'flex';
  $('dlg-tk').value = pending.ticker; $('dlg-n').value = b.dataset.shares || ''; $('dlg-amt').value = b.dataset.amount || '';
  $('dlg-bg').style.display = 'flex';
 }));
 $('dlg-cancel').onclick = () => { $('dlg-bg').style.display = 'none'; };
 $('dlg-ok').onclick = async () => {
  if (!PF) await loadPF();
  const t = $('dlg-tk').value.trim().toUpperCase(), n = num($('dlg-n').value), amt = num($('dlg-amt').value);
  if (pending.kind === 'buy') {
   if (!t || n <= 0) return toast('Fyll inn ticker og antall');
   PF.holdings[t] = (PF.holdings[t] || 0) + n;
   const fromCash = Math.min(PF.cash, amt); PF.cash -= fromCash; PF.index_fund_value = Math.max(0, PF.index_fund_value - (amt - fromCash));
  } else if (pending.kind === 'sell') {
   if (!t || n <= 0) return toast('Fyll inn ticker og antall');
   const left = (PF.holdings[t] || 0) - n; if (left > 0) PF.holdings[t] = left; else delete PF.holdings[t];
   PF.cash += amt;
  } else if (pending.kind === 'deposit') {
   if (pending.to === 'cash') PF.cash += amt; else PF.index_fund_value += amt;
   PF.deposits_through = pending.date;
  } else {
   PF.index_fund_value = Math.max(0, PF.index_fund_value - amt); PF.cash += amt;
  }
  $('dlg-bg').style.display = 'none';
  const msg = pending.kind === 'buy' ? 'Kjøpt ' + n + ' ' + t : pending.kind === 'sell' ? 'Solgt ' + n + ' ' + t : pending.kind === 'deposit' ? 'Innskudd ' + kr(amt) : 'Solgt fond for ' + kr(amt);
  if (await savePF(msg + ' (registrert fra nettsiden)', false)) document.querySelectorAll('.act').forEach(b => { if (b.dataset.kind === pending.kind && (b.dataset.ticker || '') === (pending.ticker || '')) { b.textContent = '✓ Registrert'; b.disabled = true; } });
 };
 // ---------- kjørestatus og kjør nå
 const dot = $('run-dot'), st = $('run-status');
 const when = iso => { const d = new Date(iso); return d.toLocaleDateString('nb-NO', {day: 'numeric', month: 'short'}) + ' kl. ' + d.toLocaleTimeString('nb-NO', {hour: '2-digit', minute: '2-digit'}); };
 let watching = false, startedAt = 0;
 async function status(){
  try {
   const r = await api('/actions/workflows/' + WF + '/runs?per_page=1');
   const run = r.workflow_runs[0]; if (!run) return;
   const running = run.status !== 'completed';
   dot.className = 'dot ' + (running ? 'run' : run.conclusion === 'success' ? 'ok' : 'err');
   st.textContent = running ? 'Modellen kjører nå (startet ' + when(run.created_at) + ') …' :
    'Sist kjørt ' + when(run.updated_at) + (run.conclusion === 'success' ? '' : ' – feilet') ;
   if (watching && !running && new Date(run.created_at).getTime() >= startedAt - 60000) {
    watching = false; st.textContent = 'Ferdig – laster oppdatert side …';
    setTimeout(() => location.replace(location.pathname + '?t=' + Date.now()), 25000);
   }
   if (running || watching) setTimeout(status, 15000);
  } catch(e){ /* ikke kritisk */ }
 }
 async function runNow(silent){
  if (!token) { showConn(); toast('Koble til GitHub først'); $('pf').scrollIntoView({behavior: 'smooth'}); return; }
  try {
   await api('/actions/workflows/' + WF + '/dispatches', {method: 'POST', body: JSON.stringify({ref: 'main', inputs: {action: 'run', period: 'weekly'}})});
   startedAt = Date.now(); watching = true; dot.className = 'dot run'; st.textContent = 'Starter modellen …';
   if (!silent) toast('Modellen er startet – siden oppdateres om noen minutter');
   setTimeout(status, 8000);
  } catch(e){ toast('Kunne ikke starte: ' + e.message, 6000); }
 }
 const rn = $('run-now'); if (rn) rn.onclick = () => runNow(false);
 status(); loadPF();
})();
</script>{% endif %}</body></html>"""

MONTH_NAMES = ["januar", "februar", "mars", "april", "mai", "juni", "juli", "august", "september",
               "oktober", "november", "desember"]
WEEKDAYS = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"]


def _yearly(series: list[float], days: list[str]) -> dict[str, float]:
    out = {}
    for y in sorted({d[:4] for d in days}):
        ix = [i for i, d in enumerate(days) if d[:4] == y]
        out[y] = series[ix[-1]] / series[ix[0] - 1 if ix[0] else 0] - 1
    return out


def _mdd(series: list[float]) -> float:
    peak, mdd = series[0], 0.0
    for v in series:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return mdd


RETURN_OFFSETS = {"d1": 1, "w1": 5, "m1": 21, "m3": 63, "m6": 126, "m12": 252}


def period_returns(U: "Universe", sym: str, d: str) -> dict:
    """Kursendring for visning: i dag, 1 uke ... 12 mnd (handelsdager tilbake)."""
    out = {}
    i = bisect.bisect_right(U.bdays, d) - 1
    p1 = U.last_price(sym, d)
    for k, n in RETURN_OFFSETS.items():
        if p1 and i - n >= 0:
            p0 = U.last_price(sym, U.bdays[i - n])
            if p0:
                out[k] = p1 / p0 - 1
    return out


def _now_label() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    n = datetime.now(ZoneInfo("Europe/Oslo"))
    return f"{n.day}.{n.month}. kl. {n:%H:%M}"


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while _closed(d):
        d += timedelta(days=1)
    return d


def plan_dates(today: date, m: dict) -> dict:
    """Signaldag (siste handelsdag i kvartalet), handledag (neste handelsdag) og forberedelsesdag."""
    signal = next_rebalance(today, m)
    trade = next_trading_day(signal)
    # Hvis vi er på handledagen selv (dagen etter forrige signal), vis den
    prev_signal = None
    probe = today - timedelta(days=1)
    while _closed(probe):
        probe -= timedelta(days=1)
    if probe.month in m["rebalance_months"] and probe == last_trading_day(probe.year, probe.month):
        prev_signal = probe
    if prev_signal and today == next_trading_day(prev_signal):
        signal, trade = prev_signal, today
    prep = signal - timedelta(days=7)
    while _closed(prep):
        prep -= timedelta(days=1)
    return {"signal": signal, "trade": trade, "prep": prep, "trade_now": today == trade}


def planned_deposits(through: date, trade: date, m: dict) -> list[dict]:
    """Faste innskudd etter `through` (siste registrerte) og før handledagen.

    Innskuddet i en handelsmåned blir stående som kontanter til handledagen; de andre går i fondet.
    """
    out = []
    y, mo = through.year, through.month
    while (y, mo) <= (trade.year, trade.month):
        d = date(y, mo, min(int(m["deposit_day"]), calendar.monthrange(y, mo)[1]))
        if through < d < trade:
            out.append({"date": d.isoformat(), "amount": m["monthly_saving"],
                        "to": "cash" if mo in m["rebalance_months"] else "fund"})
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return out


PERIOD_YEARS = (1, 3, 5, 10, 20)


def history_periods(store: Store, cfg: dict, U: "Universe", as_of: str, first_trade: str) -> tuple[list, str, str]:
    """Forhåndsberegnede spareplaner for 1, 3, 5, 10 og 20 år (samme regler som modellen)."""
    from .report import fmt_date

    m = model_cfg(cfg)
    names = issuer_names(store)
    end = date.fromisoformat(as_of)
    # Tidligste meningsfulle start: 12 mnd kurshistorikk og noen måneder med innsidedata
    earliest = max(U.bdays[min(len(U.bdays) - 1, 260)], (date.fromisoformat(first_trade) + timedelta(days=60)).isoformat())
    out, cache = [], {}
    for y in PERIOD_YEARS:
        want = date(end.year - y, end.month, min(end.day, 28)).isoformat()
        start = max(want, earliest)
        start = next((d for d in U.bdays if d >= start), start)
        if start not in cache:
            cache[start] = simulate(store, cfg, U, start, as_of)
        sim = cache[start]
        days = sim["days"]
        if len(days) < 40:
            continue
        flow_days = {d for d, _ in sim["flows"][:-1]}
        contrib_series, acc = [], 0.0
        for d in days:
            if d in flow_days:
                acc += m["monthly_saving"]
            contrib_series.append(acc)
        nav, park = sim["nav"], [U.park[d] for d in days]
        ym, yb = _yearly(nav, days), _yearly(park, days)
        step = max(1, len(days) // 1200)
        ix = list(range(0, len(days), step))
        if ix[-1] != len(days) - 1:
            ix.append(len(days) - 1)
        n_univ = sum(1 for sym in U.px if U.momentum(sym, start, m) is not None)
        out.append({
            "n_universe": n_univ,
            "key": str(y), "label": f"{y} år", "limited": earliest > want, "start": start, "start_label": fmt_date(start),
            "days": [days[i] for i in ix], "a": [round(sim["values"][i]) for i in ix],
            "b": [round(sim["index_values"][i]) for i in ix], "c": [round(contrib_series[i]) for i in ix],
            "final_model": round(sim["values"][-1]), "final_index": round(sim["index_values"][-1]),
            "irr_model": xirr(sim["flows"]),
            "irr_index": xirr(sim["flows"][:-1] + [(days[-1], sim["index_values"][-1])]),
            "contrib": round(-sum(cf for _, cf in sim["flows"][:-1])),
            "n_buys": sum(t["action"] == "buy" for t in sim["log"]),
            "n_sells": sum(t["action"] == "sell" for t in sim["log"]),
            "mdd_model": _mdd(nav), "mdd_index": _mdd(park),
            "yearly": [[yy, round(ym[yy], 4), round(yb[yy], 4)] for yy in ym],
            "trades": [[t["date"], t["action"], t.get("name") or names.get(t["symbol"][:-3], t["symbol"][:-3]),
                        round(t["amount"]), None if t.get("ret") is None else round(t["ret"], 4)] for t in sim["log"]],
        })
    default = "5" if any(p["key"] == "5" for p in out) else (out[-1]["key"] if out else "1")
    return out, default, fmt_date(earliest) if earliest else ""


def build_model_page(store: Store, cfg: dict, portfolio_path: Path, repo: str | None = None,
                     today: date | None = None) -> dict | None:
    from jinja2 import Environment
    from markupsafe import Markup

    from .report import fmt_date, pct

    m = model_cfg(cfg)
    U = Universe(store, cfg)
    if not U.bdays:
        return None
    as_of = U.bdays[-1]
    first_trade = store.conn.execute("SELECT MIN(trade_date) FROM trades WHERE price > 0").fetchone()[0]
    if not first_trade:
        return None
    periods, default_period, data_from = history_periods(store, cfg, U, as_of, first_trade)
    names = issuer_names(store)
    rows_cache: dict[str, list] = {}

    def rows(s):
        if s not in rows_cache:
            rows_cache[s] = store.prices(s)
        return rows_cache[s]

    trades = sorted(store.trades(), key=lambda t: t["trade_date"])
    cands = rank(U, trades, as_of, cfg, names=names, price_rows=rows)
    cand = {}
    for i, c in enumerate(cands, 1):
        c.rank = i
        cand[c.ticker] = c
        names.setdefault(c.ticker, c.name)

    pf = load_portfolio(portfolio_path)
    prices = {c.ticker: U.price(c.symbol, as_of) or U.last_price(c.symbol, as_of) for c in cands}
    holdings = (pf or {}).get("holdings", {})
    od, example = None, False
    today = today or date.today()
    pdates = plan_dates(today, m)
    planned = []
    if pf:
        planned = planned_deposits(date.fromisoformat(pf["deposits_through"]) if pf["deposits_through"] else today,
                                   pdates["trade"], m)
    plan_cash = sum(x["amount"] for x in planned if x["to"] == "cash")
    plan_fund = sum(x["amount"] for x in planned if x["to"] == "fund")
    if pf:
        for t in holdings:
            if t not in prices:
                prices[t] = U.last_price(yahoo_symbol(t, cfg.get("symbol_overrides")), as_of) or 0
        od = orders(cands, holdings, pf["index_fund_value"] + plan_fund, pf["cash"] + plan_cash, prices, m)
    if not od or od["total"] <= 0:
        od = orders(cands, {}, max(m["min_position"], 2 * m["monthly_saving"]), 0, prices, m)
        example, holdings, planned = True, {}, []
    sells_value = sum(s["value"] for s in od["sells"])
    cash = (pf or {}).get("cash", 0) + plan_cash if not example else 0
    need_from_fund = max(0.0, sum(b["amount"] for b in od["buys"]) - sells_value - cash)

    edit_url = "#pf" if repo else "portfolio.yaml"

    def kr(x):
        return f"{x:,.0f} kr".replace(",", " ")

    def nok_price(x):
        return (f"{x:,.2f}" if x < 100 else f"{x:,.0f}").replace(",", " ").replace(".", ",") + " kr" if x else "–"

    env = Environment(autoescape=True)
    env.globals.update(fmt_date=fmt_date, pct=pct, kr=kr, nok_price=nok_price,
                       weekday=lambda d: WEEKDAYS[d.weekday()],
                       fmt_short=lambda d: f"{WEEKDAYS[d.weekday()][:3].lower()} {d.day}.{d.month}.")
    data = {"periods": {p["key"]: p for p in periods}, "default": default_period,
            "parking": U.parking_name.capitalize(), "saving": m["monthly_saving"]}
    keep_n = int(od["n"] * m["buffer"])
    top_list = cands[:max(20, keep_n + 4)]
    html = env.from_string(PAGE).render(
        as_of=as_of, next_reb=pdates["signal"], trade_day=pdates["trade"], prep_day=pdates["prep"],
        trade_now=pdates["trade_now"], days_left=(pdates["trade"] - today).days,
        od=od, example=example, holdings=holdings, cand=cand, names=names, edit_url=edit_url,
        need_from_fund=need_from_fund, keep_n=keep_n, top=top_list,
        rets={c.ticker: period_returns(U, c.symbol, as_of) for c in top_list},
        min_pos=m["min_position"], saving=m["monthly_saving"], window=cfg["ranking_window_days"],
        periods=periods, default_period=default_period, data_from=data_from,
        m=m, months=", ".join(MONTH_NAMES[i - 1] for i in m["rebalance_months"]),
        parking_name=U.parking_name, growth_blocked=as_of < str(m["ask_growth_from"]) or today.isoformat() < str(m["ask_growth_from"]),
        data_json=Markup(json.dumps(data)), repo=repo, repo_json=Markup(json.dumps(repo)),
        pf_json=Markup(json.dumps({"index_fund_value": (pf or {}).get("index_fund_value", 0),
                                    "cash": (pf or {}).get("cash", 0),
                                    "deposits_through": (pf or {}).get("deposits_through"), "holdings": (pf or {}).get("holdings", {})})),
        quotes_json=Markup(json.dumps({t: [names.get(t, t), p] for t, p in prices.items() if p}).replace("<", "\\u003c")),
        pf_total=(pf or {}).get("index_fund_value", 0) + (pf or {}).get("cash", 0)
        + sum(n * (prices.get(t) or 0) for t, n in (pf or {}).get("holdings", {}).items()),
        planned=[{**x, "date": date.fromisoformat(x["date"])} for x in planned],
        prep_late=today > pdates["prep"],
        dep_json=Markup(json.dumps({"day": m["deposit_day"], "amount": m["monthly_saving"], "trade": pdates["trade"].isoformat(),
                                    "months": m["rebalance_months"]})),
        generated_label=_now_label())
    out_dir = Path(cfg["reports_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("index.html", "modell.html"):
        (out_dir / name).write_text(html, encoding="utf-8")
    return {"path": out_dir / "index.html", "orders": od, "example": example, "dates": pdates,
            "need_from_fund": need_from_fund, "top": cands[:10],
            "signal_today": is_rebalance_signal_day(today, m)}
