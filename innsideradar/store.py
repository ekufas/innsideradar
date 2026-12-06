"""SQLite-lagring: meldinger, tolkede handler, kurser og rangeringshistorikk."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    message_id   INTEGER PRIMARY KEY,
    published    TEXT NOT NULL,          -- ISO tidspunkt
    issuer_sign  TEXT,
    issuer_name  TEXT,
    title        TEXT,
    body         TEXT,
    attach_text  TEXT,
    parser       TEXT,                   -- 'regex', 'llm', 'none'
    fetched_at   TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id   INTEGER NOT NULL,
    issuer_sign  TEXT NOT NULL,
    issuer_name  TEXT,
    trade_date   TEXT NOT NULL,          -- publiseringsdato (YYYY-MM-DD)
    action       TEXT NOT NULL,          -- 'buy' / 'sell'
    kind         TEXT NOT NULL,          -- 'market' / 'placement' / 'program' / 'other'
    shares       REAL NOT NULL,
    price        REAL NOT NULL,
    value        REAL NOT NULL,
    holding_after REAL,
    insider      TEXT,
    role         TEXT,
    flags        TEXT,                   -- JSON-liste
    dedupe_key   TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_trades_date ON trades(trade_date);
CREATE INDEX IF NOT EXISTS ix_trades_issuer ON trades(issuer_sign);
CREATE TABLE IF NOT EXISTS prices (
    symbol TEXT NOT NULL,
    date   TEXT NOT NULL,
    close  REAL NOT NULL,
    volume REAL,
    PRIMARY KEY (symbol, date)
);
CREATE TABLE IF NOT EXISTS price_meta (
    symbol      TEXT PRIMARY KEY,
    last_fetch  TEXT,
    missing     INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS instruments (
    ticker   TEXT PRIMARY KEY,
    name     TEXT,
    isin     TEXT,
    market   TEXT,
    updated  TEXT
);
CREATE TABLE IF NOT EXISTS issuer_markets (
    ticker   TEXT PRIMARY KEY,
    markets  TEXT
);
CREATE TABLE IF NOT EXISTS signals (
    run_date     TEXT NOT NULL,
    issuer_sign  TEXT NOT NULL,
    issuer_name  TEXT,
    score        REAL NOT NULL,
    tier         TEXT,
    price        REAL,
    PRIMARY KEY (run_date, issuer_sign)
);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # -- meldinger -----------------------------------------------------------
    def known_message_ids(self) -> set[int]:
        return {r[0] for r in self.conn.execute("SELECT message_id FROM messages")}

    def save_message(self, m: dict) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO messages
               (message_id, published, issuer_sign, issuer_name, title, body, attach_text, parser)
               VALUES (:message_id, :published, :issuer_sign, :issuer_name, :title, :body,
                       :attach_text, :parser)""", m)

    def messages(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM messages ORDER BY published"))

    # -- handler -------------------------------------------------------------
    def save_trade(self, t: dict) -> bool:
        """Lagrer handelen. Returnerer False hvis den allerede finnes (f.eks. norsk/engelsk tvilling)."""
        key = "|".join([t["issuer_sign"], t["trade_date"], t["action"],
                        str(int(round(t["shares"]))), f"{t['price']:.2f}"])
        row = dict(t, flags=json.dumps(t.get("flags", [])), dedupe_key=key)
        # Tvilling der den ene meldingen mangler kurs (kurs=0): behandle som samme handel
        twin_q = """SELECT id, price FROM trades WHERE issuer_sign=? AND trade_date=? AND action=?
                    AND ROUND(shares)=ROUND(?) AND (price=0) != (?=0)"""
        twin = self.conn.execute(twin_q, (t["issuer_sign"], t["trade_date"], t["action"],
                                          t["shares"], t["price"])).fetchone()
        if twin:
            if t["price"] > 0:  # vi har nå ekte kurs – oppdater raden som manglet den
                self.conn.execute("UPDATE trades SET price=?, value=?, dedupe_key=? WHERE id=?",
                                  (t["price"], t["value"], key, twin["id"]))
            self.conn.execute(
                """UPDATE trades SET insider=COALESCE(insider, ?), role=COALESCE(role, ?),
                   holding_after=COALESCE(holding_after, ?) WHERE id=?""",
                (row.get("insider"), row.get("role"), row.get("holding_after"), twin["id"]))
            return False
        existing = self.conn.execute(
            "SELECT id, insider, role, holding_after FROM trades WHERE dedupe_key=?", (key,)
        ).fetchone()
        if existing:
            # Fyll inn felter tvillingmeldingen manglet (navn, rolle, beholdning).
            self.conn.execute(
                """UPDATE trades SET insider=COALESCE(insider, ?), role=COALESCE(role, ?),
                   holding_after=COALESCE(holding_after, ?) WHERE id=?""",
                (row.get("insider"), row.get("role"), row.get("holding_after"), existing["id"]))
            return False
        self.conn.execute(
            """INSERT INTO trades (message_id, issuer_sign, issuer_name, trade_date, action, kind,
               shares, price, value, holding_after, insider, role, flags, dedupe_key)
               VALUES (:message_id, :issuer_sign, :issuer_name, :trade_date, :action, :kind,
               :shares, :price, :value, :holding_after, :insider, :role, :flags, :dedupe_key)""",
            {k: row.get(k) for k in ("message_id", "issuer_sign", "issuer_name", "trade_date",
                                      "action", "kind", "shares", "price", "value",
                                      "holding_after", "insider", "role", "flags", "dedupe_key")})
        return True

    def fill_missing_prices(self, symbol_for) -> int:
        """Sett kurs = sluttkurs på handelsdagen for handler der meldingen ikke oppga kurs."""
        n = 0
        for r in self.conn.execute("SELECT id, issuer_sign, trade_date, shares FROM trades WHERE price=0").fetchall():
            row = self.conn.execute(
                "SELECT close FROM prices WHERE symbol=? AND date<=? AND close>0 ORDER BY date DESC LIMIT 1",
                (symbol_for(r["issuer_sign"]), r["trade_date"])).fetchone()
            if row:
                self.conn.execute("UPDATE trades SET price=?, value=? WHERE id=?",
                                  (row["close"], row["close"] * r["shares"], r["id"]))
                n += 1
        return n

    def delete_trades(self) -> None:
        self.conn.execute("DELETE FROM trades")

    def trades(self, since: str | None = None, until: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM trades WHERE price > 0", []
        if since:
            q += " AND trade_date >= ?"; args.append(since)
        if until:
            q += " AND trade_date <= ?"; args.append(until)
        rows = []
        for r in self.conn.execute(q + " ORDER BY trade_date, id", args):
            d = dict(r)
            d["flags"] = json.loads(d["flags"] or "[]")
            rows.append(d)
        return rows

    # -- kurser --------------------------------------------------------------
    def save_prices(self, symbol: str, rows: list[tuple[str, float, float]], fetched: str) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO prices(symbol, date, close, volume) VALUES (?,?,?,?)",
            [(symbol, d, c, v) for d, c, v in rows])
        self.conn.execute(
            "INSERT OR REPLACE INTO price_meta(symbol, last_fetch, missing) VALUES (?,?,?)",
            (symbol, fetched, 0 if (rows or self.last_price_date(symbol)) else 1))

    def price_meta(self, symbol: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM price_meta WHERE symbol=?", (symbol,)).fetchone()

    def prices(self, symbol: str) -> list[tuple[str, float, float]]:
        from .prices import clean_rows, despike
        rows = [(r["date"], r["close"], r["volume"]) for r in self.conn.execute(
            "SELECT date, close, volume FROM prices WHERE symbol=? ORDER BY date", (symbol,))]
        if symbol.endswith("=X") or symbol.startswith("^") or symbol in ("ACWI", "OBX.OL", "OSEBX.OL"):
            # Valuta og indekser beveger seg sjelden mer enn 4 % på en dag: strengere rensing av sprett
            return despike(rows, tol=0.06 if symbol.endswith("=X") else 0.12)
        return clean_rows(rows)

    def last_price_date(self, symbol: str) -> str | None:
        r = self.conn.execute("SELECT MAX(date) FROM prices WHERE symbol=?", (symbol,)).fetchone()
        return r[0] if r else None

    def first_price_date(self, symbol: str) -> str | None:
        r = self.conn.execute("SELECT MIN(date) FROM prices WHERE symbol=?", (symbol,)).fetchone()
        return r[0] if r else None

    # -- instrumenter (ISIN og markedsplass, for ASK-filter) -----------------
    def save_instruments(self, rows: list[dict], updated: str) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO instruments(ticker, name, isin, market, updated) VALUES (?,?,?,?,?)",
            [(r["ticker"], r.get("name"), r.get("isin"), r.get("market"), updated) for r in rows])

    def save_issuer_markets(self, pairs: dict[str, str]) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO issuer_markets(ticker, markets) VALUES (?,?)", list(pairs.items()))

    def issuer_markets(self) -> dict[str, str]:
        return {r[0]: r[1] or "" for r in self.conn.execute("SELECT ticker, markets FROM issuer_markets")}

    def instruments(self) -> dict[str, dict]:
        return {r["ticker"]: dict(r) for r in self.conn.execute("SELECT * FROM instruments")}

    # -- signaler ------------------------------------------------------------
    def save_signals(self, run_date: str, ranked: list[dict]) -> None:
        self.conn.execute("DELETE FROM signals WHERE run_date=?", (run_date,))
        self.conn.executemany(
            "INSERT INTO signals(run_date, issuer_sign, issuer_name, score, tier, price) VALUES (?,?,?,?,?,?)",
            [(run_date, c["issuer_sign"], c["issuer_name"], c["score"], c["tier"], c.get("last_price"))
             for c in ranked])

    def signals(self, since: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM signals", []
        if since:
            q += " WHERE run_date >= ?"; args.append(since)
        return [dict(r) for r in self.conn.execute(q + " ORDER BY run_date", args)]
