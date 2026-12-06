"""Valgfri tolking med Claude for meldinger regex-parseren ikke klarer.

Slås på i config.yaml (llm.mode: fallback | always) og krever miljøvariabelen
ANTHROPIC_API_KEY. Typisk bruk er meldinger der detaljene står i tabeller
eller i vedlagt MAR-skjema (PDF), eller der flere innsidere handler i samme
melding. Med en liten modell koster det typisk noen få øre per melding.
"""

from __future__ import annotations

import json
import logging
import os
import re

from .parser import ParsedTrade, ROLE_RANK

log = logging.getLogger(__name__)

PROMPT = """Du får en børsmelding om meldepliktig handel for primærinnsidere fra Oslo Børs (utsteder: {issuer}).
Hent ut HVER enkelt handel i aksjer/egenkapitalbevis i utstederen. Svar KUN med en JSON-liste, uten annen tekst.
Hvert element:
{{"action": "buy"|"sell",
  "shares": tall,
  "price": kurs per aksje i NOK (tall; regn ut fra totalbeløp om nødvendig),
  "holding_after": innsiderens totale beholdning etter handelen inkl. nærstående (tall eller null),
  "insider": personens navn (for nærstående selskap: personen selskapet er knyttet til) eller null,
  "role": "CEO"|"CFO"|"CHAIR"|"BOARD"|"EXEC"|"EMPLOYEE_REP"|"OTHER",
  "kind": "market" (frivillig kjøp/salg i markedet) | "placement" (tegning i emisjon) | "program" (aksjeprogram, LTI, opsjoner, styrehonorar i aksjer, salg for å dekke skatt) | "other" (gave, arv, lån, pant, overføring mellom egne selskaper, derivater),
  "related": true hvis handelen er gjort av nærstående/eget selskap}}
Hvis meldingen ikke inneholder noen handel, svar [].

MELDING:
{text}"""


def available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def parse_with_llm(text: str, issuer: str, model: str, max_chars: int = 12_000) -> list[ParsedTrade]:
    try:
        import anthropic
    except ImportError:
        log.warning("Pakken 'anthropic' er ikke installert – hopper over LLM-tolking")
        return []
    client = anthropic.Anthropic()
    try:
        resp = client.messages.create(
            model=model,
            max_tokens=1500,
            messages=[{"role": "user", "content": PROMPT.format(issuer=issuer, text=text[:max_chars])}],
        )
        raw = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    except Exception as exc:
        log.warning("LLM-kall feilet: %s", exc)
        return []

    m = re.search(r"\[.*\]", raw, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []

    trades = []
    for it in items:
        try:
            shares, price = float(it["shares"]), float(it["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if shares <= 0 or not (0 < price < 100_000):
            continue
        role = it.get("role") if it.get("role") in ROLE_RANK else "OTHER"
        kind = it.get("kind") if it.get("kind") in {"market", "placement", "program", "other"} else "market"
        flags = (["nærstående"] if it.get("related") else []) + ([] if kind == "market" else [kind])
        try:
            holding = float(it["holding_after"]) if it.get("holding_after") is not None else None
        except (TypeError, ValueError):
            holding = None
        trades.append(ParsedTrade(
            action="sell" if str(it.get("action")).lower() == "sell" else "buy",
            shares=shares, price=price, value=round(shares * price, 2), kind=kind,
            holding_after=holding, insider=it.get("insider") or None, role=role, flags=flags,
        ))
    return trades
