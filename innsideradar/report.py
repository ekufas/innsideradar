"""Rapporter (HTML + Markdown + JSON) for dag, uke, måned og år."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from jinja2 import Environment

from .newsweb import MESSAGE_URL
from .prices import return_between, yahoo_symbol
from .scoring import ROLE_NO, CompanySignal, rank_companies, routine_buyers, score_trade
from .store import Store

PERIODS = {"daily": ("Dagsrapport", 1), "weekly": ("Ukesrapport", 7),
           "monthly": ("Månedsrapport", 30), "yearly": ("Årsrapport", 365)}
KIND_NO = {"market": "kjøp i markedet", "placement": "emisjon", "program": "program/LTI",
           "other": "annet (gave, lån, overføring …)"}
MONTHS = ["januar", "februar", "mars", "april", "mai", "juni", "juli", "august",
          "september", "oktober", "november", "desember"]


def fmt_date(d: str | date) -> str:
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d.day}. {MONTHS[d.month - 1]} {d.year}"


def nok(x: float | None) -> str:
    if x is None:
        return "–"
    if abs(x) >= 1e6:
        return f"{x / 1e6:,.1f} MNOK".replace(",", " ").replace(".", ",")
    return f"{x / 1e3:,.0f} kNOK".replace(",", " ")


def pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "–"
    s = f"{x * 100:+.1f} %" if signed else f"{x * 100:.0f} %"
    return s.replace(".", ",").replace("-", "−")


def period_start(period: str, as_of: date) -> date:
    days = PERIODS[period][1]
    if period == "daily" and as_of.weekday() == 0:  # mandag: ta med helgen
        days = 3
    return as_of - timedelta(days=days - 1)


@dataclass
class FollowUp:
    issuer_sign: str
    issuer_name: str
    first_date: str
    tier: str
    score: float
    ret: float | None
    bench: float | None

    @property
    def excess(self) -> float | None:
        return None if self.ret is None or self.bench is None else self.ret - self.bench


def follow_up(store: Store, cfg: dict, as_of: date, since: date) -> list[FollowUp]:
    """Hvordan har selskaper gått siden de første gang fikk Sterkt/Moderat signal?"""
    first: dict[str, dict] = {}
    for s in store.signals(since.isoformat()):
        if s["tier"] in ("Sterkt", "Moderat") and s["issuer_sign"] not in first and s["run_date"] < as_of.isoformat():
            first[s["issuer_sign"]] = s
    bench = store.prices(cfg["benchmark"])
    out = []
    for sign, s in first.items():
        rows = store.prices(yahoo_symbol(sign, cfg.get("symbol_overrides")))
        out.append(FollowUp(sign, s["issuer_name"], s["run_date"], s["tier"], s["score"],
                            return_between(rows, s["run_date"], as_of.isoformat()),
                            return_between(bench, s["run_date"], as_of.isoformat())))
    return sorted(out, key=lambda f: f.first_date, reverse=True)


def build_report(store: Store, cfg: dict, period: str, as_of: date) -> dict:
    title, _ = PERIODS[period]
    start = period_start(period, as_of)
    history = store.trades()
    routine = routine_buyers([t for t in history if t["trade_date"] < as_of.isoformat()])
    price_cache: dict[str, list] = {}

    def rows(sym: str):
        if sym not in price_cache:
            price_cache[sym] = store.prices(sym)
        return price_cache[sym]

    ranked = rank_companies(history, as_of, cfg, rows, history=history)
    min_tier = cfg["tiers"]["svakt"]
    top = [c for c in ranked if c.score >= min_tier][:25]
    sell_watch = sorted([c for c in ranked if c.sell_value and c.sell_value > c.buy_value],
                        key=lambda c: (-any("selger" in w for w in c.warnings), -c.sell_value))[:10]

    in_period = [t for t in history if start.isoformat() <= t["trade_date"] <= as_of.isoformat()]
    new_buys = []
    for t in in_period:
        if t["action"] == "buy" and t["kind"] in ("market", "placement"):
            s = score_trade(t, rows(yahoo_symbol(t["issuer_sign"], cfg.get("symbol_overrides"))), cfg, routine)
            new_buys.append(s)
    new_buys.sort(key=lambda s: -s.score)
    new_sells = sorted([t for t in in_period if t["action"] == "sell" and t["kind"] == "market"],
                       key=lambda t: -t["value"])
    filtered = Counter(t["kind"] for t in in_period if t["kind"] in ("program", "other"))

    unparsed = store.conn.execute(
        "SELECT COUNT(*) FROM messages WHERE parser='none' AND substr(published,1,10) BETWEEN ? AND ?",
        (start.isoformat(), as_of.isoformat())).fetchone()[0]

    fu = []
    if period != "daily":
        fu = follow_up(store, cfg, as_of, as_of - timedelta(days=365 if period == "yearly" else 180))
    with_excess = [f for f in fu if f.excess is not None]
    fu_summary = None
    if with_excess:
        ex = sorted(f.excess for f in with_excess)
        fu_summary = {"n": len(ex), "avg": sum(ex) / len(ex), "median": ex[len(ex) // 2],
                      "hit": sum(e > 0 for e in ex) / len(ex)}

    return {
        "title": title, "period": period, "as_of": as_of, "start": start,
        "top": top, "sell_watch": sell_watch, "new_buys": new_buys, "new_sells": new_sells,
        "filtered": filtered, "unparsed": unparsed, "follow_up": fu[:30], "fu_summary": fu_summary,
        "n_strong": sum(c.tier == "Sterkt" for c in ranked), "ranked": ranked,
        "benchmark": cfg["benchmark"],
    }


# ---------------------------------------------------------------------------
# Maler
# ---------------------------------------------------------------------------
HTML = r"""<!DOCTYPE html>
<html lang="no"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Innsideradar – {{ r.title }} {{ fmt_date(r.as_of) }}</title>
<style>
:root{--bg:#fafaf8;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--card:#fff;--accent:#1f5f8b;
--strong:#1e7a46;--mod:#8a6d00;--weak:#8b8b85;--warn:#b3401a}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ececea;--muted:#9a9a94;--line:#2d2d2b;
--card:#1e1e1d;--accent:#6fb0dd;--strong:#4cc783;--mod:#e0bd4a;--weak:#8b8b85;--warn:#f08a64}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
main{max-width:960px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:24px;margin:0 0 2px}h2{font-size:18px;margin:32px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.sub{color:var(--muted);margin:0 0 18px}.kpis{display:flex;gap:10px;flex-wrap:wrap}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;min-width:130px}
.kpi b{display:block;font-size:22px}.kpi span{color:var(--muted);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:10px 0}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap}
.name{font-weight:650;font-size:16px}.tick{color:var(--muted);font-weight:500}
.score{font-variant-numeric:tabular-nums;font-weight:700}
.bar{height:6px;border-radius:3px;background:var(--line);margin:8px 0 10px;overflow:hidden}
.bar i{display:block;height:100%}
.tier{font-size:12px;font-weight:650;padding:2px 8px;border-radius:99px;border:1px solid currentColor}
.Sterkt{color:var(--strong)}.Moderat{color:var(--mod)}.Svakt{color:var(--weak)}
ul{margin:4px 0 0;padding-left:18px}li{margin:2px 0}.warn{color:var(--warn)}
.meta{color:var(--muted);font-size:13px;margin-top:6px}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:7px 6px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.scroll{overflow-x:auto}td.d{white-space:nowrap}a{color:var(--accent);text-decoration:none}
.pos{color:var(--strong)}.neg{color:var(--warn)}
.note{font-size:13px;color:var(--muted);border-left:3px solid var(--line);padding:4px 12px;margin-top:28px}
</style></head><body><main>
<h1>Innsideradar – {{ r.title }}</h1>
<p class="sub">{{ fmt_date(r.start) }}{% if r.start != r.as_of %} – {{ fmt_date(r.as_of) }}{% endif %} · Oslo Børs, Euronext Expand og Growth</p>
<div class="kpis">
 <div class="kpi"><b>{{ r.new_buys|length }}</b><span>innsidekjøp i perioden</span></div>
 <div class="kpi"><b>{{ r.new_sells|length }}</b><span>innsidesalg i perioden</span></div>
 <div class="kpi"><b>{{ r.n_strong }}</b><span>selskaper med sterkt signal</span></div>
 {% if r.fu_summary %}<div class="kpi"><b class="{{ 'pos' if r.fu_summary.avg>0 else 'neg' }}">{{ pct(r.fu_summary.avg) }}</b><span>snitt meravkastning, tidligere signaler</span></div>{% endif %}
</div>

<h2>Rangering nå</h2>
{% if not r.top %}<p class="meta">Ingen selskaper over terskelen akkurat nå.</p>{% endif %}
{% for c in r.top %}
<div class="card">
 <div class="head"><div><span class="name">{{ loop.index }}. {{ c.issuer_name }}</span> <span class="tick">{{ c.issuer_sign }}</span></div>
 <div><span class="tier {{ c.tier }}">{{ c.tier }}</span> <span class="score">{{ "%.0f"|format(c.score) }}</span></div></div>
 <div class="bar"><i class="{{ c.tier }}" style="width:{{ c.score }}%;background:currentColor"></i></div>
 <ul>{% for x in c.reasons %}<li>{{ x }}</li>{% endfor %}
 {% for x in c.warnings %}<li class="warn">⚠ {{ x }}</li>{% endfor %}</ul>
 <div class="meta">Kjøpt for {{ nok(c.buy_value) }} av {{ c.n_insiders }} innsider{{ 'e' if c.n_insiders != 1 }}
 {% if c.sell_value %} · solgt for {{ nok(c.sell_value) }}{% endif %}
 {% if c.return_since_first_buy is not none %} · kurs siden første kjøp {{ pct(c.return_since_first_buy) }}{% endif %}
 · {% for s in c.buys[:3] %}<a href="{{ url(s.trade.message_id) }}">melding</a>{{ ", " if not loop.last }}{% endfor %}</div>
</div>
{% endfor %}

<h2>Nye innsidekjøp i perioden</h2>
{% if r.new_buys %}<div class="scroll"><table>
<tr><th>Dato</th><th>Selskap</th><th>Innsider</th><th class="n">Beløp</th><th class="n">Økning</th><th class="n">Kurs 3 mnd før</th><th class="n">Score</th></tr>
{% for s in r.new_buys %}{% set t = s.trade %}
<tr><td class="d">{{ t.trade_date[8:10] }}.{{ t.trade_date[5:7] }}</td><td><a href="{{ url(t.message_id) }}">{{ t.issuer_name }}</a></td>
<td>{{ t.insider or "–" }}<br><span class="meta">{{ role_no.get(t.role or 'OTHER') }}{% if t.kind=='placement' %} · emisjon{% endif %}{% if 'nærstående' in t.flags %} · via nærstående{% endif %}</span></td>
<td class="n">{{ nok(t.value) }}</td><td class="n">{{ pct(s.increase, False) if s.increase is not none else ('ny' if 'ny posisjon' in s.reasons else '–') }}</td>
<td class="n">{{ pct(s.change_60d) }}</td><td class="n score">{{ "%.0f"|format(s.score) }}</td></tr>
{% endfor %}</table></div>{% else %}<p class="meta">Ingen nye innsidekjøp i markedet i perioden.</p>{% endif %}

{% if r.new_sells %}
<h2>Innsidesalg i perioden</h2>
<div class="scroll"><table><tr><th>Dato</th><th>Selskap</th><th>Innsider</th><th class="n">Beløp</th></tr>
{% for t in r.new_sells[:20] %}<tr><td class="d">{{ t.trade_date[8:10] }}.{{ t.trade_date[5:7] }}</td><td><a href="{{ url(t.message_id) }}">{{ t.issuer_name }}</a></td>
<td>{{ t.insider or "–" }} <span class="meta">{{ role_no.get(t.role or 'OTHER') }}</span></td><td class="n">{{ nok(t.value) }}</td></tr>{% endfor %}
</table></div>{% endif %}

{% if r.sell_watch %}
<h2>Følg med: netto innsidesalg</h2>
<div class="scroll"><table><tr><th>Selskap</th><th class="n">Solgt</th><th class="n">Kjøpt</th></tr>
{% for c in r.sell_watch %}<tr><td>{{ c.issuer_name }} <span class="tick">{{ c.issuer_sign }}</span>{% for w in c.warnings if 'selger' in w or 'solgt' in w %}<br><span class="warn" style="font-size:13px">⚠ {{ w }}</span>{% endfor %}</td><td class="n">{{ nok(c.sell_value) }}</td><td class="n">{{ nok(c.buy_value) }}</td></tr>{% endfor %}
</table></div>{% endif %}

{% if r.follow_up %}
<h2>Oppfølging av tidligere signaler</h2>
{% if r.fu_summary %}<p class="meta">{{ r.fu_summary.n }} signaler · snitt {{ pct(r.fu_summary.avg) }} · median {{ pct(r.fu_summary.median) }} mot {{ r.benchmark }} · {{ pct(r.fu_summary.hit, False) }} slo indeksen</p>{% endif %}
<div class="scroll"><table><tr><th>Første signal</th><th>Selskap</th><th class="n">Aksje</th><th class="n">Indeks</th><th class="n">Mer&shy;avkastning</th></tr>
{% for f in r.follow_up %}<tr><td>{{ f.first_date }}</td><td>{{ f.issuer_name }} <span class="tier {{ f.tier }}">{{ f.tier }}</span></td>
<td class="n">{{ pct(f.ret) }}</td><td class="n">{{ pct(f.bench) }}</td>
<td class="n {{ 'pos' if (f.excess or 0) > 0 else 'neg' }}">{{ pct(f.excess) }}</td></tr>{% endfor %}
</table></div>{% endif %}

<div class="note">
{% if r.filtered %}Filtrert bort i perioden: {% for k, v in r.filtered.items() %}{{ v }} {{ kind_no[k] }}{{ ", " if not loop.last }}{% endfor %}.<br>{% endif %}
{% if r.unparsed %}{{ r.unparsed }} melding{{ 'er' if r.unparsed != 1 }} kunne ikke tolkes automatisk (ofte tabeller eller PDF-vedlegg) – slå på Claude-tolking i config.yaml for å fange disse.<br>{% endif %}
Scoren (0–100) vekter beløp, økning i egen beholdning, rolle, størrelse mot omsetning, kursfall før kjøpet og selskapsstørrelse, pluss bonus for flere innsidere og trekk for innsidesalg.
Dette er et screeningverktøy, ikke investeringsråd. Innsidere tar også feil – spre risikoen og gjør egen vurdering.
</div>
</main></body></html>"""

MD = r"""# Innsideradar – {{ r.title }}
{{ fmt_date(r.start) }}{% if r.start != r.as_of %} – {{ fmt_date(r.as_of) }}{% endif %}

**{{ r.new_buys|length }}** innsidekjøp · **{{ r.new_sells|length }}** innsidesalg · **{{ r.n_strong }}** selskaper med sterkt signal

## Rangering nå
{% for c in r.top %}
**{{ loop.index }}. {{ c.issuer_name }} ({{ c.issuer_sign }}) — {{ "%.0f"|format(c.score) }} · {{ c.tier }}**
{% for x in c.reasons %}- {{ x }}
{% endfor %}{% for x in c.warnings %}- ⚠ {{ x }}
{% endfor %}{% else %}
Ingen selskaper over terskelen.
{% endfor %}
## Nye innsidekjøp
| Dato | Selskap | Innsider | Beløp | Økning | Score |
|---|---|---|---:|---:|---:|
{% for s in r.new_buys %}{% set t = s.trade %}| {{ t.trade_date[5:] }} | [{{ t.issuer_name }}]({{ url(t.message_id) }}) | {{ t.insider or "–" }} ({{ role_no.get(t.role or 'OTHER') }}) | {{ nok(t.value) }} | {{ pct(s.increase, False) if s.increase is not none else '–' }} | {{ "%.0f"|format(s.score) }} |
{% endfor %}
{% if r.new_sells %}## Innsidesalg
| Dato | Selskap | Innsider | Beløp |
|---|---|---|---:|
{% for t in r.new_sells[:20] %}| {{ t.trade_date[5:] }} | {{ t.issuer_name }} | {{ t.insider or "–" }} | {{ nok(t.value) }} |
{% endfor %}{% endif %}
{% if r.fu_summary %}## Oppfølging
{{ r.fu_summary.n }} tidligere signaler: snitt meravkastning {{ pct(r.fu_summary.avg) }}, median {{ pct(r.fu_summary.median) }}, {{ pct(r.fu_summary.hit, False) }} slo {{ r.benchmark }}.
{% endif %}
_Screeningverktøy, ikke investeringsråd._
"""


def _env() -> Environment:
    env = Environment(autoescape=False, trim_blocks=False)
    env.globals.update(fmt_date=fmt_date, nok=nok, pct=pct, role_no=ROLE_NO, kind_no=KIND_NO,
                       url=lambda mid: MESSAGE_URL.format(message_id=mid))
    return env


def render(r: dict) -> tuple[str, str]:
    from markupsafe import escape  # noqa: F401  (jinja-avhengighet)
    env = _env()
    env_html = Environment(autoescape=True)
    env_html.globals.update(env.globals)
    return env_html.from_string(HTML).render(r=r), env.from_string(MD).render(r=r)


def signal_json(c: CompanySignal) -> dict:
    return {"ticker": c.issuer_sign, "company": c.issuer_name, "score": c.score, "tier": c.tier,
            "insiders": c.n_insiders, "buy_value": c.buy_value, "sell_value": c.sell_value,
            "reasons": c.reasons, "warnings": c.warnings,
            "return_since_first_buy": c.return_since_first_buy}


def write_report(store: Store, cfg: dict, period: str, as_of: date) -> dict:
    r = build_report(store, cfg, period, as_of)
    html, md = render(r)
    out = Path(cfg["reports_dir"])
    (out / period).mkdir(parents=True, exist_ok=True)
    stamp = as_of.isoformat()
    paths = {
        "html": out / period / f"{stamp}.html",
        "md": out / period / f"{stamp}.md",
        "latest_html": out / f"siste-{period}.html",
        "latest_md": out / f"siste-{period}.md",
    }
    for key in ("html", "latest_html"):
        paths[key].write_text(html, encoding="utf-8")
    for key in ("md", "latest_md"):
        paths[key].write_text(md, encoding="utf-8")
    (out / "rangering.json").write_text(json.dumps(
        {"as_of": stamp, "signals": [signal_json(c) for c in r["ranked"] if c.score > 0]},
        ensure_ascii=False, indent=1), encoding="utf-8")
    store.save_signals(stamp, [{"issuer_sign": c.issuer_sign, "issuer_name": c.issuer_name,
                                "score": c.score, "tier": c.tier, "last_price": c.last_price}
                               for c in r["ranked"] if c.score > 0])
    store.conn.commit()
    write_index(cfg)
    r["paths"] = paths
    return r


INDEX = r"""<!DOCTYPE html><html lang="no"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="apple-mobile-web-app-title" content="Innsideradar"><title>Innsideradar</title>
<style>:root{--bg:#fafaf8;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--card:#fff;--accent:#1f5f8b;--strong:#1e7a46;--mod:#8a6d00;--weak:#8b8b85}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ececea;--muted:#9a9a94;--line:#2d2d2b;--card:#1e1e1d;--accent:#6fb0dd;--strong:#4cc783;--mod:#e0bd4a}}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
main{max-width:640px;margin:0 auto;padding:22px 16px 50px}h1{font-size:26px;margin:0}.sub{color:var(--muted);margin:2px 0 20px}
a.btn{display:flex;justify-content:space-between;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:8px 0;color:var(--fg);text-decoration:none;font-weight:600}
a.btn span{color:var(--muted);font-weight:400}h2{font-size:17px;margin:26px 0 8px}
.row{display:flex;justify-content:space-between;padding:9px 0;border-bottom:1px solid var(--line)}.t{color:var(--muted)}
.Sterkt{color:var(--strong)}.Moderat{color:var(--mod)}.Svakt{color:var(--weak)}b{font-variant-numeric:tabular-nums}</style></head>
<body><main><h1>Innsideradar</h1><p class="sub">Oppdatert {{ as_of }}</p>
{% for key, label in links %}<a class="btn" href="{{ key }}">{{ label }} <span>›</span></a>{% endfor %}
{% if top %}<h2>Toppsignaler nå</h2>{% for c in top %}<div class="row"><div>{{ c.company }} <span class="t">{{ c.ticker }}</span></div>
<div><span class="{{ c.tier }}">{{ c.tier }}</span> <b>{{ "%.0f"|format(c.score) }}</b></div></div>{% endfor %}{% endif %}
</main></body></html>"""


def write_index(cfg: dict) -> None:
    """Forsiden er modellsiden (skrives av model.build_model_page). Lag bare en enkel side hvis den mangler."""
    out = Path(cfg["reports_dir"])
    if (out / "modell.html").exists():
        return
    labels = [("modell.html", "Modell: hva skal jeg kjøpe/selge?"), ("siste-daily.html", "Dagsrapport"), ("siste-weekly.html", "Ukesrapport"),
              ("siste-monthly.html", "Månedsrapport"), ("siste-yearly.html", "Årsrapport"),
              ("historikk.html", "Historikk: innsidestrategien"), ("backtest.txt", "Backtest (tall)")]
    links = [(f, l) for f, l in labels if (out / f).exists()]
    top, as_of = [], ""
    rj = out / "rangering.json"
    if rj.exists():
        data = json.loads(rj.read_text(encoding="utf-8"))
        as_of = fmt_date(data["as_of"])
        top = [c for c in data["signals"] if c["tier"] != "—"][:10]
    html = Environment(autoescape=True).from_string(INDEX).render(links=links, top=top, as_of=as_of)
    (out / "index.html").write_text(html, encoding="utf-8")


# ---------------------------------------------------------------------------
# Historikk: simulert portefølje 2023 → i dag
# ---------------------------------------------------------------------------
HISTORY = r"""<!DOCTYPE html><html lang="no"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Innsideradar – historiske resultater</title>
<style>
.viz-root{color-scheme:light;--bg:#fafaf8;--surface-1:#ffffff;--text-primary:#191919;--text-secondary:#666666;
--line:#e4e3de;--grid:#ecebe6;--series-1:#257de0;--series-2:#f47230;--bench:#8a8a85;--pos:#1e7a46;--neg:#b3401a;--accent:#1f5f8b}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;--bg:#161615;--surface-1:#1e1e1d;--text-primary:#efefef;
--text-secondary:#9c9c9c;--line:#2d2d2b;--grid:#2a2a28;--series-1:#338ced;--series-2:#e76624;--bench:#8b8b85;--pos:#4cc783;--neg:#f08a64;--accent:#6fb0dd}}
*{box-sizing:border-box}body{margin:0}
.viz-root{background:var(--bg);color:var(--text-primary);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;min-height:100vh}
main{max-width:900px;margin:0 auto;padding:20px 16px 60px}
a{color:var(--accent);text-decoration:none}h1{font-size:23px;margin:6px 0 2px}h2{font-size:17px;margin:30px 0 10px}
.sub{color:var(--text-secondary);margin:0 0 16px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.tile{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.tile .k{font-size:13px;color:var(--text-secondary)}.tile .v{font-size:24px;font-weight:700;font-variant-numeric:tabular-nums}
.tile .s{font-size:13px;color:var(--text-secondary)}
.card{background:var(--surface-1);border:1px solid var(--line);border-radius:12px;padding:14px 12px 8px;margin-top:14px;position:relative}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:var(--text-secondary);margin:0 4px 6px}
.legend i{display:inline-block;width:16px;height:0;border-top:2px solid;vertical-align:middle;margin-right:6px}
svg{display:block;width:100%;height:auto;touch-action:pan-y}
.axis text{fill:var(--text-secondary);font-size:11px}.gridl{stroke:var(--grid);stroke-width:1}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--line);border-radius:8px;
padding:8px 10px;font-size:13px;box-shadow:0 4px 14px rgba(0,0,0,.12);display:none;white-space:nowrap}
.tip b{font-variant-numeric:tabular-nums}.tip i{display:inline-block;width:10px;height:2px;margin-right:6px;vertical-align:middle}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left}
th{font-size:12px;color:var(--text-secondary);font-weight:600;text-transform:uppercase;letter-spacing:.03em}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.pos{color:var(--pos)}.neg{color:var(--neg)}td.d{white-space:nowrap}
.scroll{overflow-x:auto}.note{font-size:13px;color:var(--text-secondary);border-left:3px solid var(--line);padding:4px 12px;margin-top:24px}
.note li{margin:3px 0}details{margin-top:10px}summary{cursor:pointer;color:var(--accent);font-size:14px}
</style></head><body class="viz-root"><main>
<a href="index.html">‹ Innsideradar</a>
<h1>Historiske resultater</h1>
<p class="sub">Simulert: hva om strategien var fulgt slavisk fra {{ fmt_date(days[0]) }} til {{ fmt_date(days[-1]) }}</p>

<div class="tiles">
 <div class="tile"><div class="k">100 000 kr i «Sterkt»-strategien</div><div class="v">{{ kr(100000 * (1 + s1.total)) }}</div><div class="s">{{ pct(s1.total) }} totalt · {{ pct(s1.cagr) }} per år</div></div>
 <div class="tile"><div class="k">Samme beløp i OSEBX</div><div class="v">{{ kr(100000 * (1 + sb.total)) }}</div><div class="s">{{ pct(sb.total) }} totalt · {{ pct(sb.cagr) }} per år</div></div>
 <div class="tile"><div class="k">Handler («Sterkt»)</div><div class="v">{{ t1|length }}</div><div class="s">{{ pct(hit1, False) }} ga gevinst · snitt {{ pct(avg1) }} per handel</div></div>
 <div class="tile"><div class="k">Største fall fra topp</div><div class="v">{{ pct(s1.mdd) }}</div><div class="s">OSEBX: {{ pct(sb.mdd) }}</div></div>
</div>

<div class="card" id="chart">
 <div class="legend">
  <span><i style="border-color:var(--series-1)"></i>{{ labels.sterkt }}</span>
  <span><i style="border-color:var(--series-2)"></i>{{ labels.moderat }}</span>
  <span><i style="border-color:var(--bench);border-top-style:dashed"></i>OSEBX (referanse)</span>
 </div>
 <div id="plot" role="img" aria-label="Verdiutvikling for 100 000 kr i strategiene sammenlignet med OSEBX"></div>
 <div class="tip" id="tip"></div>
</div>

<h2>År for år</h2>
<div class="scroll"><table>
<tr><th>År</th><th class="n">«Sterkt»</th><th class="n">«Sterkt» + «Moderat»</th><th class="n">OSEBX</th></tr>
{% for y in s1.yearly %}<tr><td>{{ y }}{% if loop.first or loop.last %}<span style="color:var(--text-secondary)">*</span>{% endif %}</td>
<td class="n {{ cls(s1.yearly[y]) }}">{{ pct(s1.yearly[y]) }}</td><td class="n {{ cls(s2.yearly[y]) }}">{{ pct(s2.yearly[y]) }}</td><td class="n {{ cls(sb.yearly[y]) }}">{{ pct(sb.yearly[y]) }}</td></tr>{% endfor %}
<tr><td><b>Totalt</b></td><td class="n"><b>{{ pct(s1.total) }}</b></td><td class="n"><b>{{ pct(s2.total) }}</b></td><td class="n"><b>{{ pct(sb.total) }}</b></td></tr>
</table></div>
<p class="sub" style="font-size:13px;margin-top:6px">* Delvis år.</p>

<h2>Beste og dårligste handler («Sterkt»)</h2>
<div class="scroll"><table>
<tr><th>Selskap</th><th>Kjøpt</th><th>Solgt</th><th class="n">Avkastning</th></tr>
{% for t in best %}<tr><td>{{ t.name }}</td><td class="d">{{ dm(t.buy) }}</td><td class="d">{{ dm(t.sell) }}{% if t.open %} (åpen){% endif %}</td><td class="n pos">{{ pct(t.ret) }}</td></tr>{% endfor %}
<tr><td colspan="4" style="color:var(--text-secondary);text-align:center">…</td></tr>
{% for t in worst %}<tr><td>{{ t.name }}</td><td class="d">{{ dm(t.buy) }}</td><td class="d">{{ dm(t.sell) }}{% if t.open %} (åpen){% endif %}</td><td class="n neg">{{ pct(t.ret) }}</td></tr>{% endfor %}
</table></div>

<details><summary>Vis alle {{ t1|length }} handler («Sterkt»)</summary>
<div class="scroll"><table><tr><th>Selskap</th><th>Kjøpt</th><th>Solgt</th><th class="n">Avkastning</th></tr>
{% for t in t1|reverse %}<tr><td>{{ t.name }}</td><td class="d">{{ dm(t.buy) }}</td><td class="d">{{ dm(t.sell) }}{% if t.open %} (åpen){% endif %}</td><td class="n {{ cls(t.ret) }}">{{ pct(t.ret) }}</td></tr>{% endfor %}
</table></div></details>

<details><summary>Vis månedstall (verdi av 100 000 kr)</summary>
<div class="scroll"><table><tr><th>Måned</th><th class="n">«Sterkt»</th><th class="n">«Sterkt» + «Moderat»</th><th class="n">OSEBX</th></tr>
{% for m in monthly %}<tr><td>{{ m.d }}</td><td class="n">{{ kr(m.a) }}</td><td class="n">{{ kr(m.b) }}</td><td class="n">{{ kr(m.c) }}</td></tr>{% endfor %}
</table></div></details>

<div class="note"><b>Slik er simuleringen gjort</b><ul>
<li>Rangeringen er regnet ut hver handelsdag med bare de innsidemeldingene som var publisert da – ingen etterpåklokskap.</li>
<li>Når et selskap når terskelen (score ≥ {{ tiers.sterkt }} for «Sterkt», ≥ {{ tiers.moderat }} for «Moderat»), kjøpes aksjen til sluttkurs neste handelsdag og selges etter {{ hold }} handelsdager (≈ 3 måneder).</li>
<li>Pengene fordeles likt mellom aksjene som eies til enhver tid. Uten åpne posisjoner står pengene i kontanter uten rente.</li>
<li>0,2 % kurtasje/spread er trukket fra ved både kjøp og salg. Skatt er ikke trukket fra (ASK utsetter skatten).</li>
<li><b>Viktige forbehold:</b> {{ skipped }} signaler manglet kursdata (ofte avnoterte eller konkursrammede selskaper) og er utelatt – det trekker resultatet opp.
Kjøp i småselskaper til sluttkurs er ikke alltid mulig i praksis. Perioden er kort, noen få store vinnere betyr mye, og vektene i modellen ble valgt før testen, men kan likevel passe tilfeldig godt til akkurat denne perioden.
Historisk avkastning er ingen garanti for fremtidig avkastning.</li></ul></div>
</main>
<script>
(function(){
 const D = {{ data_json }};
 const plot = document.getElementById('plot'), tip = document.getElementById('tip'), card = document.getElementById('chart');
 const NS = 'http://www.w3.org/2000/svg';
 const series = [['a','var(--series-1)','',D.labels[0]],['b','var(--series-2)','',D.labels[1]],['c','var(--bench)','5 4',D.labels[2]]];
 const kr = v => Math.round(v*100000).toLocaleString('nb-NO') + ' kr';
 function el(tag, attrs, parent){ const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (parent) parent.appendChild(e); return e; }
 function draw(){
  plot.innerHTML = '';
  const W = plot.clientWidth, narrow = W < 500, H = narrow ? 270 : 340, L = 40, R = narrow ? 84 : 100, T = 10, B = 24;
  const pw = W - L - R, ph = H - T - B, n = D.days.length;
  const all = D.a.concat(D.b, D.c); let lo = Math.min(...all), hi = Math.max(...all); const pad = (hi - lo) * .06; lo -= pad; hi += pad;
  const x = i => L + i * pw / (n - 1), y = v => T + (hi - v) / (hi - lo) * ph;
  const svg = el('svg', {width: W, height: H, viewBox: `0 0 ${W} ${H}`}, plot);
  const g = el('g', {'class': 'axis'}, svg);
  const span = (hi - lo) * 100000, step = [10000,20000,25000,50000,100000,200000].find(s => span / s <= (W < 500 ? 5 : 6));
  for (let v = Math.ceil(lo * 100000 / step) * step; v < hi * 100000; v += step) {
   el('line', {'class': 'gridl', x1: L, x2: W - R, y1: y(v/100000), y2: y(v/100000)}, g);
   el('text', {x: L - 6, y: y(v/100000) + 4, 'text-anchor': 'end'}, g).textContent = (v/1000) + 'k';
  }
  let seen = {};
  D.days.forEach((d, i) => { const yr = d.slice(0,4); if (d.slice(5,7) === '01' && !seen[yr]) { seen[yr] = 1; el('text', {x: x(i), y: H - 6, 'text-anchor': 'middle'}, g).textContent = yr; } });
  const used = [];
  series.slice().reverse().forEach(([k, col, dash]) => {
   el('path', {d: 'M' + D[k].map((v, i) => x(i).toFixed(1) + ',' + y(v).toFixed(1)).join(' L'), fill: 'none', stroke: col, 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-dasharray': dash}, svg);
  });
  series.forEach(([k, col, dash, lab]) => {
   let ey = y(D[k][n-1]); while (used.some(u => Math.abs(u - ey) < 14)) ey += 14; used.push(ey);
   el('text', {x: L + pw + 5, y: ey + 4, 'font-size': narrow ? 10.5 : 12, 'font-weight': 600, fill: 'var(--text-primary)'}, svg).textContent = lab + ' ' + Math.round(D[k][n-1]*100) + 'k';
  });
  const xh = el('line', {y1: T, y2: H - B, stroke: 'var(--text-secondary)', 'stroke-width': 1, opacity: 0}, svg);
  const dots = series.map(([k, col]) => el('circle', {r: 4, fill: col, stroke: 'var(--surface-1)', 'stroke-width': 2, opacity: 0}, svg));
  const hit = el('rect', {x: L, y: T, width: pw, height: ph, fill: 'transparent'}, svg);
  function show(ev){
   const e = ev.touches ? ev.touches[0] : ev, r = svg.getBoundingClientRect();
   let i = Math.round((e.clientX - r.left - L) / pw * (n - 1)); i = Math.max(0, Math.min(n - 1, i));
   xh.setAttribute('x1', x(i)); xh.setAttribute('x2', x(i)); xh.setAttribute('opacity', .5);
   series.forEach(([k], j) => { dots[j].setAttribute('cx', x(i)); dots[j].setAttribute('cy', y(D[k][i])); dots[j].setAttribute('opacity', 1); });
   tip.innerHTML = '<div style="color:var(--text-secondary);margin-bottom:3px">' + D.days[i] + '</div>' +
    series.map(([k, col, d, lab]) => '<div><i style="background:' + col + '"></i>' + lab + ' <b>' + kr(D[k][i]) + '</b></div>').join('');
   tip.style.display = 'block';
   const cr = card.getBoundingClientRect(), px = r.left - cr.left + x(i);
   let left = px + 14; if (left + tip.offsetWidth > cr.width - 4) left = px - tip.offsetWidth - 14;
   tip.style.left = Math.max(4, left) + 'px'; tip.style.top = '44px';
  }
  function hide(){ tip.style.display = 'none'; xh.setAttribute('opacity', 0); dots.forEach(d => d.setAttribute('opacity', 0)); }
  hit.addEventListener('mousemove', show); hit.addEventListener('mouseleave', hide);
  hit.addEventListener('touchstart', show, {passive: true}); hit.addEventListener('touchmove', show, {passive: true});
  hit.addEventListener('touchend', () => setTimeout(hide, 1500));
 }
 draw(); let t; window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(draw, 150); });
})();
</script>
</body></html>"""


def write_history(store: Store, cfg: dict) -> Path | None:
    """Lag reports/historikk.html med simulert portefølje fra første data til i dag."""
    from .backtest import STRATEGIES, simulate_portfolios, summarize

    first = store.conn.execute("SELECT MIN(trade_date) FROM trades WHERE price > 0").fetchone()[0]
    if not first:
        return None
    # Start når vi har nok historikk til at rangeringen er meningsfull
    start = date.fromisoformat(first) + timedelta(days=60)
    sim = simulate_portfolios(store, cfg, start, date.today())
    if not sim or len(sim["days"]) < 30:
        return None
    days = sim["days"]
    a, b, c = sim["series"]["sterkt"], sim["series"]["moderat"], sim["series"]["bench"]
    s1, s2, sb = summarize(a, days), summarize(b, days), summarize(c, days)
    t1 = sim["trades"]["sterkt"]
    rets = [t["ret"] for t in t1]

    W, H, L, R, T, B = 720, 340, 52, 92, 12, 28
    pw, ph = W - L - R, H - T - B
    ymin, ymax = min(a + b + c), max(a + b + c)
    pad = (ymax - ymin) * 0.06
    ymin, ymax = ymin - pad, ymax + pad
    dx = pw / (len(days) - 1)

    def y(v):
        return T + (ymax - v) / (ymax - ymin) * ph

    def path(series):
        return "M" + " L".join(f"{L + i * dx:.1f},{y(v):.1f}" for i, v in enumerate(series))

    # Y-akse: pene steg i kroner (verdi av 100 000)
    span = (ymax - ymin) * 100_000
    step = next(s for s in (10_000, 20_000, 25_000, 50_000, 100_000, 200_000) if span / s <= 6)
    yticks, v = [], (int(ymin * 100_000 / step) + 1) * step
    while v < ymax * 100_000:
        yticks.append((round(y(v / 100_000), 1), f"{v // 1000:.0f}k"))
        v += step
    xticks, seen = [], set()
    for i, d in enumerate(days):
        if d[:4] not in seen and d[5:7] == "01":
            seen.add(d[:4])
            xticks.append((round(L + i * dx, 1), d[:4]))
    ends, used = [], []
    for series, lab in ((a, "Sterkt"), (b, "+Moderat"), (c, "OSEBX")):
        ey = y(series[-1])
        while any(abs(ey - u) < 14 for u in used):
            ey += 14
        used.append(ey)
        ends.append({"x": L + pw, "y": ey, "label": f"{lab} {series[-1] * 100:.0f}k"})

    monthly, last_m = [], None
    for i, d in enumerate(days):
        if d[:7] != last_m or i == len(days) - 1:
            if last_m is not None:
                j = i - 1 if d[:7] != last_m else i
                monthly.append({"d": days[j][:7], "a": a[j], "b": b[j], "c": c[j]})
            last_m = d[:7]

    def kr(x):
        return f"{x * (100_000 if x < 50 else 1):,.0f} kr".replace(",", " ")

    data = {"days": days, "a": [round(x, 4) for x in a], "b": [round(x, 4) for x in b],
            "c": [round(x, 4) for x in c], "labels": ["Sterkt", "+Moderat", "OSEBX"]}
    env = Environment(autoescape=True)
    from markupsafe import Markup
    env.globals.update(fmt_date=fmt_date, pct=pct, cls=lambda v: "pos" if v > 0 else "neg")
    html = env.from_string(HISTORY).render(
        days=days, s1=s1, s2=s2, sb=sb, t1=t1, hit1=sum(r > 0 for r in rets) / len(rets) if rets else 0,
        avg1=sum(rets) / len(rets) if rets else 0, labels={k: v["label"] for k, v in STRATEGIES.items()},
        W=W, H=H, L=L, R=R, T=T, B=B, yticks=yticks, xticks=xticks, ends=ends,
        paths={"sterkt": path(a), "moderat": path(b), "bench": path(c)},
        best=sorted(t1, key=lambda t: -t["ret"])[:5], worst=sorted(t1, key=lambda t: t["ret"])[:5],
        monthly=monthly, dm=lambda d: f"{d[8:10]}.{d[5:7]}.{d[2:4]}", kr=lambda x: f"{x * 100_000:,.0f} kr".replace(",", " ") if x < 50 else f"{x:,.0f} kr".replace(",", " "),
        tiers=cfg["tiers"], hold=sim["hold_days"], skipped=sim["skipped"]["sterkt"],
        data_json=Markup(json.dumps(data)))
    out = Path(cfg["reports_dir"]) / "historikk.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
