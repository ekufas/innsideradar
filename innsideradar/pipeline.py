"""Oppdatering: hent nye meldinger, tolk dem, lagre handler og oppdater kurser."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from . import llm_parser
from .newsweb import NewswebClient, attachment_text
from .parser import ParsedTrade, parse_text
from .prices import YahooPrices, yahoo_symbol
from .store import Store

log = logging.getLogger(__name__)


def _msg_text(msg: dict) -> str:
    return "\n".join(x for x in (msg.get("title"), msg.get("body"), msg.get("attach_text")) if x)


def _parse_message(msg: dict, cfg: dict) -> tuple[list[ParsedTrade], str]:
    """Regex først, Claude som reserve (eller alltid) hvis slått på."""
    mode = cfg["llm"]["mode"]
    text = "\n".join(x for x in (msg.get("title"), msg.get("body")) if x)
    trades = [] if mode == "always" else parse_text(text)
    if not trades and msg.get("attach_text"):
        trades = parse_text(msg["attach_text"])

    needs_llm = mode == "always" or (
        mode == "fallback" and (not trades or any(t.holding_after is None for t in trades)))
    if needs_llm and llm_parser.available():
        llm_trades = llm_parser.parse_with_llm(_msg_text(msg), msg.get("issuer_name") or "",
                                               cfg["llm"]["model"])
        if llm_trades:
            return llm_trades, "llm"
    return trades, ("regex" if trades else "none")


def _save_trades(store: Store, msg: dict, trades: list[ParsedTrade]) -> int:
    n = 0
    for t in trades:
        row = t.as_dict()
        row.update(message_id=msg["message_id"], issuer_sign=msg["issuer_sign"],
                   issuer_name=msg["issuer_name"], trade_date=msg["published"][:10])
        n += store.save_trade(row)
    return n


def fetch_messages(store: Store, cfg: dict, start: date, end: date,
                   client: NewswebClient | None = None, workers: int = 6) -> dict:
    client = client or NewswebClient()
    listing = client.list_messages(start, end)
    # Markedsplass per utsteder (Oslo Børs / Expand / Growth) – brukes av ASK-filteret
    mk = {m.get("issuerSign"): ",".join(m.get("markets") or []) for m in listing if m.get("issuerSign") and m.get("markets")}
    if mk:
        with store.tx():
            store.save_issuer_markets(mk)
    known = store.known_message_ids()
    new = [m for m in listing if int(m["messageId"]) not in known]
    log.info("%d meldinger i perioden, %d nye", len(listing), len(new))
    read_attach = cfg["llm"].get("read_attachments", True)

    def fetch_one(m: dict) -> dict | None:
        mid = int(m["messageId"])
        try:
            full = client.get_message(mid)
        except Exception as exc:
            log.warning("Kunne ikke hente melding %s: %s", mid, exc)
            return None
        attach = ""
        body = full.get("body") or ""
        if read_attach and len(body) < 400:  # detaljene står trolig i vedlegget
            for a in (full.get("attachments") or [])[:2]:
                aid = a.get("id", a.get("attachmentId"))
                name = a.get("name") or a.get("fileName") or ""
                try:
                    attach += attachment_text(client.get_attachment(mid, aid), name) + "\n"
                except Exception as exc:
                    log.debug("Vedlegg %s/%s feilet: %s", mid, aid, exc)
        return {
            "message_id": mid,
            "published": m.get("publishedTime") or full.get("publishedTime") or "",
            "issuer_sign": m.get("issuerSign") or full.get("issuerSign") or "",
            "issuer_name": m.get("issuerName") or full.get("issuerName") or "",
            "title": m.get("title") or full.get("title") or "",
            "body": body,
            "attach_text": attach.strip(),
        }

    with ThreadPoolExecutor(max_workers=workers) as ex:
        fetched = [f for f in ex.map(fetch_one, new) if f]

    stats = {"listed": len(listing), "new": len(new), "parsed": 0, "unparsed": 0, "trades": 0}
    # Engelske meldinger først, slik at de "vinner" over norske tvillinger
    fetched.sort(key=lambda m: (m["published"][:10], m["issuer_sign"], "aksjer" in m["body"].lower()))
    with store.tx():
        for msg in fetched:
            trades, parser = _parse_message(msg, cfg)
            msg["parser"] = parser
            store.save_message(msg)
            stats["trades"] += _save_trades(store, msg, trades)
            stats["parsed" if trades else "unparsed"] += 1
    return stats


def reparse(store: Store, cfg: dict) -> dict:
    """Tolk alle lagrede meldinger på nytt (etter forbedringer i parseren)."""
    stats = {"messages": 0, "trades": 0}
    with store.tx():
        store.delete_trades()
        msgs = [dict(m) for m in store.messages()]
        msgs.sort(key=lambda m: (m["published"][:10], m["issuer_sign"], "aksjer" in (m["body"] or "").lower()))
        for msg in msgs:
            trades, parser = _parse_message(msg, cfg)
            msg["parser"] = parser
            store.save_message(msg)
            stats["trades"] += _save_trades(store, msg, trades)
            stats["messages"] += 1
        stats["prices_filled"] = store.fill_missing_prices(lambda s: yahoo_symbol(s, cfg.get("symbol_overrides")))
    return stats


def refresh_prices(store: Store, cfg: dict, symbols: set[str], history_start: date,
                   yahoo: YahooPrices | None = None, workers: int = 6, full: bool = False) -> int:
    """Hent kurser for selskaper med handler (+ referanseindeksen). Maks én gang per dag per symbol."""
    yahoo = yahoo or YahooPrices()
    today = date.today().isoformat()
    need_from = history_start - timedelta(days=150)  # 60 handelsdager før første handel + margin
    todo: list[tuple[str, date]] = []
    for sym in symbols | {cfg["benchmark"]}:
        meta = store.price_meta(sym)
        first = store.first_price_date(sym)
        has_history = bool(first and first <= (need_from + timedelta(days=10)).isoformat())
        if meta and meta["last_fetch"] == today and (not full or has_history or meta["missing"]):
            continue
        if meta and meta["missing"] and meta["last_fetch"] and \
                (date.today() - date.fromisoformat(meta["last_fetch"])).days < 7:
            continue  # symbol uten kursdata – prøv igjen om en uke
        last = store.last_price_date(sym)
        if first and last and (not full or has_history):
            todo.append((sym, date.fromisoformat(last) - timedelta(days=7)))  # bare nye dager
        else:
            todo.append((sym, need_from))

    def get(item):
        sym, start = item
        return sym, yahoo.history(sym, start)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(get, todo))
    with store.tx():
        for sym, rows in results:
            store.save_prices(sym, rows, today)
    return len(todo)


EURONEXT_CSV = "https://live.euronext.com/en/pd_es/data/stocks/download?mics=XOSL%2CMERK%2CXOAS"


def refresh_instruments(store: Store, session=None) -> int:
    """ISIN og markedsplass for alle aksjer på Oslo Børs, Expand og Growth (Euronext sin aksjeliste)."""
    import csv
    import io

    import requests

    s = session or requests.Session()
    try:
        r = s.post(EURONEXT_CSV, timeout=60, headers={"User-Agent": "Mozilla/5.0"},
                   data={"args[initialLetter]": "", "args[fe_type]": "csv", "args[fe_decimal_separator]": ".",
                         "args[fe_date_format]": "d/m/Y"})
        r.raise_for_status()
        rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig", errors="replace")), delimiter=";"))
    except Exception as exc:
        log.warning("Kunne ikke hente instrumentliste fra Euronext: %s", exc)
        return 0
    out = [{"ticker": (x.get("Symbol") or "").strip(), "name": x.get("Name"), "isin": (x.get("ISIN") or "").strip(),
            "market": x.get("Market")} for x in rows if len((x.get("ISIN") or "").strip()) == 12]
    if len(out) < 100:  # sannsynligvis feil format – ikke overskriv
        log.warning("Instrumentlisten så feil ut (%d rader) – beholder forrige", len(out))
        return 0
    with store.tx():
        store.conn.execute("DELETE FROM instruments")
        store.save_instruments(out, date.today().isoformat())
    return len(out)


def update(store: Store, cfg: dict, start: date, end: date | None = None,
           client: NewswebClient | None = None, yahoo: YahooPrices | None = None,
           full_prices: bool = False) -> dict:
    end = end or datetime.now(timezone.utc).date()
    stats = fetch_messages(store, cfg, start, end, client=client)
    rows = store.conn.execute("SELECT DISTINCT issuer_sign FROM trades").fetchall()
    symbols = {yahoo_symbol(r[0], cfg.get("symbol_overrides")) for r in rows}
    # Hold også kursene for hele børsen oppdatert (brukes av momentummodellen)
    symbols |= {r[0] for r in store.conn.execute("SELECT symbol FROM price_meta WHERE missing = 0")}
    # Globalt indeksfond i NOK (parkeringsplass) og lange referanseserier for 10–20 års historikk
    symbols |= {"ACWI", "USDNOK=X", "OBX.OL", "^990100-USD-STRD"}
    stats["instruments"] = refresh_instruments(store)
    first = store.conn.execute("SELECT MIN(trade_date) FROM trades").fetchone()[0] or start.isoformat()
    stats["price_symbols_refreshed"] = refresh_prices(store, cfg, symbols, date.fromisoformat(first), yahoo=yahoo, full=full_prices)
    with store.tx():
        stats["prices_filled"] = store.fill_missing_prices(lambda s: yahoo_symbol(s, cfg.get("symbol_overrides")))
    return stats
