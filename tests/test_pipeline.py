"""Ende-til-ende-test med simulert Newsweb og Yahoo (ingen nettverk)."""

from datetime import date, timedelta

import pytest

from innsideradar.backtest import run_backtest
from innsideradar.config import load_config
from innsideradar.pipeline import update
from innsideradar.report import write_report
from innsideradar.store import Store

AS_OF = date(2026, 11, 30)


def d(days_ago: int) -> str:
    return (AS_OF - timedelta(days=days_ago)).isoformat() + "T18:00:00Z"


MESSAGES = [
    # Selskap A: klyngekjøp etter kursfall, engelsk + norsk tvilling for første kjøp
    dict(messageId=1, publishedTime=d(6), issuerSign="ALFA", issuerName="Alfa Tech ASA", title="Trade by primary insider",
         body="Kari Nilsen, CEO of Alfa Tech ASA, has today bought 200,000 shares at NOK 10.00 per share. "
              "Following the transaction, Kari Nilsen holds 300,000 shares."),
    dict(messageId=2, publishedTime=d(6), issuerSign="ALFA", issuerName="Alfa Tech ASA", title="Meldepliktig handel",
         body="Kari Nilsen, konsernsjef i Alfa Tech ASA, har i dag kjøpt 200 000 aksjer til kurs NOK 10,00 per aksje. "
              "Etter transaksjonen eier Kari Nilsen 300 000 aksjer."),
    dict(messageId=3, publishedTime=d(5), issuerSign="ALFA", issuerName="Alfa Tech ASA", title="Trade by primary insider",
         body="Per Berg, Chair of the Board of Alfa Tech ASA, has bought 150,000 shares at NOK 10.20 per share. "
              "After the transaction Per Berg owns 150,000 shares."),
    dict(messageId=4, publishedTime=d(4), issuerSign="ALFA", issuerName="Alfa Tech ASA", title="Trade by primary insider",
         body="Ola Dahl, CFO of Alfa Tech ASA, has bought 40,000 shares at NOK 10.10 per share. "
              "Updated holding after the transaction is 60,000 shares."),
    # Selskap B: styrehonorar i aksjer (program) – skal ikke gi signal
    dict(messageId=5, publishedTime=d(3), issuerSign="BETA", issuerName="Beta Fisk ASA", title="Mandatory notification of trade",
         body="In accordance with the AGM resolution, 20 % of the board remuneration is used to buy shares. "
              "Anne Lie, board member, bought 290 shares at NOK 206.20 per share."),
    # Selskap C: to innsidere selger
    dict(messageId=6, publishedTime=d(2), issuerSign="GAMMA", issuerName="Gamma Energi ASA", title="Trade by primary insider",
         body="Jon Sand, CEO of Gamma Energi ASA, has sold 500,000 shares at NOK 50.00 per share."),
    dict(messageId=7, publishedTime=d(1), issuerSign="GAMMA", issuerName="Gamma Energi ASA", title="Trade by primary insider",
         body="Liv Strand, CFO of Gamma Energi ASA, has sold 100,000 shares at NOK 49.00 per share."),
    # Selskap D: lite kjøp fra ansattvalgt
    dict(messageId=8, publishedTime=d(0), issuerSign="DELTA", issuerName="Delta Bank ASA", title="Trade by primary insider",
         body="Siri Moe, employee-elected board member of Delta Bank ASA, has bought 300 shares at NOK 150.00 per share."),
    # Melding uten gjenkjennbar handel (tabell)
    dict(messageId=9, publishedTime=d(0), issuerSign="EPS", issuerName="Epsilon ASA", title="Trade by primary insiders",
         body="Please see the attached table for details of the transactions."),
]


class FakeNewsweb:
    def list_messages(self, start, end):
        return [{k: v for k, v in m.items() if k != "body"} for m in MESSAGES
                if start.isoformat() <= m["publishedTime"][:10] <= end.isoformat()]

    def get_message(self, mid):
        m = next(m for m in MESSAGES if m["messageId"] == mid)
        return {"body": m["body"], "attachments": []}

    def get_attachment(self, mid, aid):
        return b""


class FakeYahoo:
    """ALFA: faller 30 % før kjøpene og stiger etterpå. Andre: flate."""

    def history(self, symbol, start, end=None):
        rows, day, price = [], start, 100.0
        end = end or AS_OF + timedelta(days=200)
        i = 0
        while day <= end:
            if day.weekday() < 5:
                if symbol == "ALFA.OL":
                    age = (AS_OF - day).days
                    price = 14.5 if age > 100 else (10 + 4.5 * age / 100 if age >= 0 else 10 * (1 + 0.002 * -age))
                    vol = 150_000
                elif symbol == "OSEBX.OL":
                    price = 1500 + i * 0.1
                    vol = 0
                else:
                    price, vol = 100.0, 500_000
                rows.append((day.isoformat(), price, vol))
                i += 1
            day += timedelta(days=1)
        return rows


@pytest.fixture()
def env(tmp_path):
    cfg = load_config()
    cfg["database"] = str(tmp_path / "db.sqlite")
    cfg["reports_dir"] = str(tmp_path / "reports")
    store = Store(cfg["database"])
    stats = update(store, cfg, AS_OF - timedelta(days=30), AS_OF, client=FakeNewsweb(), yahoo=FakeYahoo())
    return cfg, store, stats


def test_update_dedupes_twins_and_flags_program(env):
    cfg, store, stats = env
    trades = store.trades()
    assert stats["unparsed"] == 1
    alfa = [t for t in trades if t["issuer_sign"] == "ALFA"]
    assert len(alfa) == 3                       # norsk tvilling er slått sammen med engelsk
    assert {t["role"] for t in alfa} == {"CEO", "CHAIR", "CFO"}
    beta = [t for t in trades if t["issuer_sign"] == "BETA"]
    assert beta[0]["kind"] == "program"


def test_report_ranking(env):
    cfg, store, _ = env
    r = write_report(store, cfg, "weekly", AS_OF)
    top = r["top"]
    assert top and top[0].issuer_sign == "ALFA"
    assert top[0].tier == "Sterkt"
    assert top[0].n_insiders == 3
    assert any("kursfall" in x for x in top[0].reasons)
    assert all(c.issuer_sign != "BETA" for c in top)          # program gir ikke signal
    assert any(c.issuer_sign == "GAMMA" for c in r["sell_watch"])
    assert r["filtered"]["program"] == 1
    html = r["paths"]["html"].read_text()
    assert "Alfa Tech ASA" in html and "Rangering nå" in html
    assert r["paths"]["latest_md"].exists()


def test_daily_report_only_covers_last_day(env):
    cfg, store, _ = env
    r = write_report(store, cfg, "daily", AS_OF)   # mandag -> tar med helgen (3 dager)
    dates = {s.trade["trade_date"] for s in r["new_buys"]}
    assert dates <= {(AS_OF - timedelta(days=i)).isoformat() for i in range(3)}


def test_backtest_runs(env):
    cfg, store, _ = env
    bt = run_backtest(store, cfg, AS_OF - timedelta(days=3), AS_OF + timedelta(days=2), step_days=1)
    tiers = {e.tier for e in bt["events"]}
    assert "Sterkt" in tiers
    alfa = next(e for e in bt["events"] if e.issuer_sign == "ALFA")
    assert alfa.excess["1 mnd"] is not None and alfa.excess["1 mnd"] > 0


def test_history_page(env):
    from innsideradar.report import write_history
    cfg, store, _ = env
    out = write_history(store, cfg)
    # Testdataene dekker bare én måned – siden lages likevel når det finnes nok handelsdager
    if out:
        html = out.read_text()
        assert "Historiske resultater" in html and "OSEBX" in html


def test_clean_rows_removes_spikes_and_adjusts_splits():
    from innsideradar.prices import clean_rows
    rows = [("2024-01-0%d" % i, c, 100) for i, c in enumerate([10, 10.5, 300, 10.4, 10.6, 1.06, 1.1], 1)]
    cleaned = clean_rows(rows)
    closes = [c for _, c, _ in cleaned]
    assert 300 not in closes                       # sprett fjernet
    assert max(c / p for p, c in zip(closes, closes[1:])) < 1.5   # ingen kunstige hopp igjen


def _t(i, d, insider, role="BOARD", action="buy", value=500_000):
    return {"id": i, "message_id": i, "issuer_sign": "X", "issuer_name": "X ASA", "trade_date": d,
            "action": action, "kind": "market", "shares": value / 10, "price": 10.0, "value": value,
            "holding_after": None, "insider": insider, "role": role, "flags": []}


def test_cluster_window_counts_only_close_buys():
    from innsideradar.scoring import rank_companies
    cfg = load_config()
    cfg["cluster_window_days"] = 30
    spread_out = [_t(1, "2026-08-01", "A"), _t(2, "2026-09-15", "B"), _t(3, "2026-10-30", "C")]
    close = [_t(1, "2026-10-01", "A"), _t(2, "2026-10-10", "B"), _t(3, "2026-10-20", "C")]
    as_of = date(2026, 11, 1)
    s_far = rank_companies(spread_out, as_of, cfg, lambda s: [])[0]
    s_close = rank_companies(close, as_of, cfg, lambda s: [])[0]
    assert s_close.n_insiders == 3 and s_far.n_insiders == 1


def test_sell_penalty_only_after_rally():
    from innsideradar.scoring import rank_companies
    cfg = load_config()
    trades = [_t(1, "2026-10-01", "A", "CEO"), _t(2, "2026-10-20", "B", "CEO", "sell", 100_000),
              _t(3, "2026-10-21", "C", "CFO", "sell", 100_000)]
    as_of = date(2026, 11, 1)
    def flat(s):
        return [((date(2026, 1, 1) + timedelta(days=i)).isoformat(), 10.0, 1e5) for i in range(300)]
    def rally(s):
        return [((date(2026, 1, 1) + timedelta(days=i)).isoformat(), 5 + i * 0.03, 1e5) for i in range(300)]
    a = rank_companies(trades, as_of, cfg, flat)[0]
    b = rank_companies(trades, as_of, cfg, rally)[0]
    assert not any("selger" in w for w in a.warnings)
    assert any("selger" in w for w in b.warnings)


def test_model_orders_respect_min_position_and_buffer():
    from innsideradar.model import Candidate, model_cfg, orders
    m = model_cfg({})
    cands = [Candidate(f"S{i}.OL", f"S{i}", f"Selskap {i}", 0.5, 100 - i, 0, False, 100 - i) for i in range(20)]
    prices = {c.ticker: 10.0 for c in cands}
    # 35 000 kr i fond -> 3 aksjer à ca. 11 667 kr
    od = orders(cands, {}, 35_000, 0, prices, m)
    assert od["n"] == 3 and [b["ticker"] for b in od["buys"]] == ["S0", "S1", "S2"]
    assert all(b["amount"] >= m["min_position"] for b in od["buys"])
    # Eier S5 (innenfor buffer 2N=6) og S15 (utenfor) -> behold S5, selg S15
    od = orders(cands, {"S5": 1000, "S15": 1000}, 15_000, 0, prices, m)
    assert od["keep"] == ["S5"] and [x["ticker"] for x in od["sells"]] == ["S15"]


def test_rebalance_dates_skip_exchange_holidays():
    from innsideradar.model import last_trading_day, next_rebalance, model_cfg
    assert last_trading_day(2026, 12) == date(2026, 12, 30)     # 31.12 stengt
    assert last_trading_day(2024, 3) == date(2024, 3, 27)       # påske
    assert next_rebalance(date(2026, 12, 6), model_cfg({})) == date(2026, 12, 30)


def test_plan_dates_and_notifications(monkeypatch):
    from innsideradar import notify
    from innsideradar.model import model_cfg, plan_dates
    m = model_cfg({})
    d = plan_dates(date(2026, 12, 6), m)
    assert d["signal"] == date(2026, 12, 30) and d["trade"] == date(2027, 1, 4) and d["prep"] == date(2026, 12, 23)
    assert plan_dates(date(2027, 1, 4), m)["trade_now"]          # selve handledagen
    sent = []
    monkeypatch.setattr(notify, "_post", lambda title, body, link, tags, priority="default": sent.append((title, body)) or True)
    mp = {"dates": d, "need_from_fund": 20000, "signal_today": False,
          "orders": {"sells": [], "buys": [{"ticker": "X", "name": "X ASA", "amount": 20000}]}}
    assert notify.send_model(mp, date(2026, 12, 23)) == "forberedelse"
    assert "20 000 kr" in sent[-1][1]
    assert notify.send_model(mp, date(2026, 12, 10)) is None
    mp["signal_today"] = True
    assert notify.send_model(mp, date(2026, 12, 30)) == "ordre" and "KJØP X ASA" in sent[-1][1]


def test_ask_filter_rules(tmp_path):
    from innsideradar.model import Universe
    cfg = load_config()
    cfg["database"] = str(tmp_path / "db.sqlite")
    st = Store(cfg["database"])
    st.save_prices("OSEBX.OL", [((date(2026, 1, 1) + timedelta(days=i)).isoformat(), 1000.0, 0) for i in range(30)], "2026-12-05")
    st.save_instruments([{"ticker": "NOR", "isin": "NO0000000001", "market": "Oslo Børs"},
                         {"ticker": "BMU", "isin": "BMG000000001", "market": "Oslo Børs"},
                         {"ticker": "GRO", "isin": "NO0000000002", "market": "Euronext Growth Oslo"}], "2026-12-05")
    st.save_issuer_markets({"OLD": "MERK", "OLD2": "XOSL"})
    U = Universe(st, cfg)
    assert U.ask_ok("NOR.OL", "2026-12-04") and not U.ask_ok("BMU.OL", "2026-12-04")
    assert not U.ask_ok("GRO.OL", "2026-12-30") and U.ask_ok("GRO.OL", "2027-01-04")
    assert not U.ask_ok("OLD.OL", "2023-05-01") and U.ask_ok("OLD2.OL", "2023-05-01")   # avnotert, historikk
    assert not U.ask_ok("OLD2.OL", "2026-12-04")                                         # avnotert = ikke kjøpbar nå


def test_index_only_day_is_not_a_trading_day():
    """Julaften 2026: Yahoo hadde indekskurs, men ingen aksjekurser – listen ble tom."""
    from innsideradar.model import Universe

    U = Universe.__new__(Universe)
    days = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]
    U.bdays, U.bench = list(days), {d: 100.0 for d in days}
    U.px = {f"S{i}.OL": {d: (10.0, 1.0) for d in days[:3]} for i in range(30)}
    U.px["OBX.OL"] = {d: (10.0, 0.0) for d in days}
    U._drop_index_only_days()
    assert U.bdays == days[:3] and "2026-12-24" not in U.bench


def test_planned_deposits_count_towards_next_trade_day():
    from innsideradar.model import model_cfg, planned_deposits
    m = {**model_cfg({}), "monthly_saving": 10_000, "deposit_day": 29}
    got = planned_deposits(date(2026, 12, 8), date(2027, 1, 4), m)
    assert [(x["date"], x["to"]) for x in got] == [("2026-12-29", "cash")]
    assert planned_deposits(date(2026, 12, 29), date(2027, 1, 4), m) == []      # registrert: telles ikke to ganger
    got = planned_deposits(date(2026, 12, 29), date(2027, 4, 1), m)
    assert [(x["date"], x["to"]) for x in got] == [("2027-01-29", "fund"), ("2027-02-28", "fund"), ("2027-03-29", "cash")]
