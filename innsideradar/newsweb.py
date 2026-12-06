"""Klient for Oslo Børs Newsweb sitt (udokumenterte) JSON-API.

Newsweb (newsweb.oslobors.no) er en React-app som henter data fra
api3.oslo.oslobors.no. Kategori 1102 er "Meldepliktig handel for
primærinnsidere" (MAR artikkel 19).

APIet er ikke offisielt dokumentert og kan endres uten varsel. All tolkning
av svarene er derfor defensiv, og `innsideradar doctor` sjekker at formatet
fortsatt er som forventet.
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from typing import Any

import requests

log = logging.getLogger(__name__)

API_BASE = "https://api3.oslo.oslobors.no"
CATEGORY_INSIDER = 1102
MESSAGE_URL = "https://newsweb.oslobors.no/message/{message_id}"

HEADERS = {
    "Origin": "https://newsweb.oslobors.no",
    "Referer": "https://newsweb.oslobors.no/",
    "User-Agent": "Mozilla/5.0 (innsideradar; personal research tool)",
    "Accept": "application/json",
}


class NewswebError(RuntimeError):
    pass


def _data(payload: Any) -> dict:
    """Pakk ut `data`-feltet uansett om APIet returnerer {data: {...}} eller {...}."""
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    if isinstance(payload, dict):
        return payload
    raise NewswebError(f"Uventet svarformat: {type(payload).__name__}")


class NewswebClient:
    def __init__(
        self,
        session: requests.Session | None = None,
        timeout: float = 20,
        pause: float = 0.15,
        retries: int = 3,
    ) -> None:
        self.session = session or requests.Session()
        self.session.headers.update(HEADERS)
        self.timeout = timeout
        self.pause = pause
        self.retries = retries

    # -- lavnivå -------------------------------------------------------------
    def _get(self, path: str, params: dict) -> Any:
        url = f"{API_BASE}{path}"
        last_exc: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    raise NewswebError(f"HTTP {r.status_code}")
                r.raise_for_status()
                time.sleep(self.pause)
                return r.json()
            except (requests.RequestException, NewswebError, ValueError) as exc:
                last_exc = exc
                wait = 2**attempt
                log.warning("Newsweb %s feilet (%s), forsøk %d/%d – venter %ds",
                            path, exc, attempt, self.retries, wait)
                time.sleep(wait)
        raise NewswebError(f"Ga opp {url} {params}: {last_exc}")

    # -- meldingsliste -------------------------------------------------------
    def list_messages(
        self, from_date: date, to_date: date, category: int = CATEGORY_INSIDER,
        chunk_days: int = 14,
    ) -> list[dict]:
        """Alle meldinger i kategorien mellom to datoer (inklusive).

        Henter i biter for å unngå at APIet kutter lange perioder
        (`overflow`). Hvis en bit likevel er kuttet, deles den videre.
        """
        out: dict[int, dict] = {}
        start = from_date
        while start <= to_date:
            end = min(start + timedelta(days=chunk_days - 1), to_date)
            for msg in self._list_range(start, end, category):
                out[int(msg["messageId"])] = msg
            start = end + timedelta(days=1)
        return sorted(out.values(), key=lambda m: m.get("publishedTime", ""))

    def _list_range(self, start: date, end: date, category: int) -> list[dict]:
        payload = self._get("/v1/newsreader/list", {
            "category": category,
            "fromDate": start.isoformat(),
            "toDate": end.isoformat(),
        })
        data = _data(payload)
        messages = data.get("messages")
        if messages is None:
            raise NewswebError(f"Fant ikke 'messages' i svaret. Nøkler: {list(data)}")
        if data.get("overflow") and start < end:
            mid = start + (end - start) // 2
            log.info("Overflow %s–%s, deler opp", start, end)
            return (self._list_range(start, mid, category)
                    + self._list_range(mid + timedelta(days=1), end, category))
        return messages

    # -- enkeltmelding -------------------------------------------------------
    def get_message(self, message_id: int) -> dict:
        data = _data(self._get("/v1/newsreader/message", {"messageId": message_id}))
        msg = data.get("message", data)
        if not isinstance(msg, dict):
            raise NewswebError(f"Uventet meldingsformat for {message_id}")
        return msg

    def get_attachment(self, message_id: int, attachment_id: int) -> bytes:
        url = f"{API_BASE}/v1/newsreader/attachment"
        r = self.session.get(url, params={"messageId": message_id,
                                          "attachmentId": attachment_id},
                             timeout=self.timeout)
        r.raise_for_status()
        time.sleep(self.pause)
        return r.content


def attachment_text(content: bytes, name: str) -> str:
    """Tekst fra PDF/XLSX-vedlegg (mange innsidemeldinger legger MAR-skjemaet ved)."""
    import io

    lname = name.lower()
    try:
        if lname.endswith(".pdf"):
            import pdfplumber

            with pdfplumber.open(io.BytesIO(content)) as pdf:
                return "\n".join((p.extract_text() or "") for p in pdf.pages[:6])
        if lname.endswith((".xlsx", ".xlsm")):
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            lines = []
            for ws in wb.worksheets[:3]:
                for row in ws.iter_rows(values_only=True):
                    cells = [str(c) for c in row if c not in (None, "")]
                    if cells:
                        lines.append(" | ".join(cells))
            return "\n".join(lines)
    except Exception as exc:  # vedlegg er best effort
        log.debug("Kunne ikke lese vedlegg %s: %s", name, exc)
    return ""
