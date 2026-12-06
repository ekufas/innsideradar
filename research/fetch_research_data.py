"""Henter data til strategisammenligningen (kjøres i GitHub Actions).

Ut (i mappen research_out/):
  oslo_instruments.csv   ticker, navn, ISIN, markedsplass (fra Euronext) + markets fra Newsweb
  bench_prices.csv.gz    ACWI, URTH, SPY, USDNOK=X (Yahoo)
  us_universe.csv        S&P 500/400/600-medlemmer (Wikipedia, dagens sammensetning)
  us_prices.csv.gz       daglige kurser for universet
  us_insider.csv.gz      SEC Form 4 kjøp/salg (kode P/S) for universet, 2021–2026
"""
import gzip, io, json, sys, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

OUT = Path("research_out"); OUT.mkdir(exist_ok=True)
START = date(2019, 6, 1)
UA_SEC = {"User-Agent": "innsideradar research ekufas@users.noreply.github.com", "Accept-Encoding": "gzip, deflate"}
UA = {"User-Agent": "Mozilla/5.0"}
log = lambda *a: print(*a, flush=True)


def yahoo(sym):
    p1 = int(datetime(START.year, START.month, START.day, tzinfo=timezone.utc).timestamp())
    p2 = int(time.time())
    for attempt in range(3):
        try:
            r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}", headers=UA, timeout=20,
                             params={"period1": p1, "period2": p2, "interval": "1d", "events": "div,splits"})
            if r.status_code == 404:
                return sym, []
            r.raise_for_status()
            res = (r.json().get("chart", {}).get("result") or [None])[0]
            if not res or not res.get("timestamp"):
                return sym, []
            q = res["indicators"]["quote"][0]
            adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
            rows = [(datetime.fromtimestamp(t, tz=timezone.utc).date().isoformat(), c, v or 0)
                    for t, c, v in zip(res["timestamp"], adj, q["volume"]) if c]
            return sym, rows
        except Exception as e:
            time.sleep(2 * (attempt + 1))
    return sym, []


def write_prices(symbols, path):
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(yahoo, symbols))
    n = 0
    with gzip.open(path, "wt") as f:
        f.write("symbol,date,close,volume\n")
        for sym, rows in res:
            n += bool(rows)
            for d, c, v in rows:
                f.write(f"{sym},{d},{c:.6g},{v:.0f}\n")
    log(f"{path}: {n}/{len(symbols)} symboler med data")


# 1. Oslo: ISIN og markedsplass ------------------------------------------------
def oslo_instruments():
    rows = []
    try:
        r = requests.post("https://live.euronext.com/en/pd_es/data/stocks/download?mics=XOSL%2CMERK%2CXOAS",
                          headers=UA, timeout=60,
                          data={"args[initialLetter]": "", "args[fe_type]": "csv", "args[fe_decimal_separator]": ".",
                                "args[fe_date_format]": "d/m/Y"})
        log("Euronext status", r.status_code, r.headers.get("content-type"), len(r.content))
        txt = r.content.decode("utf-8-sig", errors="replace")
        (OUT / "euronext_raw.csv").write_text(txt)
        df = pd.read_csv(io.StringIO(txt), sep=";", skiprows=[1, 2, 3], dtype=str)
        log("Euronext kolonner", list(df.columns)[:12], len(df))
        df.to_csv(OUT / "oslo_instruments.csv", index=False)
    except Exception as e:
        log("Euronext feilet:", e)
    # Newsweb: markets per utsteder
    nw = {}
    s = requests.Session(); s.headers.update({"Origin": "https://newsweb.oslobors.no", "Referer": "https://newsweb.oslobors.no/", **UA})
    d = date(2021, 1, 1)
    while d <= date.today():
        e = min(d + timedelta(days=13), date.today())
        try:
            j = s.get("https://api3.oslo.oslobors.no/v1/newsreader/list", timeout=30,
                      params={"category": 1102, "fromDate": d.isoformat(), "toDate": e.isoformat()}).json()
            for m in (j.get("data") or j).get("messages", []):
                nw[m.get("issuerSign")] = {"markets": ",".join(m.get("markets") or []), "name": m.get("issuerName"),
                                           "instrId": m.get("instrId"), "instrumentName": m.get("instrumentName")}
        except Exception as ex:
            log("newsweb", d, ex)
        d = e + timedelta(days=1)
    pd.DataFrame([{"ticker": k, **v} for k, v in nw.items()]).to_csv(OUT / "newsweb_issuers.csv", index=False)
    log("Newsweb utstedere", len(nw))
    # Ett eksempel på meldingsdetalj (for å se om ISIN finnes)
    try:
        any_id = None
        j = s.get("https://api3.oslo.oslobors.no/v1/newsreader/list", timeout=30,
                  params={"category": 1102, "fromDate": (date.today() - timedelta(days=10)).isoformat(),
                          "toDate": date.today().isoformat()}).json()
        any_id = (j.get("data") or j)["messages"][0]["messageId"]
        det = s.get("https://api3.oslo.oslobors.no/v1/newsreader/message", params={"messageId": any_id}, timeout=30).json()
        msg = (det.get("data") or det).get("message", det)
        log("Meldingsfelter:", sorted(msg.keys()))
        log("Instrumenter:", json.dumps(msg.get("instruments") or msg.get("issuer") or {}, ensure_ascii=False)[:600])
    except Exception as ex:
        log("meldingsdetalj", ex)


# 2. USA-univers -----------------------------------------------------------------
def us_universe():
    frames = []
    for idx, url in (("SP500", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"),
                     ("SP400", "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"),
                     ("SP600", "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies")):
        try:
            html = requests.get(url, headers=UA, timeout=30).text
            t = pd.read_html(io.StringIO(html))[0]
            col = [c for c in t.columns if "symbol" in str(c).lower() or "ticker" in str(c).lower()][0]
            namecol = [c for c in t.columns if "security" in str(c).lower() or "company" in str(c).lower()][0]
            frames.append(pd.DataFrame({"ticker": t[col].astype(str).str.strip(), "name": t[namecol], "index": idx}))
            log(idx, len(t))
        except Exception as e:
            log(idx, "feilet", e)
    u = pd.concat(frames).drop_duplicates("ticker")
    u["yahoo"] = u["ticker"].str.replace(".", "-", regex=False)
    u.to_csv(OUT / "us_universe.csv", index=False)
    return u


# 3. SEC Form 4 ------------------------------------------------------------------
def sec_insider(tickers):
    tickers = set(tickers)
    out = []
    q = []
    y, k = 2021, 1
    while (y, k) <= (date.today().year, (date.today().month - 1) // 3 + 1):
        q.append(f"{y}q{k}")
        k += 1
        if k == 5:
            y, k = y + 1, 1
    for qq in q:
        url = f"https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/{qq}_form345.zip"
        try:
            r = requests.get(url, headers=UA_SEC, timeout=300)
            if r.status_code != 200:
                log(qq, "HTTP", r.status_code); continue
            z = zipfile.ZipFile(io.BytesIO(r.content))
            names = {n.split("/")[-1].upper(): n for n in z.namelist()}
            rd = lambda n: pd.read_csv(z.open(names[n]), sep="\t", dtype=str, low_memory=False)
            sub = rd("SUBMISSION.TSV"); own = rd("REPORTINGOWNER.TSV"); nd = rd("NONDERIV_TRANS.TSV")
            sub = sub[sub["DOCUMENT_TYPE"].isin(["4", "4/A"])]
            sub["ticker"] = sub["ISSUERTRADINGSYMBOL"].str.upper().str.strip()
            sub = sub[sub["ticker"].isin(tickers)]
            nd = nd[nd["TRANS_CODE"].isin(["P", "S"])]
            own1 = own.groupby("ACCESSION_NUMBER").agg({"RPTOWNERNAME": "first", "RPTOWNER_RELATIONSHIP": "first",
                                                        "RPTOWNER_TITLE": "first"}).reset_index()
            m = nd.merge(sub[["ACCESSION_NUMBER", "FILING_DATE", "ticker"]], on="ACCESSION_NUMBER") \
                  .merge(own1, on="ACCESSION_NUMBER", how="left")
            keep = ["ACCESSION_NUMBER", "FILING_DATE", "TRANS_DATE", "ticker", "RPTOWNERNAME", "RPTOWNER_RELATIONSHIP",
                    "RPTOWNER_TITLE", "TRANS_CODE", "TRANS_SHARES", "TRANS_PRICEPERSHARE", "SHRS_OWND_FOLWNG_TRANS",
                    "DIRECT_INDIRECT_OWNERSHIP"]
            out.append(m[[c for c in keep if c in m.columns]])
            log(qq, "rader", len(m))
        except Exception as e:
            log(qq, "feilet", repr(e))
        time.sleep(0.5)
    if out:
        df = pd.concat(out)
        df.to_csv(OUT / "us_insider.csv.gz", index=False, compression="gzip")
        log("SEC totalt", len(df))


if __name__ == "__main__":
    oslo_instruments()
    write_prices(["ACWI", "URTH", "SPY", "USDNOK=X", "VT", "OSEBX.OL"], OUT / "bench_prices.csv.gz")
    u = us_universe()
    write_prices(list(u["yahoo"]), OUT / "us_prices.csv.gz")
    sec_insider(list(u["ticker"]))
    log("Ferdig")
