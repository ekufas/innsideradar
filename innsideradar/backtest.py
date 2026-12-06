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
