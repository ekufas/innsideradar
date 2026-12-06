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
    "brokerage_pct": 0.0015,
    "brokerage_min": 29,
    "spread_pct": 0.003,
}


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
        bench = store.prices(cfg["benchmark"])
        self.bdays = [d for d, _, _ in bench]
        self.bench = {d: c for d, c, _ in bench}
        self.px: dict[str, dict[str, tuple[float, float]]] = {}
        for (sym,) in store.conn.execute("SELECT DISTINCT symbol FROM prices WHERE symbol <> ?", (cfg["benchmark"],)):
            rows = store.prices(sym)
            if len(rows) > 260:
                self.px[sym] = {d: (c, v) for d, c, v in rows}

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


def rank(universe: Universe, trades: list[dict], d: str, cfg: dict, names: dict[str, str] | None = None,
         price_rows=None) -> list[Candidate]:
    m = model_cfg(cfg)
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
        ins[yahoo_symbol(c.issuer_sign, cfg.get("symbol_overrides"))] = (c.score, c.sell_value > c.buy_value, c.issuer_name)
    out = []
    for s, p in pct.items():
        i_sc, net_sell, nm = ins.get(s, (0.0, False, None))
        score = p + m["weight_insider"] * i_sc / 100 - (m["net_sell_penalty"] if net_sell else 0)
        ticker = s[:-3] if s.endswith(".OL") else s
        out.append(Candidate(s, ticker, nm or (names or {}).get(ticker, ticker), mom[s], p, i_sc, net_sell, score))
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
        buys.append({"ticker": c.ticker, "name": c.name, "amount": amount,
                     "shares": math.floor(amount / price) if price else None, "price": price})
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
    B = universe.bench
    units, sh, log = 0.0, {}, []
    flows, values, unit_val, index_units, index_val = [], [], [], 0.0, []
    tw_units = 0.0  # tidsvektet: andeler i strategien
    pending = None
    costs = 0.0
    for i, d in enumerate(days):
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
    return data


# ---------------------------------------------------------------------------
# Nettside: anbefaling + historisk test
# ---------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html><html lang="no"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Innsideradar – modell</title>
<style>
.viz-root{color-scheme:light;--bg:#fafaf8;--surface-1:#fff;--text-primary:#191919;--text-secondary:#666;--line:#e4e3de;--grid:#ecebe6;
--series-1:#257de0;--bench:#8a8a85;--pos:#1e7a46;--neg:#b3401a;--accent:#1f5f8b;--hl:#eef5fd;--warnbg:#fff6e5}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;--bg:#161615;--surface-1:#1e1e1d;--text-primary:#efefef;--text-secondary:#9c9c9c;
--line:#2d2d2b;--grid:#2a2a28;--series-1:#338ced;--bench:#8b8b85;--pos:#4cc783;--neg:#f08a64;--accent:#6fb0dd;--hl:#1a2633;--warnbg:#2b2416}}
*{box-sizing:border-box}body{margin:0}.viz-root{background:var(--bg);color:var(--text-primary);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;min-height:100vh}
main{max-width:860px;margin:0 auto;padding:20px 16px 60px}a{color:var(--accent);text-decoration:none}
h1{font-size:23px;margin:6px 0 2px}h2{font-size:17px;margin:28px 0 10px}.sub{color:var(--text-secondary);margin:0 0 14px}
.card{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:10px 0;position:relative}
.next{background:var(--hl)}.next b{font-size:20px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.tile{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:12px 14px}.tile .k{font-size:13px;color:var(--text-secondary)}
.tile .v{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums}.tile .s{font-size:13px;color:var(--text-secondary)}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-size:12px;color:var(--text-secondary);font-weight:600;text-transform:uppercase;letter-spacing:.03em}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.pos{color:var(--pos)}.neg{color:var(--neg)}
tr.in td{background:var(--hl)}.tag{font-size:12px;color:var(--text-secondary)}.scroll{overflow-x:auto}
.order{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)}.order:last-child{border:0}
.buy b{color:var(--pos)}.sell b{color:var(--neg)}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:var(--text-secondary);margin:0 0 6px}
.legend i{display:inline-block;width:16px;border-top:2px solid;vertical-align:middle;margin-right:6px}
.axis text{fill:var(--text-secondary);font-size:11px}.gridl{stroke:var(--grid)}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:13px;display:none;white-space:nowrap;box-shadow:0 4px 14px rgba(0,0,0,.12)}
.tip i{display:inline-block;width:10px;height:2px;margin-right:6px;vertical-align:middle}
.note{font-size:13px;color:var(--text-secondary);border-left:3px solid var(--line);padding:4px 12px;margin-top:22px}.note li{margin:3px 0}
details{margin-top:10px}summary{cursor:pointer;color:var(--accent);font-size:14px}
</style></head><body class="viz-root"><main>
<a href="index.html">‹ Innsideradar</a>
<h1>Modell: momentum + innsidekjøp</h1>
<p class="sub">Få og store handler – kun ved kvartalsslutt · data per {{ fmt_date(as_of) }}</p>

<div class="card next">
 {% if signal_today %}<b>Handledag nå!</b><br>Kvartalet er slutt. Gjennomfør handlene under første handelsdag etter {{ fmt_date(next_reb) }}.
 {% else %}<b>Neste handel: {{ fmt_date(next_reb) }}</b> <span class="tag">(om {{ days_left }} dager)</span><br>
 Gjør ingenting før da. Spar månedlig i indeksfondet. Listen under er slik den ser ut i dag og kan endre seg frem mot kvartalsslutt.{% endif %}
</div>

<h2>Dine ordre {% if not signal_today %}(foreløpig){% endif %}</h2>
<div class="card">
{% if example %}
 <p style="margin:0 0 8px">Legg inn porteføljen din i <a href="{{ edit_url }}">portfolio.yaml</a>, så regner modellen ut nøyaktig hva du skal kjøpe og selge. Inntil da: <b>eksempel med {{ kr(od.total) }}</b> i indeksfondet.</p>
{% endif %}
 <div class="tag" style="margin-bottom:6px">Portefølje {{ kr(od.total) }} → {{ od.n }} aksje{{ 'r' if od.n != 1 }} à ca. {{ kr(od.target) }}</div>
 {% for s in od.sells %}<div class="order sell"><span><b>SELG</b> {{ s.ticker }}</span><span>{{ "%.0f"|format(s.shares) }} aksjer · {{ kr(s.value) }}</span></div>{% endfor %}
 {% for b in od.buys %}<div class="order buy"><span><b>KJØP</b> {{ b.name }} ({{ b.ticker }})</span><span>{% if b.shares %}{{ b.shares }} aksjer · {% endif %}{{ kr(b.amount) }}</span></div>{% endfor %}
 {% for t in od.keep %}<div class="order"><span>BEHOLD {{ t }}</span><span class="tag">fortsatt blant de {{ (od.n * buffer)|int }} beste</span></div>{% endfor %}
 {% if not od.sells and not od.buys %}<div class="order"><span>Ingen endringer.</span></div>{% endif %}
 <div class="tag" style="margin-top:6px">Igjen i indeksfondet: {{ kr(od.left_in_fund) }} · <a href="{{ edit_url }}">oppdater portefølje</a></div>
</div>

<h2>Toppliste nå</h2>
<div class="scroll"><table>
<tr><th>#</th><th>Selskap</th><th class="n">Kurs 12 mnd</th><th class="n">Innside</th><th class="n">Score</th></tr>
{% for c in top %}<tr class="{{ 'in' if loop.index <= n_now }}"><td>{{ loop.index }}</td><td>{{ c.name }} <span class="tag">{{ c.ticker }}</span>{% if c.net_selling %}<br><span class="tag neg">netto innsidesalg</span>{% endif %}</td>
<td class="n">{{ pct(c.momentum) }}</td><td class="n">{{ "%.0f"|format(c.insider) if c.insider else "–" }}</td><td class="n"><b>{{ "%.0f"|format(c.score) }}</b></td></tr>{% endfor %}
</table></div>
<p class="tag">Uthevet: de {{ n_now }} som eies med en portefølje på {{ kr(example_value) }}. En aksje du eier beholdes så lenge den er blant de {{ (n_now * buffer)|int }} beste.</p>

<h2>Historisk test: spar {{ kr(saving) }} i måneden</h2>
<p class="sub">{{ fmt_date(sim.days[0]) }} – {{ fmt_date(sim.days[-1]) }}, med kurtasje, spread og alle regler over</p>
<div class="tiles">
 <div class="tile"><div class="k">Modellen</div><div class="v">{{ kr(sim['values'][-1]) }}</div><div class="s">{{ pct(irr_model) }} per år</div></div>
 <div class="tile"><div class="k">Bare indeksfond</div><div class="v">{{ kr(sim.index_values[-1]) }}</div><div class="s">{{ pct(irr_index) }} per år</div></div>
 <div class="tile"><div class="k">Innbetalt</div><div class="v">{{ kr(contrib) }}</div><div class="s">{{ n_buys }} kjøp · {{ n_sells }} salg</div></div>
 <div class="tile"><div class="k">Kurtasje + spread</div><div class="v">{{ kr(sim.costs) }}</div><div class="s">{{ pct(sim.costs / contrib, False) }} av innbetalt</div></div>
</div>
<div class="card" id="chart">
 <div class="legend"><span><i style="border-color:var(--series-1)"></i>Modellen</span><span><i style="border-color:var(--bench);border-top-style:dashed"></i>Indeksfond (OSEBX)</span></div>
 <div id="plot"></div><div class="tip" id="tip"></div>
</div>
<div class="scroll"><table>
<tr><th>År</th><th class="n">Modellen</th><th class="n">OSEBX</th></tr>
{% for y, a, b in yearly %}<tr><td>{{ y }}</td><td class="n {{ 'pos' if a > 0 else 'neg' }}">{{ pct(a) }}</td><td class="n {{ 'pos' if b > 0 else 'neg' }}">{{ pct(b) }}</td></tr>{% endfor %}
</table></div>
<p class="tag">Årsavkastning er tidsvektet (uavhengig av når pengene ble satt inn). Største fall fra topp: modellen {{ pct(mdd_model) }}, OSEBX {{ pct(mdd_index) }}.</p>

<details><summary>Vis alle handler i testen</summary><div class="scroll"><table>
<tr><th>Dato</th><th></th><th>Aksje</th><th class="n">Beløp</th><th class="n">Resultat</th></tr>
{% for t in sim.log|reverse %}<tr><td style="white-space:nowrap">{{ t.date }}</td><td>{{ 'Kjøp' if t.action == 'buy' else 'Salg' }}</td><td>{{ t.get('name') or names.get(t.symbol[:-3], t.symbol[:-3]) }}</td>
{% set r = t.get('ret') %}<td class="n">{{ kr(t.amount) }}</td><td class="n {{ 'pos' if (r or 0) > 0 else 'neg' }}">{{ pct(r) if r is not none else '' }}</td></tr>{% endfor %}
</table></div></details>

<div class="note"><b>Reglene</b><ul>
<li>Score = momentum-persentil (kurs siste 12 mnd utenom siste måned) + {{ m.weight_insider }} × innsidescore/100, minus {{ m.net_sell_penalty }} ved netto innsidesalg. Bare aksjer over {{ m.min_price|int }} kr med mer enn {{ kr(m.min_avg_daily_value) }} omsatt per dag.</li>
<li>Handler kun ved slutten av {{ months }}. Kjøp/salg gjøres første handelsdag etter.</li>
<li>Antall aksjer = porteføljeverdi / {{ kr(m.min_position) }}, maks {{ m.max_positions }}. Minstebeløpet gjør at kurtasjen blir under 0,3 % per handel.</li>
<li>Månedlig sparing går i et indeksfond (ingen kurtasje) og brukes til kjøp ved neste kvartalsslutt.</li>
<li><b>Forbehold:</b> Testen er kort (2021–2026) og noen få aksjer med svært stor oppgang betyr mye. Selskaper som er avnotert mangler i kursdataene, noe som trekker resultatet opp.
Modellen kan falle mye mer enn indeksen underveis. Historisk avkastning er ingen garanti. Ikke investeringsråd.</li></ul></div>
</main>
<script>
(function(){
 const D = {{ data_json }};
 const plot = document.getElementById('plot'), tip = document.getElementById('tip'), card = document.getElementById('chart'), NS = 'http://www.w3.org/2000/svg';
 const S = [['a','var(--series-1)','','Modellen'],['b','var(--bench)','5 4','Indeksfond']];
 const kr = v => Math.round(v).toLocaleString('nb-NO') + ' kr';
 function el(t, a, p){ const e = document.createElementNS(NS, t); for (const k in a) e.setAttribute(k, a[k]); if (p) p.appendChild(e); return e; }
 function draw(){
  plot.innerHTML = '';
  const W = plot.clientWidth, nar = W < 500, H = nar ? 260 : 320, L = 48, R = nar ? 70 : 84, T = 10, B = 24, pw = W - L - R, ph = H - T - B, n = D.days.length;
  const hi = Math.max(...D.a, ...D.b) * 1.05, lo = 0;
  const x = i => L + i * pw / (n - 1), y = v => T + (hi - v) / (hi - lo) * ph;
  const svg = el('svg', {width: W, height: H}, plot), g = el('g', {'class': 'axis'}, svg);
  const step = [50000,100000,200000,250000,500000,1000000].find(s => hi / s <= 6);
  for (let v = 0; v < hi; v += step) { el('line', {'class': 'gridl', x1: L, x2: W - R, y1: y(v), y2: y(v)}, g); el('text', {x: L - 6, y: y(v) + 4, 'text-anchor': 'end'}, g).textContent = (v >= 1e6 ? (v/1e6) + ' M' : (v/1000) + 'k'); }
  const seen = {}; D.days.forEach((d, i) => { const yr = d.slice(0,4); if (d.slice(5,7) === '01' && !seen[yr]) { seen[yr] = 1; el('text', {x: x(i), y: H - 6, 'text-anchor': 'middle'}, g).textContent = yr; } });
  S.slice().reverse().forEach(([k, c, dash]) => el('path', {d: 'M' + D[k].map((v, i) => x(i).toFixed(1) + ',' + y(v).toFixed(1)).join(' L'), fill: 'none', stroke: c, 'stroke-width': 2, 'stroke-dasharray': dash}, svg));
  const used = []; S.forEach(([k, c, d, lab]) => { let ey = y(D[k][n-1]); while (used.some(u => Math.abs(u - ey) < 14)) ey += 14; used.push(ey);
   el('text', {x: L + pw + 5, y: ey + 4, 'font-size': nar ? 10.5 : 12, 'font-weight': 600, fill: 'var(--text-primary)'}, svg).textContent = Math.round(D[k][n-1]/1000) + 'k'; });
  const xh = el('line', {y1: T, y2: H - B, stroke: 'var(--text-secondary)', opacity: 0}, svg);
  const dots = S.map(([k, c]) => el('circle', {r: 4, fill: c, stroke: 'var(--surface-1)', 'stroke-width': 2, opacity: 0}, svg));
  const hit = el('rect', {x: L, y: T, width: pw, height: ph, fill: 'transparent'}, svg);
  function show(ev){ const e = ev.touches ? ev.touches[0] : ev, r = svg.getBoundingClientRect();
   let i = Math.round((e.clientX - r.left - L) / pw * (n - 1)); i = Math.max(0, Math.min(n - 1, i));
   xh.setAttribute('x1', x(i)); xh.setAttribute('x2', x(i)); xh.setAttribute('opacity', .5);
   S.forEach(([k], j) => { dots[j].setAttribute('cx', x(i)); dots[j].setAttribute('cy', y(D[k][i])); dots[j].setAttribute('opacity', 1); });
   tip.innerHTML = '<div style="color:var(--text-secondary)">' + D.days[i] + ' · innbetalt ' + kr(D.c[i]) + '</div>' + S.map(([k, c, d, lab]) => '<div><i style="background:' + c + '"></i>' + lab + ' <b>' + kr(D[k][i]) + '</b></div>').join('');
   tip.style.display = 'block'; const cr = card.getBoundingClientRect(), px = r.left - cr.left + x(i);
   let left = px + 14; if (left + tip.offsetWidth > cr.width - 4) left = px - tip.offsetWidth - 14; tip.style.left = Math.max(4, left) + 'px'; tip.style.top = '40px'; }
  function hide(){ tip.style.display = 'none'; xh.setAttribute('opacity', 0); dots.forEach(d => d.setAttribute('opacity', 0)); }
  hit.addEventListener('mousemove', show); hit.addEventListener('mouseleave', hide);
  hit.addEventListener('touchstart', show, {passive: true}); hit.addEventListener('touchmove', show, {passive: true}); hit.addEventListener('touchend', () => setTimeout(hide, 1500));
 }
 draw(); let t; window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(draw, 150); });
})();
</script></body></html>"""

MONTH_NAMES = ["januar", "februar", "mars", "april", "mai", "juni", "juli", "august", "september",
               "oktober", "november", "desember"]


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


def build_model_page(store: Store, cfg: dict, portfolio_path: Path, repo: str | None = None) -> dict | None:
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
    start = (date.fromisoformat(first_trade) + timedelta(days=60)).isoformat()
    sim = simulate(store, cfg, U, start, as_of)
    names = issuer_names(store)
    rows_cache: dict[str, list] = {}

    def rows(s):
        if s not in rows_cache:
            rows_cache[s] = store.prices(s)
        return rows_cache[s]

    trades = sorted(store.trades(), key=lambda t: t["trade_date"])
    cands = rank(U, trades, as_of, cfg, names=names, price_rows=rows)

    pf = load_portfolio(portfolio_path)
    prices = {c.ticker: U.price(c.symbol, as_of) or U.last_price(c.symbol, as_of) for c in cands}
    od, example = None, False
    if pf:
        for t in pf["holdings"]:
            if t not in prices:
                prices[t] = U.last_price(yahoo_symbol(t, cfg.get("symbol_overrides")), as_of) or 0
        od = orders(cands, pf["holdings"], pf["index_fund_value"], pf["cash"], prices, m)
    if not od or od["total"] < m["min_position"]:
        # Ingen portefølje lagt inn ennå: vis et eksempel
        od = orders(cands, {}, max(m["min_position"] * 3, 30_000), 0, prices, m)
        example = True
    example_value = od["total"]
    n_now = target_count(example_value, m)

    today = date.today()
    nxt = next_rebalance(today, m)
    contrib = -sum(cf for _, cf in sim["flows"][:-1])
    contrib_series, acc, fi = [], 0.0, 0
    flow_days = {d for d, _ in sim["flows"][:-1]}
    for d in sim["days"]:
        if d in flow_days:
            acc += m["monthly_saving"]
        contrib_series.append(acc)
    nav, bench = sim["nav"], [U.bench[d] for d in sim["days"]]
    ym, yb = _yearly(nav, sim["days"]), _yearly(bench, sim["days"])
    months = ", ".join(MONTH_NAMES[i - 1] for i in m["rebalance_months"])
    edit_url = f"https://github.com/{repo}/edit/main/portfolio.yaml" if repo else "portfolio.yaml"

    def kr(x):
        return f"{x:,.0f} kr".replace(",", " ")

    env = Environment(autoescape=True)
    env.globals.update(fmt_date=fmt_date, pct=pct, kr=kr)
    data = {"days": sim["days"], "a": [round(v) for v in sim["values"]],
            "b": [round(v) for v in sim["index_values"]], "c": contrib_series}
    html = env.from_string(PAGE).render(
        as_of=as_of, signal_today=is_rebalance_signal_day(today, m), next_reb=nxt,
        days_left=(nxt - today).days, pf=pf, od=od, example=example, edit_url=edit_url, buffer=m["buffer"],
        top=cands[:20], n_now=n_now, example_value=example_value, saving=m["monthly_saving"],
        sim=sim, irr_model=xirr(sim["flows"]),
        irr_index=xirr(sim["flows"][:-1] + [(sim["days"][-1], sim["index_values"][-1])]),
        contrib=contrib, n_buys=sum(t["action"] == "buy" for t in sim["log"]),
        n_sells=sum(t["action"] == "sell" for t in sim["log"]),
        yearly=[(y, ym[y], yb[y]) for y in ym], mdd_model=_mdd(nav), mdd_index=_mdd(bench),
        m=m, months=months, names=names, data_json=Markup(json.dumps(data)))
    out = Path(cfg["reports_dir"]) / "modell.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return {"path": out, "orders": od, "signal_today": is_rebalance_signal_day(today, m),
            "next": nxt, "top": cands[:10]}
