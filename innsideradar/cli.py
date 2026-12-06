"""Kommandolinje: `python -m innsideradar <kommando>` (eller `innsideradar <kommando>` etter installasjon)."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import load_config
from .store import Store

OSLO = ZoneInfo("Europe/Oslo")


def today_oslo() -> date:
    return datetime.now(timezone.utc).astimezone(OSLO).date()


def auto_periods(d: date) -> list[str]:
    """Hvilke rapporter skal lages i dag? Dag (hverdager), uke på mandager, måned den 1., år 2. januar."""
    periods = ["daily"] if d.weekday() < 5 else []
    if d.weekday() == 0:
        periods.append("weekly")
    if d.day == 1:
        periods.append("monthly")
    if d.month == 1 and d.day == 2:
        periods.append("yearly")
    return periods


def cmd_update(args, cfg, store):
    from .pipeline import update

    start = date.fromisoformat(args.from_date) if args.from_date else today_oslo() - timedelta(days=args.days)
    stats = update(store, cfg, start, full_prices=args.full_prices)
    print(f"Meldinger: {stats['listed']} i perioden, {stats['new']} nye · "
          f"tolket {stats['parsed']}, ikke tolket {stats['unparsed']} · {stats['trades']} nye handler · "
          f"kurser oppdatert for {stats['price_symbols_refreshed']} symboler")


def cmd_backfill(args, cfg, store):
    args.from_date, args.full_prices = args.from_date, True
    cmd_update(args, cfg, store)


def cmd_report(args, cfg, store):
    from .report import write_report

    as_of = date.fromisoformat(args.date) if args.date else today_oslo()
    periods = auto_periods(as_of) if args.period == "auto" else [args.period]
    if not periods:
        print("Ingen rapport i dag (helg).")
    reports = []
    if periods or args.period != "auto":
        try:
            from .model import build_model_page
            root = Path(cfg["database"]).resolve().parent.parent
            mp = build_model_page(store, cfg, root / "portfolio.yaml", os.environ.get("GITHUB_REPOSITORY"),
                                  today=as_of)
            if mp:
                print(f"Modell: {mp['path']} · handledag {mp['dates']['trade']}")
                args._model = mp
        except Exception as exc:
            logging.warning("Modellside feilet: %s", exc)
    for p in periods:
        r = write_report(store, cfg, p, as_of)
        reports.append(r)
        print(f"{r['title']}: {r['paths']['html']}")
        for c in r["top"][:5]:
            print(f"  {c.score:5.1f} {c.tier:<8} {c.issuer_name} ({c.issuer_sign}) – {c.reasons[0]}")
    return reports


def cmd_run(args, cfg, store):
    """Det som kjøres automatisk: oppdater siste dager, lag rapporter, send varsel."""
    from . import notify

    args.from_date, args.full_prices = None, False
    cmd_update(args, cfg, store)
    reports = cmd_report(args, cfg, store)
    link = os.environ.get("REPORT_URL")
    if cfg.get("notify", {}).get("insider_daily"):
        for r in reports:
            if r["period"] == "daily" and notify.send(r, cfg, link):
                print("Innsidevarsel sendt")
    mp = getattr(args, "_model", None)
    if mp:
        sent = notify.send_model(mp, today_oslo(), link)
        if sent:
            print(f"Modellvarsel sendt: {sent}")


def cmd_universe(args, cfg, store):
    """Hent kurser for alle selskaper som har sendt innsidemeldinger (≈ hele Oslo Børs)."""
    from .pipeline import refresh_prices
    from .prices import yahoo_symbol

    signs = [r[0] for r in store.conn.execute(
        "SELECT DISTINCT issuer_sign FROM messages WHERE issuer_sign <> ''")]
    symbols = {yahoo_symbol(s, cfg.get("symbol_overrides")) for s in signs}
    start = date.fromisoformat(args.from_date)
    n = refresh_prices(store, cfg, symbols, start + timedelta(days=150), full=True)
    with_data = store.conn.execute("SELECT COUNT(DISTINCT symbol) FROM prices").fetchone()[0]
    print(f"Kurser hentet for {n} symboler · {with_data} symboler med kursdata totalt")


def cmd_notify_test(args, cfg, store):
    """Send et testvarsel til ntfy-emnet i NTFY_TOPIC."""
    from . import notify

    if not os.environ.get("NTFY_TOPIC"):
        sys.exit("NTFY_TOPIC er ikke satt")
    ok = notify._post("Innsideradar: testvarsel", "Varslene virker! Du får varsel en uke før hver handledag "
                      "og kvelden før med de endelige ordrene.", os.environ.get("REPORT_URL"), "white_check_mark")
    print("Testvarsel sendt" if ok else "Testvarsel feilet")
    sys.exit(0 if ok else 1)


def cmd_backtest(args, cfg, store):
    from .backtest import format_backtest, run_backtest

    trades = store.trades()
    if not trades:
        sys.exit("Ingen handler i databasen. Kjør først: innsideradar backfill --from 2023-01-01")
    first = date.fromisoformat(trades[0]["trade_date"]) + timedelta(days=cfg["ranking_window_days"] // 2)
    start = date.fromisoformat(args.from_date) if args.from_date else first
    end = date.fromisoformat(args.to_date) if args.to_date else today_oslo() - timedelta(days=30)
    bt = run_backtest(store, cfg, start, end)
    text = format_backtest(bt)
    print(text)
    out = Path(cfg["reports_dir"]) / "backtest.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = ["dato;ticker;selskap;nivå;score;" + ";".join(f"meravk {h}" for h in ("1 mnd", "3 mnd", "6 mnd"))]
    for e in bt["events"]:
        rows.append(";".join([e.date, e.issuer_sign, e.issuer_name, e.tier, f"{e.score:.0f}"] +
                             ["" if v is None else f"{v:.4f}" for v in e.excess.values()]))
    out.write_text(text + "\n", encoding="utf-8")
    out.with_suffix(".csv").write_text("\n".join(rows), encoding="utf-8")
    from .report import write_index
    write_index(cfg)
    print(f"\nAlle signaler: {out.with_suffix('.csv')}")


def cmd_reparse(args, cfg, store):
    from .pipeline import reparse

    s = reparse(store, cfg)
    print(f"Tolket {s['messages']} meldinger på nytt → {s['trades']} handler")


def cmd_show(args, cfg, store):
    from .report import nok

    sign = args.ticker.upper()
    rows = [t for t in store.trades() if t["issuer_sign"] == sign]
    if not rows:
        sys.exit(f"Ingen handler for {sign}")
    print(f"{rows[0]['issuer_name']} ({sign})")
    for t in rows[-40:]:
        inc = ""
        if t["holding_after"] and t["action"] == "buy" and t["holding_after"] > t["shares"]:
            inc = f" (+{t['shares'] / (t['holding_after'] - t['shares']) * 100:.0f} %)"
        print(f"  {t['trade_date']} {t['action']:<4} {t['kind']:<9} {nok(t['value']):>11}  "
              f"{t['insider'] or '–'} [{t['role']}]{inc}")


def cmd_doctor(args, cfg, store):
    """Sjekker at Newsweb og Yahoo svarer og at formatet er som forventet."""
    from .newsweb import NewswebClient
    from .parser import parse_text
    from .prices import YahooPrices

    ok = True
    try:
        c = NewswebClient(retries=1)
        msgs = c.list_messages(today_oslo() - timedelta(days=7), today_oslo())
        print(f"✓ Newsweb: {len(msgs)} innsidemeldinger siste 7 dager")
        if msgs:
            m = c.get_message(int(msgs[-1]["messageId"]))
            trades = parse_text((m.get("title") or "") + "\n" + (m.get("body") or ""))
            print(f"✓ Siste melding: {msgs[-1].get('issuerName')} – {msgs[-1].get('title')}")
            print(f"  Tolket: {[t.as_dict() for t in trades] or 'ingen handel funnet'}")
            print(f"  Felter i listen: {sorted(msgs[-1].keys())}")
    except Exception as exc:
        ok = False
        print(f"✗ Newsweb feilet: {exc}")
    rows = YahooPrices().history(cfg["benchmark"], today_oslo() - timedelta(days=10))
    if rows:
        print(f"✓ Yahoo: {cfg['benchmark']} siste kurs {rows[-1][1]:.2f} ({rows[-1][0]})")
    else:
        ok = False
        print(f"✗ Yahoo: fikk ingen kurser for {cfg['benchmark']}")
    if os.environ.get("NTFY_TOPIC"):
        from .notify import _post
        ok_n = _post("Innsideradar: testvarsel", "Varslene virker. Neste varsel kommer en uke før handledagen.",
                     os.environ.get("REPORT_URL"), "white_check_mark")
        print("✓ Testvarsel sendt til ntfy" if ok_n else "✗ Testvarsel feilet")
    else:
        print("  NTFY_TOPIC er ikke satt – ingen varsler")
    n = store.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    unparsed = store.conn.execute("SELECT COUNT(*) FROM messages WHERE parser='none'").fetchone()[0]
    total = store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    print(f"  Database: {total} meldinger, {n} handler, {unparsed} meldinger uten tolket handel")
    sys.exit(0 if ok else 1)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="innsideradar", description="Screening av innsidekjøp på Oslo Børs")
    ap.add_argument("--config", help="sti til config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("update", help="hent nye innsidemeldinger og kurser")
    p.add_argument("--days", type=int, default=10)
    p.add_argument("--from", dest="from_date")
    p.add_argument("--full-prices", action="store_true")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("backfill", help="hent historikk (første gang), f.eks. --from 2023-01-01")
    p.add_argument("--from", dest="from_date", required=True)
    p.add_argument("--days", type=int, default=0)
    p.set_defaults(func=cmd_backfill)

    for name, func, hlp in (("report", cmd_report, "lag rapport"),
                            ("run", cmd_run, "oppdater + rapport + varsel (for automatisk kjøring)")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("--period", choices=["auto", "daily", "weekly", "monthly", "yearly"], default="auto")
        p.add_argument("--date", help="rapportdato (standard: i dag)")
        p.add_argument("--days", type=int, default=10)
        p.set_defaults(func=func)

    p = sub.add_parser("backtest", help="test strategien på historikken i databasen")
    p.add_argument("--from", dest="from_date")
    p.add_argument("--to", dest="to_date")
    p.set_defaults(func=cmd_backtest)

    p = sub.add_parser("universe", help="hent kurser for hele børsen (for strategitester)")
    p.add_argument("--from", dest="from_date", default="2019-06-01")
    p.set_defaults(func=cmd_universe)

    p = sub.add_parser("show", help="vis innsidehandler for ett selskap")
    p.add_argument("ticker")
    p.set_defaults(func=cmd_show)

    sub.add_parser("reparse", help="tolk lagrede meldinger på nytt").set_defaults(func=cmd_reparse)
    sub.add_parser("notify-test", help="send et testvarsel (ntfy)").set_defaults(func=cmd_notify_test)
    sub.add_parser("doctor", help="sjekk datakildene").set_defaults(func=cmd_doctor)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    store = Store(cfg["database"])
    args.func(args, cfg, store)


if __name__ == "__main__":
    main()
