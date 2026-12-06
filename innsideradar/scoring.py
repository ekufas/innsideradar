"""Scoringsmodell: fra enkelthandler til en rangering av selskaper.

Modellen følger hovedfunnene i forskningen på innsidehandel:
  * kjøp er informative, salg i liten grad (salg brukes kun som motsignal)
  * rutinehandler og programmer har ingen informasjonsverdi -> filtreres bort
  * klyngekjøp (flere innsidere) og kjøp fra toppledelsen er sterkest
  * kjøp som er store i forhold til innsiderens beholdning viser overbevisning
  * signalet er sterkest i mindre selskaper og ved kjøp etter kursfall
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from .prices import avg_daily_value, change_before, return_between, yahoo_symbol

ROLE_SCORE = {"CEO": 1.0, "CFO": 1.0, "CHAIR": 0.9, "BOARD": 0.7, "EXEC": 0.6,
              "OTHER": 0.4, "EMPLOYEE_REP": 0.15}
ROLE_NO = {"CEO": "konsernsjef/CEO", "CFO": "finansdirektør/CFO", "CHAIR": "styreleder",
           "BOARD": "styremedlem", "EXEC": "leder", "OTHER": "innsider",
           "EMPLOYEE_REP": "ansattvalgt"}
LEADERSHIP = {"CEO", "CFO", "EXEC"}
BOARD = {"CHAIR", "BOARD"}

PriceRows = list[tuple[str, float, float]]


def _interp(x: float, points: list[tuple[float, float]]) -> float:
    """Lineær interpolasjon mellom (x, y)-punkter, flat utenfor."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def _pct(x: float) -> str:
    return f"{x * 100:+.0f} %".replace("+", "+").replace("-", "−")


def _nok(x: float) -> str:
    if x >= 1e6:
        return f"{x / 1e6:.1f} MNOK".replace(".", ",")
    return f"{x / 1e3:.0f} kNOK"


@dataclass
class TradeScore:
    trade: dict
    score: float
    components: dict
    reasons: list[str]
    increase: float | None = None     # økning i beholdning (0.5 = +50 %)
    change_60d: float | None = None
    adv: float | None = None


@dataclass
class CompanySignal:
    issuer_sign: str
    issuer_name: str
    score: float
    tier: str
    buys: list[TradeScore]
    sells: list[dict]
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    buy_value: float = 0
    sell_value: float = 0
    n_insiders: int = 0
    last_price: float | None = None
    return_since_first_buy: float | None = None
    adv: float | None = None


def insider_key(t: dict) -> str:
    return (t.get("insider") or f"ukjent#{t['message_id']}").lower()


def routine_buyers(history: list[dict], years_back: int = 3) -> set[tuple[str, str, int]]:
    """(utsteder, innsider, måned) for innsidere som har kjøpt samme kalendermåned i 2+ tidligere år."""
    seen: dict[tuple[str, str, int], set[int]] = defaultdict(set)
    for t in history:
        if t["action"] != "buy" or not t.get("insider"):
            continue
        y, m = int(t["trade_date"][:4]), int(t["trade_date"][5:7])
        seen[(t["issuer_sign"], insider_key(t), m)].add(y)
    return {k for k, years in seen.items() if len(years) >= 2}


def _is_routine(t: dict, routine: set, years_back: int = 3) -> bool:
    key = (t["issuer_sign"], insider_key(t), int(t["trade_date"][5:7]))
    return key in routine


def score_trade(t: dict, rows: PriceRows, cfg: dict, routine: set | None = None) -> TradeScore:
    w = cfg["weights"]
    reasons: list[str] = []
    comp: dict[str, float] = {}

    # 1. Beløp
    lo, hi = math.log10(cfg["size_nok"]["min"]), math.log10(cfg["size_nok"]["max"])
    comp["size"] = min(max((math.log10(max(t["value"], 1)) - lo) / (hi - lo), 0), 1)

    # 2. Overbevisning: økning i egen beholdning
    increase = None
    h = t.get("holding_after")
    if h and t["action"] == "buy":
        before = h - t["shares"]
        if before <= t["shares"] * 0.001:
            comp["conviction"] = 0.7
            reasons.append("ny posisjon")
        else:
            increase = t["shares"] / before
            comp["conviction"] = _interp(increase, [(0, 0), (0.1, 0.25), (0.25, 0.5), (0.5, 0.75), (1.0, 1.0)])
            if increase >= 0.25:
                reasons.append(f"økte beholdningen med {increase * 100:.0f} %")
    else:
        comp["conviction"] = 0.3  # ukjent

    # 3. Rolle
    role = t.get("role") or "OTHER"
    comp["role"] = ROLE_SCORE.get(role, 0.4)

    # 4–6. Markedsdata
    d = t["trade_date"]
    chg = change_before(rows, d, 60) if rows else None
    adv = avg_daily_value(rows, d, 20) if rows else None
    if adv and adv > 0:
        rel = t["value"] / adv
        comp["liquidity"] = _interp(rel, [(0, 0), (0.02, 0.2), (0.1, 0.5), (0.5, 0.8), (1.0, 1.0)])
        if rel >= 0.5:
            reasons.append(f"kjøpet tilsvarer {rel * 100:.0f} % av normal dagsomsetning")
        comp["small_cap"] = _interp(math.log10(adv), [(6, 1.0), (6.7, 0.7), (7.4, 0.4), (8, 0.2), (8.5, 0.05)])
    else:
        comp["liquidity"], comp["small_cap"] = 0.3, 0.4
    if chg is not None:
        comp["contrarian"] = _interp(chg, [(-0.3, 1.0), (-0.15, 0.7), (0, 0.3), (0.2, 0.0)])
        if chg <= -0.1:
            reasons.append(f"kjøpt etter kursfall ({_pct(chg)} siste 3 mnd)")
    else:
        comp["contrarian"] = 0.3

    total_w = sum(w.values())
    raw = sum(w[k] * comp[k] for k in w) / total_w * 100

    mult = cfg["kind_multiplier"].get(t["kind"], 0) if t["action"] == "buy" else 0
    if t["value"] < cfg["size_nok"]["noise_below"]:
        mult *= 0.5
    if routine and _is_routine(t, routine):
        mult *= cfg["routine_penalty"]
        reasons.append("ser ut som rutinekjøp (samme måned tidligere år)")
    if t["kind"] == "placement":
        reasons.append("tegning i emisjon")

    return TradeScore(trade=t, score=round(raw * mult, 1), components=comp, reasons=reasons,
                      increase=increase, change_60d=chg, adv=adv)


def _best_cluster(buys: list[dict], window_days: int) -> list[dict]:
    """Kjøpene i det tidsvinduet (f.eks. 30 dager) med flest ulike innsidere."""
    best: list[dict] = []
    for t in buys:
        end = date.fromisoformat(t["trade_date"])
        group = [u for u in buys if 0 <= (end - date.fromisoformat(u["trade_date"])).days <= window_days]
        if len({insider_key(u) for u in group}) > len({insider_key(u) for u in best}):
            best = group
    return best or buys


def _sell_penalty(sells, buy_value, sell_value, rows, as_of_s, cfg, warnings) -> float:
    """Trekk for innsidesalg. Enkeltsalg er sjelden negativt; koordinert salg etter oppgang er det."""
    if not sells:
        return 0.0
    sp = cfg["sell_penalty"]
    pen = 0.0
    if sell_value > buy_value:
        pen += sp["net_seller"]
        warnings.append(f"innsidere har solgt mer enn de har kjøpt ({_nok(sell_value)})")
    n_sellers = len({insider_key(t) for t in sells})
    ceo_cfo = any(t.get("role") in ("CEO", "CFO") for t in sells)
    rally_thr = sp.get("rally_threshold")
    rally = None
    if rally_thr is not None and rows:
        first_sell = min(t["trade_date"] for t in sells)
        rally = change_before(rows, first_sell, sp.get("rally_days", 120))
    if rally_thr is None or (rally is not None and rally >= rally_thr):
        if n_sellers >= 2:
            pen += sp["multiple_sellers"]
            warnings.append("flere innsidere selger" + (f" etter oppgang ({_pct(rally)})" if rally is not None else ""))
        if ceo_cfo:
            pen += sp["ceo_cfo_sold"]
            warnings.append("CEO/CFO har solgt" + (" etter oppgang" if rally is not None else ""))
    return pen


def _tier(score: float, tiers: dict) -> str:
    if score >= tiers["sterkt"]:
        return "Sterkt"
    if score >= tiers["moderat"]:
        return "Moderat"
    if score >= tiers["svakt"]:
        return "Svakt"
    return "—"


def rank_companies(
    trades: list[dict],
    as_of: date,
    cfg: dict,
    price_rows: Callable[[str], PriceRows],
    history: list[dict] | None = None,
    score_cache: dict | None = None,
) -> list[CompanySignal]:
    """Rangér selskaper basert på innsidehandler i rangeringsvinduet før `as_of`."""
    window = cfg["ranking_window_days"]
    half_life = cfg["half_life_days"]
    as_of_s = as_of.isoformat()
    routine = routine_buyers([t for t in (history or trades) if t["trade_date"] < as_of_s])

    by_issuer: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        age = (as_of - date.fromisoformat(t["trade_date"])).days
        if 0 <= age <= window:
            by_issuer[t["issuer_sign"]].append(t)

    out: list[CompanySignal] = []
    for sign, ts in by_issuer.items():
        rows = price_rows(yahoo_symbol(sign, cfg.get("symbol_overrides")))
        buys = [t for t in ts if t["action"] == "buy" and t["kind"] in ("market", "placement")]
        sells = [t for t in ts if t["action"] == "sell" and t["kind"] == "market"]
        if not buys:
            if sells:  # tas med som varsel, men uten score
                w: list[str] = []
                sv = sum(s["value"] for s in sells)
                _sell_penalty(sells, 0, sv, rows, as_of_s, cfg, w)
                out.append(CompanySignal(sign, ts[0]["issuer_name"], 0, "—", [], sells,
                                         warnings=[x for x in w if not x.startswith("innsidere har solgt")],
                                         sell_value=sv))
            continue

        if score_cache is not None:
            scored = []
            for t in buys:
                if t["id"] not in score_cache:
                    score_cache[t["id"]] = score_trade(t, rows, cfg, routine)
                scored.append(score_cache[t["id"]])
        else:
            scored = [score_trade(t, rows, cfg, routine) for t in buys]
        decayed = sorted(
            (s.score * 0.5 ** ((as_of - date.fromisoformat(s.trade["trade_date"])).days / half_life)
             for s in scored), reverse=True)
        score = decayed[0] + (0.25 * decayed[1] if len(decayed) > 1 else 0)
        reasons: list[str] = []
        warnings: list[str] = []

        cw = cfg.get("cluster_window_days")
        cluster_buys = _best_cluster(buys, cw) if cw else buys
        n = len({insider_key(t) for t in cluster_buys})
        bonus_table = cfg["cluster_bonus"]
        cluster = max((v for k, v in bonus_table.items() if n >= k), default=0)
        if cluster:
            score += cluster
            reasons.append(f"{n} ulike innsidere har kjøpt" + (f" innen {cw} dager" if cw else ""))
        roles = {t.get("role") for t in cluster_buys}
        if roles & LEADERSHIP and roles & BOARD:
            score += cfg["mixed_roles_bonus"]
            reasons.append("både ledelse og styre kjøper")
        days_by_insider = defaultdict(set)
        for t in buys:
            days_by_insider[insider_key(t)].add(t["trade_date"])
        if any(len(v) >= 2 for v in days_by_insider.values()):
            score += cfg["repeat_buyer_bonus"]
            reasons.append("gjentatte kjøp fra samme innsider")

        buy_value = sum(t["value"] for t in buys)
        sell_value = sum(t["value"] for t in sells)
        score -= _sell_penalty(sells, buy_value, sell_value, rows, as_of_s, cfg, warnings)

        first_buy = min(t["trade_date"] for t in buys)
        ret = return_between(rows, first_buy, as_of_s) if rows else None
        ap = cfg["already_up_penalty"]
        if ret is not None and ret >= ap["threshold"]:
            score -= ap["points"]
            warnings.append(f"kursen har allerede steget {ret * 100:.0f} % siden første kjøp")

        adv = avg_daily_value(rows, as_of_s, 20) if rows else None
        adv = adv if adv and adv > 0 else None
        if adv is not None and adv < cfg["min_avg_daily_value_warning"]:
            warnings.append(f"lav likviditet (≈{_nok(adv)} omsatt per dag)")
        if not rows:
            warnings.append("mangler kursdata")

        # Fremhev de viktigste grunnene fra den beste enkelthandelen
        best = max(scored, key=lambda s: s.score)
        bt = best.trade
        who = bt.get("insider") or "innsider"
        lead = f"{who} ({ROLE_NO.get(bt.get('role') or 'OTHER')}) kjøpte for {_nok(bt['value'])}"
        reasons = [lead] + best.reasons + reasons

        score = max(0.0, min(100.0, score))
        last_price = rows[-1][1] if rows else None
        out.append(CompanySignal(
            issuer_sign=sign, issuer_name=buys[0]["issuer_name"], score=round(score, 1),
            tier=_tier(score, cfg["tiers"]), buys=sorted(scored, key=lambda s: -s.score),
            sells=sells, reasons=reasons, warnings=warnings, buy_value=buy_value,
            sell_value=sell_value, n_insiders=n, last_price=last_price,
            return_since_first_buy=ret, adv=adv,
        ))
    out.sort(key=lambda c: (-c.score, -c.buy_value))
    return out
