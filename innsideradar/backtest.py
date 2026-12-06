"""Backtest: hvordan ville rangeringen truffet historisk på Oslo Børs?

Metode (hendelsesstudie):
  * Vi går gjennom historikken uke for uke og regner ut rangeringen slik den
    ville sett ut den dagen (kun med informasjon som var offentlig da).
  * Første gang et selskap når et nivå (Sterkt/Moderat/Svakt) regnes som et
    signal. Nye signaler i samme selskap telles først etter 90 dager.
  * Vi måler avkastning fra sluttkurs dagen etter, 1, 3 og 6 måneder frem,
    og trekker fra referanseindeksen i samme periode (meravkastning).

Merk: Ingen kurtasje/spread er trukket fra, og små, illikvide aksjer kan være
vanskelige å handle til sluttkurs. Historikk er ingen garanti for fremtiden.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import mean, median

from .prices import forward_return, yahoo_symbol
from .scoring import rank_companies
from .store import Store

HORIZONS = {"1 mnd": 21, "3 mnd": 63, "6 mnd": 126}


@dataclass
class Event:
    date: str
    issuer_sign: str
    issuer_name: str
    tier: str
    score: float
    excess: dict[str, float | None]


def run_backtest(store: Store, cfg: dict, start: date, end: date, step_days: int = 7) -> dict:
    trades = store.trades()
    cache: dict[str, list] = {}

    def rows(sym):
        if sym not in cache:
            cache[sym] = store.prices(sym)
        return cache[sym]

    bench = rows(cfg["benchmark"])
    last_signal: dict[str, date] = {}
    events: list[Event] = []
    d = start
    while d <= end:
        visible = [t for t in trades if t["trade_date"] < d.isoformat()]
        for c in rank_companies(visible, d, cfg, rows, history=visible):
            if c.tier == "—":
                continue
            prev = last_signal.get(c.issuer_sign)
            if prev and (d - prev).days < 90:
                continue
            last_signal[c.issuer_sign] = d
            r = rows(yahoo_symbol(c.issuer_sign, cfg.get("symbol_overrides")))
            ex = {}
            for label, n in HORIZONS.items():
                a, b = forward_return(r, d.isoformat(), n), forward_return(bench, d.isoformat(), n)
                ex[label] = None if a is None or b is None else a - b
            events.append(Event(d.isoformat(), c.issuer_sign, c.issuer_name, c.tier, c.score, ex))
        d += timedelta(days=step_days)

    summary = {}
    by_tier = defaultdict(list)
    for e in events:
        by_tier[e.tier].append(e)
    for tier in ("Sterkt", "Moderat", "Svakt"):
        evs = by_tier.get(tier, [])
        row = {"n": len(evs)}
        for label in HORIZONS:
            vals = [e.excess[label] for e in evs if e.excess[label] is not None]
            row[label] = {"n": len(vals), "avg": mean(vals) if vals else None,
                          "median": median(vals) if vals else None,
                          "hit": sum(v > 0 for v in vals) / len(vals) if vals else None}
        summary[tier] = row
    return {"start": start, "end": end, "events": events, "summary": summary,
            "benchmark": cfg["benchmark"]}


def format_backtest(bt: dict) -> str:
    def p(x):
        return "   –   " if x is None else f"{x * 100:+6.1f}%"

    lines = [f"Backtest {bt['start']} – {bt['end']} (meravkastning mot {bt['benchmark']})", ""]
    lines.append(f"{'Nivå':<9}{'Antall':>7}  " + "".join(f"{h:>24}" for h in HORIZONS))
    lines.append(f"{'':<16}  " + "".join(f"{'snitt  median  treff':>24}" for _ in HORIZONS))
    for tier, row in bt["summary"].items():
        cells = ""
        for h in HORIZONS:
            c = row[h]
            hit = "  –  " if c["hit"] is None else f"{c['hit'] * 100:4.0f}%"
            cells += f"{p(c['avg']):>9} {p(c['median']):>8} {hit:>5}"
        lines.append(f"{tier:<9}{row['n']:>7}  {cells}")
    lines += ["", "Treff = andel signaler som slo indeksen. Kurtasje og spread er ikke trukket fra."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Porteføljesimulering: hva om strategien var fulgt mekanisk?
# ---------------------------------------------------------------------------

STRATEGIES = {
    "sterkt": {"label": "Kjøp alle «Sterkt»-signaler", "min_score_key": "sterkt"},
    "moderat": {"label": "Kjøp «Sterkt» + «Moderat»", "min_score_key": "moderat"},
}


def simulate_portfolios(store: Store, cfg: dict, start: date, end: date,
                        hold_days: int = 63, cost: float = 0.002) -> dict:
    """Simuler likevektede porteføljer som følger reglene slavisk – uten etterpåklokskap.

    Regler:
      * Når et selskap første gang når terskelen (score ≥ 70 for «Sterkt», ≥ 55 for
        «Sterkt + Moderat»), kjøpes aksjen til sluttkurs neste handelsdag.
      * Aksjen holdes i `hold_days` handelsdager (63 ≈ 3 måneder), så selges den.
        Samme selskap kan kjøpes igjen tidligst 90 dager etter forrige signal.
      * Porteføljen er til enhver tid likevektet mellom åpne posisjoner. Uten åpne
        posisjoner står pengene i kontanter (0 % avkastning).
      * `cost` trekkes ved både kjøp og salg (kurtasje + spread, 0,2 % hver vei).
    """
    trades = store.trades()
    cache: dict[str, dict[str, float]] = {}
    bench_rows = store.prices(cfg["benchmark"])
    days = [d for d, _, _ in bench_rows if start.isoformat() <= d <= end.isoformat()]
    if not days:
        return {}

    def closes(sym: str) -> dict[str, float]:
        if sym not in cache:
            cache[sym] = {d: c for d, c, _ in store.prices(sym)}
        return cache[sym]

    score_cache: dict = {}
    price_rows: dict[str, list] = {}

    def rows(sym):
        if sym not in price_rows:
            price_rows[sym] = store.prices(sym)
        return price_rows[sym]

    # 1. Signaler: rangering hver handelsdag med kun offentlig informasjon
    thresholds = {k: cfg["tiers"][v["min_score_key"]] for k, v in STRATEGIES.items()}
    events: dict[str, list[tuple[str, str, str]]] = {k: [] for k in STRATEGIES}
    last: dict[str, dict[str, date]] = {k: {} for k in STRATEGIES}
    by_date = sorted(trades, key=lambda t: t["trade_date"])
    for d in days:
        dd = date.fromisoformat(d)
        visible = [t for t in by_date if t["trade_date"] < d and (dd - date.fromisoformat(t["trade_date"])).days <= cfg["ranking_window_days"] + 1]
        if not visible:
            continue
        for c in rank_companies(visible, dd, cfg, rows, history=None, score_cache=score_cache):
            for k, thr in thresholds.items():
                if c.score >= thr:
                    prev = last[k].get(c.issuer_sign)
                    if prev is None or (dd - prev).days >= 90:
                        last[k][c.issuer_sign] = dd
                        events[k].append((d, c.issuer_sign, c.issuer_name))

    # 2. Daglig porteføljeavkastning
    idx = {d: i for i, d in enumerate(days)}
    out = {"days": days, "series": {}, "trades": {}, "hold_days": hold_days, "cost": cost}
    for k, evs in events.items():
        positions = []  # (sym, name, entry_i, exit_i)
        skipped = 0
        for d, sym, name in evs:
            i = idx[d] + 1  # kjøp neste handelsdag (meldinger kommer ofte etter børsslutt)
            if i >= len(days):
                continue
            px = closes(yahoo_symbol(sym, cfg.get("symbol_overrides")))
            if days[i] not in px:
                skipped += 1  # mangler kursdata (ofte avnoterte selskaper)
                continue
            positions.append((sym, name, i, min(i + hold_days, len(days) - 1)))
        equity, value = [], 1.0
        for i, d in enumerate(days):
            if i > 0:
                rets = []
                for sym, name, a, b in positions:
                    if a < i <= b:
                        px = closes(yahoo_symbol(sym, cfg.get("symbol_overrides")))
                        p0, p1 = px.get(days[i - 1]), px.get(d)
                        r = (p1 / p0 - 1) if p0 and p1 else 0.0
                        if i == a + 1:
                            r -= cost
                        if i == b:
                            r -= cost
                        rets.append(r)
                if rets:
                    value *= 1 + sum(rets) / len(rets)
            equity.append(value)
        out["series"][k] = equity
        tlist = []
        for sym, name, a, b in positions:
            px = closes(yahoo_symbol(sym, cfg.get("symbol_overrides")))
            p0, p1 = px.get(days[a]), None
            for j in range(b, a, -1):
                if days[j] in px:
                    p1 = px[days[j]]
                    break
            if p0 and p1:
                tlist.append({"ticker": sym, "name": name, "buy": days[a], "sell": days[b],
                              "ret": p1 / p0 - 1 - 2 * cost, "open": b == len(days) - 1})
        out["trades"][k] = tlist
        out.setdefault("skipped", {})[k] = skipped
    b0 = {d: c for d, c, _ in bench_rows}
    base = b0[days[0]]
    out["series"]["bench"] = [b0[d] / base for d in days]
    return out


def summarize(eq: list[float], days: list[str]) -> dict:
    total = eq[-1] / eq[0] - 1
    years = max((date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days / 365.25, 0.01)
    peak, mdd = eq[0], 0.0
    for v in eq:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    yearly = {}
    for y in sorted({d[:4] for d in days}):
        ix = [i for i, d in enumerate(days) if d[:4] == y]
        start_v = eq[ix[0] - 1] if ix[0] > 0 else eq[ix[0]]
        yearly[y] = eq[ix[-1]] / start_v - 1
    return {"total": total, "cagr": (eq[-1] / eq[0]) ** (1 / years) - 1, "mdd": mdd, "yearly": yearly}
