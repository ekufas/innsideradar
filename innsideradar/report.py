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
                        key=lambda c: -c.sell_value)[:10]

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
{% for c in r.sell_watch %}<tr><td>{{ c.issuer_name }} <span class="tick">{{ c.issuer_sign }}</span></td><td class="n">{{ nok(c.sell_value) }}</td><td class="n">{{ nok(c.buy_value) }}</td></tr>{% endfor %}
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
    """Forside med lenker til siste rapporter – fin å legge på hjemskjermen på mobilen."""
    out = Path(cfg["reports_dir"])
    labels = [("siste-daily.html", "Dagsrapport"), ("siste-weekly.html", "Ukesrapport"),
              ("siste-monthly.html", "Månedsrapport"), ("siste-yearly.html", "Årsrapport"),
              ("backtest.txt", "Backtest")]
    links = [(f, l) for f, l in labels if (out / f).exists()]
    top, as_of = [], ""
    rj = out / "rangering.json"
    if rj.exists():
        data = json.loads(rj.read_text(encoding="utf-8"))
        as_of = fmt_date(data["as_of"])
        top = [c for c in data["signals"] if c["tier"] != "—"][:10]
    html = Environment(autoescape=True).from_string(INDEX).render(links=links, top=top, as_of=as_of)
    (out / "index.html").write_text(html, encoding="utf-8")
