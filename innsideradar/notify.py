"""Valgfri push-varsling til mobil via ntfy.sh (gratis app for iOS/Android).

Sett miljøvariabelen NTFY_TOPIC til et hemmelig emnenavn, og abonner på samme
emne i ntfy-appen. Varsler bare om selskaper med sterkt signal der det har
kommet et nytt innsidekjøp i rapportperioden.
"""

from __future__ import annotations

import logging
import os

import requests

log = logging.getLogger(__name__)


def build_message(report: dict, cfg: dict) -> str | None:
    start = report["start"].isoformat()
    hits = [c for c in report["top"]
            if c.score >= cfg["notify"]["min_score"]
            and any(s.trade["trade_date"] >= start for s in c.buys)]
    if not hits:
        return None
    lines = [f"{c.issuer_name} ({c.issuer_sign}) {c.score:.0f} – {c.reasons[0]}"
             for c in hits[: cfg["notify"]["max_items"]]]
    return "\n".join(lines)


def send(report: dict, cfg: dict, link: str | None = None) -> bool:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    msg = build_message(report, cfg)
    if not msg:
        return False
    headers = {"Title": f"Innsideradar: {report['title']}", "Tags": "chart_with_upwards_trend"}
    if link:
        headers["Click"] = link
    try:
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
        requests.post(f"{server}/{topic}", data=msg.encode("utf-8"), headers=headers, timeout=15)
        return True
    except requests.RequestException as exc:
        log.warning("Varsling feilet: %s", exc)
        return False


def _post(title: str, body: str, link: str | None, tags: str, priority: str = "default") -> bool:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    headers = {"Title": title, "Tags": tags, "Priority": priority}
    if link:
        headers["Click"] = link
    try:
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
        requests.post(f"{server}/{topic}", data=body.encode("utf-8"), headers=headers, timeout=15)
        return True
    except requests.RequestException as exc:
        log.warning("Varsling feilet: %s", exc)
        return False


def _kr(x: float) -> str:
    return f"{x:,.0f} kr".replace(",", " ")


def send_model(mp: dict, today, link: str | None = None) -> str | None:
    """Varsler for modellen: forberedelse (en uke før) og endelige ordre (kvartalets siste handelsdag)."""
    d = mp["dates"]
    od = mp.get("orders") or {}
    order_lines = [f"SELG {x['ticker']} ({x['shares']:.0f} aksjer)" for x in od.get("sells", [])]
    order_lines += [f"KJØP {x['name']} ({x['ticker']}) for ca. {_kr(x['amount'])}" for x in od.get("buys", [])]
    if today == d["prep"]:
        body = (f"Handledag {d['trade'].day}.{d['trade'].month}. Selg ca. {_kr(mp['need_from_fund'])} i indeksfondet nå, "
                f"så pengene er klare.\nForeløpige ordre:\n" + ("\n".join(order_lines) or "Ingen endringer"))
        return "forberedelse" if _post("Innsideradar: handledag om en uke", body, link, "calendar") else None
    if mp.get("signal_today"):
        body = f"Gjennomfør på neste handelsdag ({d['trade'].day}.{d['trade'].month}.):\n" + (
            "\n".join(order_lines) or "Ingen endringer i porteføljen dette kvartalet.")
        return "ordre" if _post("Innsideradar: kvartalets ordre", body, link, "chart_with_upwards_trend", "high") else None
    return None
