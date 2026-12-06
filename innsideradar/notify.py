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


def send_model(mp: dict, link: str | None = None) -> bool:
    """Varsel på kvartalets siste handelsdag: modellens ordre for neste handelsdag."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    od = mp.get("orders") or {}
    lines = [f"SELG {x['ticker']}" for x in od.get("sells", [])]
    lines += [f"KJØP {x['ticker']} for ca. {x['amount']:,.0f} kr".replace(",", " ") for x in od.get("buys", [])]
    if not lines:
        lines = ["Ingen endringer i porteføljen dette kvartalet."]
    headers = {"Title": "Innsideradar: kvartalets handler", "Tags": "calendar", "Priority": "high"}
    if link:
        headers["Click"] = link
    try:
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
        requests.post(f"{server}/{topic}", data="\n".join(lines).encode("utf-8"), headers=headers, timeout=15)
        return True
    except requests.RequestException as exc:
        log.warning("Varsling feilet: %s", exc)
        return False
