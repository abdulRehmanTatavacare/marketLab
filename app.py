"""Market dashboard: Smart Money (every F&O stock and the three indices, live) on top and the
Sector Map (sectors, the stocks inside, one stock up close) below, on one page.
Run ./run.sh, then open http://localhost:8810.

Two data engines run side by side: sm/ (the Smart Money tape) and sx/ (the Sector Map)."""
from hashlib import sha256
import json
import re
import threading
import time
import sys
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

from sm import feed as F
from sx import live as L
from sx import market as M
from sx import news as N
from sx import calendar as CAL
from sx import universe as U
from lab import live as LV
from lab import chat_service as CHAT
from lab import options_chain as CHAIN
from lab import upstox_oauth as UPSTOX_OAUTH
from lab import upstox_market as UPSTOX_MARKET
from lab import intraday_pcr as INTRADAY_PCR
from lab import gap_backtest as GAP_BACKTEST
from lab import gap_tracking as GAP_TRACKING
from lab import forward_paper as FORWARD_PAPER
from lab import morning_scalper as MORNING_SCALPER
from lab import ipo_rankings as IPO_RANKINGS
from lab import personal_space as PERSONAL
from lab import live_quotes as LIVE_QUOTES
from lab import quote_open_check as QUOTE_CHECK
from lab import accounts as ACCOUNTS
from lab import hosted_state as HOSTED
from lab import hosted_bridge as BRIDGE
from lab import gap_inputs_backtest as GAP_INPUTS_BACKTEST
from lab import market_overview as OVERVIEW
from lab import intraday_setups as SETUPS
from lab import setup_replay as SETUP_BACKTEST
from lab.options_backtest import OUTPUT as OPTIONS_BACKTEST
from lab import swing_live as SW
from lab import daily_watchlist as DAILY_WATCHLIST
from lab import breadth_watch as BREADTH_WATCH
from lab import research as RS
from lab.strategies import STRATEGIES

ROOT = Path(__file__).resolve().parent
PORT = int(ACCOUNTS.setting("PORT", "80" if HOSTED.enabled() else "8810"))
BIND = ACCOUNTS.setting("MARKET_LAB_BIND", "127.0.0.1")
PUBLIC_ORIGIN = ACCOUNTS.setting("MARKET_LAB_PUBLIC_ORIGIN").rstrip("/")
if HOSTED.enabled() and not PUBLIC_ORIGIN:
    production_host = ACCOUNTS.setting("VERCEL_PROJECT_PRODUCTION_URL")
    if production_host:
        PUBLIC_ORIGIN = "https://" + production_host
_C = {}
_DISPLAY_LOG_LOCK = threading.Lock()


def cached(key, secs, fn):
    if key in _C and time.time() - _C[key][0] < secs:
        return _C[key][1]
    v = fn()
    _C[key] = (time.time(), v)
    return v


def r2(x):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), 2)


# ---------- sectors ----------

def sec_members(sec):
    return U.members(sec)


def series_for(sec):
    """3-4 months of the sector: its NSE index from Yahoo when Yahoo has it, else the median of its stocks."""
    h = U.U["hist"].get("IDX:" + sec["index"])
    if h is not None and len(h) > 70:
        return h["close"].iloc[-70:] / h["close"].iloc[-70] * 100
    return U.sector_series(sec_members(sec))


def all_series():
    return cached(("series", M.now_ist().date().isoformat(), len(U.U["hist"])), 3600,
                  lambda: {s["name"]: series_for(s) for s in U.SECTORS})


def nifty_hist():
    h = U.U["hist"].get("IDX:NIFTY 50")
    return h["close"] if h is not None else None


def ret(series, n):
    if series is None or len(series) <= n:
        return None
    return float(series.iloc[-1] / series.iloc[-1 - n] - 1) * 100


def sector_move(sec, rng):
    ix = L.index_value(sec["index"])
    if rng == "today":
        return ix.get("pct")
    if rng in ("w1", "m1") and ix.get(rng) is not None:
        return ix.get(rng)
    s = all_series().get(sec["name"])
    return ret(s, {"w1": 5, "m1": 21, "m3": 63}[rng])


def nifty_move(rng):
    ix = L.index_value("NIFTY 50")
    if rng == "today":
        return ix.get("pct")
    if rng in ("w1", "m1") and ix.get(rng) is not None:
        return ix[rng]
    return ret(nifty_hist(), {"w1": 5, "m1": 21, "m3": 63}[rng])


def ranks_now(rng):
    v = {s["name"]: sector_move(s, rng) for s in U.SECTORS}
    order = sorted([k for k in v if v[k] is not None], key=lambda k: -v[k])
    return {k: i + 1 for i, k in enumerate(order)}, v


def rank_history(name, weeks=10):
    """Where the sector ranked among the 20 by its trailing month, at the end of each of the last weeks."""
    ser = all_series()
    out = []
    for w in range(weeks, -1, -1):
        end = -1 - w * 5
        vals = {}
        for k, s in ser.items():
            if s is not None and len(s) > 22 - end:
                vals[k] = float(s.iloc[end] / s.iloc[end - 21] - 1)
        order = sorted(vals, key=lambda k: -vals[k])
        if name in order:
            out.append({"date": str(ser[name].index[end].date()), "rank": order.index(name) + 1})
    return out


def themes():
    """Basic industries across the Nifty 500 with at least 5 stocks: their middle stock today and how many beat Nifty."""
    nifty = (L.index_value("NIFTY 50") or {}).get("pct") or 0
    by = {}
    for s, c in U.U["cls"].items():
        p = L.price(s)
        if c.get("basic") and p.get("pct") is not None:
            by.setdefault(c["basic"], []).append((s, p["pct"], c.get("sector")))
    out = []
    for b, rows in by.items():
        if len(rows) < 5:
            continue
        mid = float(np.median([r[1] for r in rows]))
        out.append({"name": b, "parent": rows[0][2], "n": len(rows), "beat": sum(r[1] > nifty for r in rows), "pct": round(mid, 2)})
    return sorted([t for t in out if t["pct"] > nifty], key=lambda t: -t["pct"])[:8]


def since(sec_name, iso):
    """How far the sector moved from the day of a headline to now."""
    s = all_series().get(sec_name)
    if s is None:
        return None
    d = pd.Timestamp(iso).tz_convert(M.IST).tz_localize(None).normalize()
    before = s[s.index < d]
    if not len(before):
        return None
    today = L.index_value(next(x["index"] for x in U.SECTORS if x["name"] == sec_name)).get("pct") or 0
    return round((float(s.iloc[-1] / before.iloc[-1]) * (1 + today / 100) - 1) * 100, 2)


def pins(items, dates):
    """Headlines bucketed onto the chart's days: per day a stack of N / R / P."""
    out = {}
    ds = [pd.Timestamp(d) for d in dates]
    for h in items:
        t = pd.Timestamp(h["time"]).tz_convert(M.IST).tz_localize(None).normalize()
        cand = [d for d in ds if d <= t]
        if not cand:
            continue
        k = str(cand[-1].date())
        out.setdefault(k, []).append({"tag": h["tag"][0], "title": h["title"], "source": h["source"], "link": h["link"]})
    return out


def rel_chart(a, b, items):
    """Two series rebased to 100 over the same days, with headline pins."""
    if a is None or b is None:
        return None
    df = pd.concat([a, b], axis=1).ffill().dropna().iloc[-55:]
    if len(df) < 5:
        return None
    df = df / df.iloc[0] * 100
    dates = [str(d.date()) for d in df.index]
    return {"dates": dates, "a": [r2(x) for x in df.iloc[:, 0]], "b": [r2(x) for x in df.iloc[:, 1]], "pins": pins(items, dates)}


def sector_headlines():
    news = []
    for sec in U.SECTORS:
        for h in N.sector(sec["name"], wait=False)[:4]:
            news.append({**h, "sector": sec["name"]})
    news.sort(key=lambda h: h["time"], reverse=True)
    for h in news[:14]:
        h["since"] = since(h["sector"], h["time"])
    return news[:14]


def sector_session():
    now = M.now_ist()
    phase = M.market_status(now)
    day = L.session_day(now, phase)
    snaps = L.session_frames(day)
    return day, phase, snaps


def session_index(name, day, phase, snaps, sector=None):
    history = U.U["hist"].get("IDX:" + name)
    quote = L.session_quote(L.index_value(name), history["close"] if history is not None else None,
                            day, allow_daily=phase != "open")
    if quote.get("pct") is not None:
        return quote
    for frame in reversed(snaps):
        value = frame["sec"].get(sector) if sector else frame["nifty"]
        if value is not None:
            return {"pct": value}
    return quote


def horizon(rng):
    day, phase, snaps = sector_session()
    if rng == "today":
        vals = {sec["name"]: session_index(sec["index"], day, phase, snaps, sec["name"]).get("pct")
                for sec in U.SECTORS}
        rk = {name: i for i, name in enumerate(sorted((name for name in vals if vals[name] is not None),
                                                    key=lambda name: -vals[name]), 1)}
        nifty = session_index("NIFTY 50", day, phase, snaps)
    else:
        rk, vals = ranks_now(rng)
        nifty = {"pct": nifty_move(rng), "last": L.index_value("NIFTY 50").get("last")}
    first = snaps[0]["sec"] if snaps else {}
    rk_open = {k: i + 1 for i, k in enumerate(sorted(first, key=lambda k: -first[k]))} if first else {}
    secs = []
    for sec in U.SECTORS:
        mem = sec_members(sec)
        size = sum((U.U["cls"].get(s) or {}).get("ffmc") or 0 for s in mem)
        ix = L.index_value(sec["index"])
        v = vals.get(sec["name"])
        trail = None
        if rng == "today" and len(snaps) > 6:
            trail = snaps[-7]["sec"].get(sec["name"])
        secs.append({"name": sec["name"], "index": sec["index"], "group": sec["group"], "v": r2(v), "size": size, "n": len(mem),
                     "rank": rk.get(sec["name"]), "rank_open": rk_open.get(sec["name"]), "trail": r2(trail), "live": bool(ix.get("live")),
                     "path": [[s["m"], s["sec"].get(sec["name"])] for s in snaps] if rng == "today" else []})
    climb = [{"name": s["name"], "from": s["rank_open"], "to": s["rank"]} for s in secs if s["rank_open"] and s["rank"]]
    if rng != "today":
        prev = {}
        for sec in U.SECTORS:
            sr = all_series().get(sec["name"])
            n = {"w1": 5, "m1": 21, "m3": 63}[rng]
            if sr is not None and len(sr) > n + 6:
                prev[sec["name"]] = float(sr.iloc[-6] / sr.iloc[-6 - n] - 1)
        order = sorted(prev, key=lambda k: -prev[k])
        climb = [{"name": k, "from": order.index(k) + 1, "to": rk[k]} for k in order if k in rk]
    news = sector_headlines()
    mk = _C.get("mk", (0, []))[1]
    n = nifty_hist()
    chart = None
    if n is not None:
        c = n.iloc[-60:]
        dates = [str(d.date()) for d in c.index]
        chart = {"dates": dates, "a": [r2(x) for x in c], "pins": pins(mk + news, dates)}
    return {"range": rng, "session_date": day.isoformat(), "session_live": phase == "open",
            "nifty": {"v": r2(nifty.get("pct")), "last": nifty.get("last")}, "sectors": secs, "groups": U.GROUPS,
            "climb": climb, "themes": themes() if rng == "today" else [], "news": news[:14], "chart": chart,
            "snaps": [{"m": s["m"], "nifty": s["nifty"]} for s in snaps]}


def stock_row(s, c=None):
    c = c or U.U["cls"].get(s, {})
    p = L.price(s)
    st = U.stats(s)
    ltp = p.get("ltp")
    vr = (p.get("volume") or 0) / st["vol60"] if st.get("vol60") else None
    return {"sym": s, "name": (c.get("name") or p.get("name") or s), "group": c.get("industry") or "Other", "basic": c.get("basic"),
            "ltp": r2(ltp), "pct": r2(p.get("pct")), "mcap": c.get("mcap") or p.get("ffmc") or 0, "live": bool(p.get("live")),
            "w1": r2(st.get("w1")), "m1": r2(st.get("m1")), "m3": r2(st.get("m3")),
            "above50": (ltp > st["dma50"]) if ltp and st.get("dma50") else None, "near_high": bool(ltp and st.get("high52") and ltp >= st["high52"] * .95),
            "vol_ratio": r2(vr), "high52": r2(c.get("high52") or st.get("high52")), "dma50": r2(st.get("dma50"))}


def sector_view(name, rng):
    sec = next((x for x in U.SECTORS if x["name"].lower() == name.lower()), None)
    if not sec:
        return {"error": "unknown sector"}
    mem = sec_members(sec)
    day, phase, snaps = sector_session()
    rows = []
    for symbol in mem:
        history = U.U["hist"].get(symbol)
        price = L.session_quote(L.price(symbol), history["close"] if history is not None else None,
                                day, allow_daily=phase != "open")
        if price.get("ltp"):
            rows.append({**stock_row(symbol), "ltp": r2(price["ltp"]), "pct": r2(price.get("pct")),
                         "live": phase == "open" and bool(price.get("live"))})
    groups = {}
    for r in rows:
        groups.setdefault(r["group"], []).append(r)
    glist = [{"name": g, "n": len(v), "mid": r2(np.median([r["pct"] for r in v if r["pct"] is not None])), "above50": sum(r["above50"] for r in v),
              "stocks": sorted(v, key=lambda r: -(r["mcap"] or 0))} for g, v in groups.items()]
    glist.sort(key=lambda g: -sum(r["mcap"] or 0 for r in g["stocks"]))
    if len(glist) > 6:     # small groups fold into one
        rest = [r for g in glist[5:] for r in g["stocks"]]
        glist = glist[:5] + [{"name": "Other index members", "n": len(rest), "mid": r2(np.median([r["pct"] for r in rest])),
                              "above50": sum(r["above50"] for r in rest), "stocks": rest}]
    ix = session_index(sec["index"], day, phase, snaps, sec["name"])
    nifty = session_index("NIFTY 50", day, phase, snaps)
    sector_moves = {item["name"]: session_index(item["index"], day, phase, snaps, item["name"]).get("pct")
                    for item in U.SECTORS}
    rk = {name: i for i, name in enumerate(sorted((name for name in sector_moves if sector_moves[name] is not None),
                                                key=lambda name: -sector_moves[name]), 1)}
    first = snaps[0]["sec"] if snaps else {}
    rk_open = sorted(first, key=lambda k: -first[k]).index(sec["name"]) + 1 if sec["name"] in first else None
    others = []
    ser = all_series().get(sec["name"])
    wk_above = 0
    for r in rows:
        h = U.U["hist"].get(r["sym"])
        if h is not None and len(h) > 56:
            wk_above += int(h["close"].iloc[-6] > h["close"].iloc[-56:-6].mean())
    news = N.sector(sec["name"])
    for h in news:
        h["since"] = since(sec["name"], h["time"])
    mid = r2(np.median([r["pct"] for r in rows if r["pct"] is not None])) if rows else None
    nifty_pe = (L.S["indices"].get("NIFTY 50") or {}).get("pe")
    return {"name": sec["name"], "index": sec["index"], "group": sec["group"],
            "session_date": day.isoformat(), "session_live": phase == "open",
            "ix": {"last": ix.get("last"), "pct": ix.get("pct"), "w1": r2(sector_move(sec, "w1")), "m1": r2(sector_move(sec, "m1")),
                   "m3": r2(sector_move(sec, "m3")), "pe": ix.get("pe"), "live": bool(ix.get("live"))},
            "nifty": {"pct": r2(nifty.get("pct")), "w1": r2(nifty_move("w1")), "m1": r2(nifty_move("m1")), "m3": r2(nifty_move("m3")), "pe": nifty_pe},
            "rank": rk.get(sec["name"]), "rank_open": rk_open, "n": len(rows), "middle": mid, "groups": glist, "others": others[:14],
            "rank_hist": rank_history(sec["name"]),
            "inside": {"above50": sum(r["above50"] for r in rows), "above50_wk": wk_above, "rose_week": sum((r["w1"] or 0) > 0 for r in rows),
                       "near_high": sum(r["near_high"] for r in rows), "busy": sum((r["vol_ratio"] or 0) > 1.5 for r in rows), "n": len(rows)},
            "movers": sorted([r for r in rows if r["w1"] is not None], key=lambda r: -r["w1"])[:6],
            "laggards": sorted([r for r in rows if r["w1"] is not None], key=lambda r: r["w1"])[:4],
            "news": news[:10], "chart": rel_chart(ser, nifty_hist(), news)}


def stock_view(sym):
    sym = sym.upper()
    c = U.U["cls"].get(sym) or {}
    row = stock_row(sym, c)
    quote = L.price(sym)
    if row["ltp"] is None:
        try:
            quote = UPSTOX_MARKET.quotes([sym]).get(sym, {})
        except (OSError, OVERVIEW.ConnectionError, ValueError, KeyError):
            quote = {}
        if quote:
            row.update(ltp=r2(quote.get("ltp")), pct=r2(quote.get("pct")))
    sec = next((x for x in U.SECTORS if sym in sec_members(x)), None)
    peers = []
    if sec:
        peers = [stock_row(s) for s in sec_members(sec)]
        peers = [p for p in peers if p["group"] == row["group"] and p["ltp"]]
    st = U.stats(sym)
    h = U.U["hist"].get(sym)
    sser = all_series().get(sec["name"]) if sec else None
    against = []
    if sec:
        sx = L.index_value(sec["index"])
        for k, lab in (("today", "Today"), ("w1", "Week"), ("m1", "1 month"), ("m3", "3 months")):
            a = row["pct"] if k == "today" else row[k]
            b = sx.get("pct") if k == "today" else sector_move(sec, k)
            against.append({"label": lab, "stock": r2(a), "sector": r2(b), "gap": r2(a - b) if a is not None and b is not None else None})
    rank = None
    if sec and row["w1"] is not None:
        ws = sorted([p for p in (stock_row(s) for s in sec_members(sec)) if p["w1"] is not None], key=lambda p: -p["w1"])
        rank = {"pos": next((i + 1 for i, p in enumerate(ws) if p["sym"] == sym), None), "of": len(ws)}
    lines = None
    if h is not None and len(h) > 63:
        a = h["close"].iloc[-63:]
        lines = {"stock": [r2(x / a.iloc[0] * 100) for x in a]}
        n = nifty_hist()
        if n is not None:
            nn = n.reindex(a.index).ffill()
            lines["nifty"] = [r2(x / nn.iloc[0] * 100) for x in nn]
        if sser is not None:
            ss = sser.reindex(a.index).ffill().bfill()
            lines["sector"] = [r2(x / ss.iloc[0] * 100) for x in ss]
        lines["m3"] = {"stock": r2(ret(h["close"], 63)), "sector": r2(sector_move(sec, "m3")) if sec else None, "nifty": r2(nifty_move("m3"))}
    news = N.stock(sym, c.get("name"))
    vol60 = st.get("vol60")
    volume = quote.get("volume")
    return {"sym": sym, "row": row, "cls": {k: c.get(k) for k in ("sector", "industry", "basic", "pe", "mcap", "delivery", "high52", "low52", "name")},
            "sector": sec and {"name": sec["name"], "index": sec["index"]}, "peers": sorted(peers, key=lambda p: -(p["pct"] or -99)),
            "against": against, "rank": rank, "lines": lines, "news": news,
            "volume": {"today": volume, "normal": r2(vol60), "ratio": r2(volume / vol60) if volume is not None and vol60 else None},
            "delivery": c.get("delivery"), "dma50": r2(st.get("dma50")),
            "chart": rel_chart(h["close"] if h is not None else None, nifty_hist(), news)}


def search(q):
    q = q.strip().upper()
    if not q:
        return []
    matches = []
    for sector in U.SECTORS:
        name = sector["name"]
        if q in name.upper():
            matches.append((1 if name.upper() == q else 3, name, {"type": "sector", "name": name}))
    names = {}
    try:
        names.update(UPSTOX_MARKET.instruments()[2])
    except (OSError, OVERVIEW.ConnectionError, ValueError, KeyError):
        pass
    names.update({symbol: row["name"] for symbol, row in U.U["cls"].items() if row.get("name")})
    for symbol, name in names.items():
        if q in symbol or q in name.upper():
            rank = 0 if q == symbol else 2 if symbol.startswith(q) else 3
            matches.append((rank, symbol, {"type": "stock", "sym": symbol, "name": name,
                                            "pct": L.price(symbol).get("pct")}))
    return [row for _, _, row in sorted(matches, key=lambda match: match[:2])[:15]]


def chart(sym, tf):
    return F.chart(sym, tf)


def tick(syms, live=None):
    market_state = M.market_status()
    feed_state, rows = live or ("snapshot", {})

    def quote(base, symbol):
        return LIVE_QUOTES.overlay(base, rows.get(symbol), market_state == "open")

    stocks = {s: quote(L.price(s), s) for s in syms}
    indices = {s["name"]: quote(L.index_value(s["index"]), s["index"]) for s in U.SECTORS}
    n = quote(L.index_value("NIFTY 50"), "NIFTY 50")
    return {"source": "Upstox market quotes",
            "stocks": {s: {"ltp": r2(q.get("ltp")), "pct": r2(q.get("pct"))} for s, q in stocks.items()},
            "sectors": {s: {"v": r2(q.get("pct")), "last": q.get("ltp") or q.get("last")} for s, q in indices.items()},
            "nifty": {"v": r2(n.get("pct")), "last": n.get("ltp") or n.get("last")},
            "time": L.S["time"], "market": market_state, "feed_errors": L.S["errors"],
            "freshness": LIVE_QUOTES.freshness(feed_state, [*stocks.values(), *indices.values(), n], market_state)}


def quote_universe():
    watched = BRIDGE.watched_symbols() if HOSTED.enabled() else []
    return [*F.STATE["meta"], *F.INDICES, *U.U["list"], "NIFTY 50",
            *(sector["index"] for sector in U.SECTORS), *watched]


def refresh_hosted():
    if HOSTED.enabled():
        BRIDGE.load_updates(sys.modules[__name__])


CHAT_JOBS = CHAT.Jobs()


def platform_status():
    return {"ready": bool(L.S["indices"]) and bool(U.U["cls"]), "progress": U.U["progress"],
            "time": L.S["time"], "classified": len(U.U["cls"]), "history": len(U.U["hist"])}


def long_term_quote_picks():
    picks = PERSONAL.long_term_picks()
    try:
        quotes = PERSONAL.portfolio_quotes(",".join(row["symbol"] for row in picks)) if picks else {}
    except (OSError, OVERVIEW.ConnectionError):
        quotes = {}
    for row in picks:
        quote = quotes.get(row["symbol"], {})
        row["quote"] = quote.get("ltp")
        row["quote_time"] = quote.get("time")
    return {"picks": picks}


def chat_dividends(query=None, queries=None):
    if queries is not None and (not isinstance(queries, list) or len(queries) > 10):
        raise ValueError("Enter up to 10 NSE symbols or company names.")
    requested = [*([query] if query is not None else []), *(queries or [])]
    if any(not isinstance(item, str) or len(item) > 80 for item in requested):
        raise ValueError("Enter an NSE symbol or company name.")
    terms = list(dict.fromkeys(item.strip().casefold() for item in requested if item.strip()))
    watch = PERSONAL.scored_dividends()
    rows = watch["dividends"]
    unmatched = []
    if terms:
        selected = {}
        for term in terms:
            matches = [row for row in rows if term == row["symbol"].casefold()]
            if not matches:
                matches = [row for row in rows if term in (row["name"] or "").casefold()]
            if not matches:
                unmatched.append(term)
            for row in matches:
                selected[(row["symbol"], row["ex_date"])] = row
        rows = list(selected.values())

    rows_to_show = rows[:30]
    try:
        quotes = UPSTOX_MARKET.quotes(list(dict.fromkeys(row["symbol"] for row in rows_to_show))) if rows_to_show else {}
    except (OSError, OVERVIEW.ConnectionError):
        quotes = {}

    dividends = []
    for row in rows_to_show:
        quote = quotes.get(row["symbol"], {})
        price, stamp = quote.get("ltp"), quote.get("time")
        dividends.append({
            **row,
            "upstox_price": price,
            "upstox_quote_at": datetime.fromtimestamp(stamp, M.IST).isoformat() if stamp else None,
            "upstox_event_yield_pct": round(100 * row["amount"] / price, 3)
            if price and price > 0 and row["amount"] is not None else None,
        })
    return {**watch, "dividends": dividends, "matches": len(rows), "unmatched_queries": unmatched,
            "coverage": "Dividend Watch uses upcoming NSE corporate actions, up to 90 days.",
            "eligibility": "last_buy is the last eligible buy session. sell_from is the earliest eligible sale date.",
            "payment_date": "pay_by is an announced payment deadline, unless the filing explicitly gives an exact date.",
            "scenario": "Dividend Watch entry cap and exit reference use a full dividend ex-date price drop, "
                        "0.30% round-trip costs, 30% dividend tax and 0.50% minimum net upside. "
                        "event_yield uses the Watch reference price. upstox_event_yield_pct uses the latest Upstox trade."}


def chat_tool(name, args):
    view = args.get("view")
    if name == "dividends":
        return chat_dividends(args.get("query"), args.get("queries"))
    if name == "platform_data":
        if view == "overview":
            return {"source": "/api/market/overview", **OVERVIEW.snapshot()}
        if view == "events":
            calendar = CAL.upcoming(M.now_ist())
            return {"source": "/api/market/events", **calendar,
                    "headlines": (sector_headlines() or N.market())[:12]}
        if view == "ipos":
            return {"source": "NSE current issues", **PERSONAL.current_ipos()}
        if view == "long_term":
            return {"source": "/api/research/long-term-picks", **long_term_quote_picks()}
        if view == "gap_tracking":
            return {"source": "/api/market/gap-tracking", "data": GAP_TRACKING.status()}
        if view == "forward_paper":
            if HOSTED.enabled():
                BRIDGE.sync_reports(live_only=True)
            return {"source": "/api/options/setups/forward-paper", "data": FORWARD_PAPER.stats()}
        reports = {
            "sector_vcp": ROOT / "web" / "sector-swing-backtest.json",
            "sector_momentum": ROOT / "web" / "sector-momentum-backtest.json",
            "gap_backtest": GAP_BACKTEST.OUTPUT,
        }
        path = reports.get(view)
        if path is None:
            raise ValueError("Choose a supported platform data source.")
        if not path.exists():
            return {"error": "No saved report is available yet."}
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            # Keep report summaries and the latest rows of large daily series.
            data = {key: value[-20:] if isinstance(value, list) else value for key, value in data.items()}
        return {"source": path.name, "data": data}
    if name == "jobs":
        return {"jobs": CHAT_JOBS.list()}
    if name in ("options", "compare_options"):
        if not OPTIONS_BACKTEST.is_file():
            return {"error": "No saved NIFTY options report yet."}
        report = json.loads(OPTIONS_BACKTEST.read_text())
        if name == "compare_options":
            return CHAT.compare_options(report, args)
        return CHAT.summarize_options(report, args)
    if name == "intraday_setups":
        return {symbol: SETUPS.snapshot(symbol) for symbol in ([args["symbol"]] if args.get("symbol") else SETUPS.SYMBOLS)}
    if name == "intraday_pcr":
        return INTRADAY_PCR.status()
    if name == "options_chain":
        if args.get("side"):
            chart = CHAIN.strike_chart(args.get("symbol", "NIFTY"), args.get("expiry"), args.get("strike"),
                                       args["side"], args.get("interval", "5m"))
            return {**chart, "candles": chart["candles"][-60:]}
        return CHAIN.for_chat(args.get("expiry"), args.get("strike"), args.get("include_history") is True,
                              symbol=args.get("symbol", "NIFTY"))
    if name == "market":
        if view in (None, "status"):
            snapshot = F.snapshot(paths=False)
            return {"sources": ["/api/status", "/api/sm/live"], **platform_status(),
                    "smart_money_time": snapshot["time"], "market": snapshot["market"],
                    "indices": snapshot["indices"], "bull": snapshot["bull"][:10], "bear": snapshot["bear"][:10],
                    "feed_errors": snapshot["errors"]}
        if view == "quote":
            sym = CHAT.symbol(args.get("symbol"))
            return {"source": "Upstox equity/index quote", "symbol": sym,
                    "market_status": M.market_status(), "timestamp_unit": "Unix seconds", **F.quote(sym)}
        if view == "chart":
            sym, interval = CHAT.symbol(args.get("symbol")), args.get("interval", "1d")
            if interval not in ("1m", "5m", "15m", "60m", "1d"):
                raise ValueError("Unknown chart interval.")
            data = F.chart(sym, interval)
            return {"source": "/api/sm/chart", "symbol": sym, "interval": interval,
                    **{key: value[-45:] if isinstance(value, list) else value for key, value in data.items()}}
        if view == "sectors":
            period = {"today":"today", "1w":"w1", "1m":"m1", "3m":"m3"}.get(args.get("range", "today"))
            if period is None:
                raise ValueError("Unknown sector period.")
            data = horizon(period)
            sectors = [{key: value for key, value in row.items() if key != "path"} for row in data["sectors"]]
            return {"source": "/api/horizon", "range": period, "feed_time": L.S["time"],
                    "sectors": sectors, "nifty": data["nifty"], "news": data["news"][:8]}
    if name == "research":
        query = args.get("query")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 80:
            raise ValueError("Enter a ticker, sector or search query.")
        if view == "company":
            sym = CHAT.symbol(query)
            if sym in LV.B.INDICES:
                raise ValueError("Company reports are for NSE stocks.")
            return {"source": "/api/research", "data": RS.report(sym)}
        if view == "stock":
            return {"source": "/api/stock", "data": stock_view(CHAT.symbol(query))}
        if view == "sector":
            sector = next((item["name"] for item in U.SECTORS if item["name"].casefold() == query.strip().casefold()), None)
            if sector is None:
                raise ValueError("Use an exact sector name from the sectors tool.")
            data = sector_view(sector, "today")
            return {"source": "/api/sector", "data": {k: v[:20] if isinstance(v, list) else v for k, v in data.items()}}
        if view == "search":
            return {"source": "/api/search", "data": search(query)}
    if name == "signals":
        strategy = args.get("strategy")
        if strategy not in ("vix", "turtle", "trin", "pcr"):
            raise ValueError("Choose vix, turtle, trin, or pcr.")
        path = M.DATA / f"nifty_{strategy}.csv"
        if not path.is_file():
            return {"error": "This daily signal series has not been exported."}
        frame = pd.read_csv(path).tail(20)
        return {"source": f"data/{path.name}", "data": json.loads(frame.to_json(orient="records")),
                "note": "Saved end-of-day signal export. Use its final session to assess freshness."}
    if name == "strategy_lab":
        if view in (None, "swing"):
            data = SW.summary()
            fields = ("built", "cost_pct", "stocks", "trades", "candidate", "strategies", "list", "exits", "error")
            return {"source": "/api/lab/swing", "data": {key: data[key] for key in fields if key in data}}
        if view == "intraday":
            path = M.DATA / "lab_summary.json"
            if not path.is_file():
                return {"source": "/api/lab/summary", "error": "No intraday research summary has been built."}
            data = json.loads(path.read_text())
            return {"source": "/api/lab/summary", "data": {k: v[:12] if isinstance(v, list) else v for k, v in data.items()}}
        if view == "journal":
            return {"source": "/api/lab/journal", "data": LV.journal()}
        if view == "trades":
            sym, interval = CHAT.symbol(args.get("symbol")), args.get("interval", "1d")
            if interval not in ("1d", "5m", "60m"):
                raise ValueError("Unknown strategy interval.")
            if sym in LV.B.INDICES and interval == "1d":
                return {"source": "/api/lab/trades", "note": "Index intraday strategy trades are on the 5m or 60m chart."}
            data = SW.trades_for(sym) if sym not in LV.B.INDICES else LV.chart_trades(sym, interval)
            return {"source": "/api/lab/trades", "symbol": sym, "interval": interval,
                    **{k: v[-20:] if isinstance(v, list) else v for k, v in data.items()}}
    raise ValueError("Unknown platform view.")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT / "web"), **k)

    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200, cookie=None):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed_origin(self):
        host = self.headers.get("Host", "")
        if host in (f"localhost:{PORT}", f"127.0.0.1:{PORT}"):
            return f"http://{host}"
        if PUBLIC_ORIGIN and host == urlparse(PUBLIC_ORIGIN).netloc:
            return PUBLIC_ORIGIN
        return None

    def session_token(self):
        # Other apps on localhost can set cookies containing characters that
        # SimpleCookie rejects. Validate only our URL-safe token.
        for header in self.headers.get_all("Cookie", ()):
            for item in header.split(";"):
                name, separator, token = item.strip().partition("=")
                if separator and name == ACCOUNTS.COOKIE and re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                    if ACCOUNTS.user(token):
                        return token
        return ""

    def session_cookie(self, token, max_age):
        secure = "; Secure" if self.allowed_origin() == PUBLIC_ORIGIN else ""
        return f"{ACCOUNTS.COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    def end_headers(self):
        if urlparse(self.path).path in ("/", "/index.html", "/login.html") and self.command in ("GET", "HEAD"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def finish_form_login(self, token, target):
        fragment = target if re.fullmatch(r"#[A-Za-z0-9_-]{1,80}", target) else ""
        self.send_response(303)
        destination = "/" if token else "/?login=invalid"
        self.send_header("Location", destination + fragment)
        if token:
            self.send_header("Set-Cookie", self.session_cookie(token, ACCOUNTS.SESSION_SECONDS))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def login_page(self, path):
        if path in ("/", "/index.html", "/login.html"):
            self.path = "/login.html"
            return True
        return False

    def do_HEAD(self):
        if not self.allowed_origin():
            return self.send_error(404)
        if not ACCOUNTS.user(self.session_token()) and not self.login_page(urlparse(self.path).path):
            return self.send_error(401)
        return super().do_HEAD()

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/chat", "/api/chat/jobs", "/api/options/upstox/connect", "/api/options/chain/display-lag",
                        "/api/auth/login", "/api/auth/logout", "/api/personal/portfolio",
                        "/api/personal/options-display-check", "/api/quotes/display-check"):
            return self.send_json({"error": "Unknown endpoint."}, 404)
        origin = self.allowed_origin()
        if not origin or self.headers.get("Origin") != origin:
            return self.send_json({"error": "This request must come from the dashboard origin."}, 403)
        username = ACCOUNTS.user(self.session_token())
        if path != "/api/auth/login" and not username:
            return self.send_json({"error": "Sign in to Market Lab."}, 401)
        if path.startswith("/api/personal/") and not ACCOUNTS.has_personal_space(username):
            return self.send_json({"error": "Personal Space is private."}, 403)
        if path == "/api/auth/logout":
            ACCOUNTS.logout(self.session_token())
            return self.send_json({"ok": True}, cookie=self.session_cookie("", 0))
        if path == "/api/options/upstox/connect":
            try:
                return self.send_json({"authorization_url": UPSTOX_OAUTH.start()})
            except ValueError as error:
                return self.send_json({"error": str(error)}, 503)
        content_type = self.headers.get_content_type()
        form_login = path == "/api/auth/login" and content_type == "application/x-www-form-urlencoded"
        if not form_login and content_type != "application/json":
            return self.send_json({"error": "Expected JSON."}, 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 120_000:
                raise CHAT.ChatError("Invalid request size.", 413)
            body = self.rfile.read(length)
            if form_login:
                fields = parse_qs(body.decode("utf-8"), max_num_fields=3)
                payload = {key: values[0] for key, values in fields.items()}
            else:
                payload = json.loads(body)
            if not isinstance(payload, dict):
                raise CHAT.ChatError("Expected a JSON object.")
            if path == "/api/auth/login":
                token = ACCOUNTS.login(payload.get("username"), payload.get("password"))
                if token:
                    ACCOUNTS.logout(self.session_token())
                if form_login:
                    return self.finish_form_login(token, payload.get("return_to", ""))
                if not token:
                    return self.send_json({"error": "Invalid username or password."}, 401)
                return self.send_json({"ok": True}, cookie=self.session_cookie(token, ACCOUNTS.SESSION_SECONDS))
            if path == "/api/personal/portfolio":
                try:
                    return self.send_json({"portfolio": ACCOUNTS.save(username, payload)})
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
            if path == "/api/quotes/display-check":
                day = ACCOUNTS.setting("MARKET_LAB_OPTION_CHECK_DATE")
                if payload.get("date") != day or M.now_ist().date().isoformat() != day:
                    return self.send_json({"recorded": False})
                panel = payload["panel"]
                if panel not in QUOTE_CHECK.PANELS:
                    raise ValueError("Unknown quote panel")
                return self.send_json({"recorded": QUOTE_CHECK.capture(
                    panel, "rendered", payload["feed_at"], shown_at=payload["shown_at"],
                    visible=payload.get("visible") is True)})
            if path == "/api/personal/options-display-check":
                day = ACCOUNTS.setting("MARKET_LAB_OPTION_CHECK_DATE")
                now = M.now_ist()
                if not day or payload.get("date") != day or now.date().isoformat() > day:
                    return self.send_json({"error": "The options display check is inactive."}, 409)
                if payload.get("kind") == "heartbeat":
                    token = self.session_token()
                    if not ACCOUNTS.renew(token):
                        return self.send_json({"error": "Sign in to Market Lab."}, 401)
                    return self.send_json({"ok": True}, cookie=self.session_cookie(token, ACCOUNTS.SESSION_SECONDS))
                if now.date().isoformat() != day:
                    return self.send_json({"error": "Waiting for the display check session."}, 409)
                symbol = payload["symbol"]
                strategy = payload["strategy"]
                result = SETUPS.snapshot(symbol, strategy)
                plan = result.get("setup")
                if not plan or result.get("as_of") != payload.get("as_of"):
                    return self.send_json({"error": "The scanner has moved to a newer result."}, 409)
                displayed = payload["displayed"]
                labels = {"Entry limit", "Stop-loss", "Target 1", "Target 2", "Target 3"}
                if (not isinstance(displayed, dict) or set(displayed) != labels
                        or any(not isinstance(value, str) or len(value) > 80 for value in displayed.values())
                        or not isinstance(payload["title"], str) or len(payload["title"]) > 100):
                    raise ValueError("Incomplete display")
                money = lambda value: float(value.split(" · ", 1)[0].replace("₹", "").replace(",", "").strip())
                title = payload["title"]
                side = "call" if plan["type"] == "CE" else "put"
                strike = title.removeprefix(f"Buy {symbol} ").removesuffix(f" {side}").replace(",", "")
                matched = (float(strike) == plan["strike"] and money(displayed["Entry limit"]) == plan["entry"]
                           and money(displayed["Stop-loss"]) == plan["stop"]
                           and all(money(displayed[f"Target {i}"]) == target["premium"]
                                   for i, target in enumerate(plan["targets"], 1)))
                entry = {"recorded_at": now.isoformat(), "visible": payload.get("visible") is True,
                         "matched": matched, "title": title, "displayed": displayed, "scanner": result}
                with _DISPLAY_LOG_LOCK, (M.DATA / f"personal-options-display-{day}.jsonl").open("a") as log:
                    log.write(json.dumps(entry) + "\n")
                return self.send_json({"recorded": True, "matched": matched})
            if path == "/api/options/chain/display-lag":
                timestamps = [payload[key] for key in ("as_of", "received_at", "displayed_at")]
                times = [datetime.fromisoformat(value) for value in timestamps]
                if any(value.tzinfo is None for value in times):
                    raise ValueError("Missing timezone")
                now = M.now_ist()
                if any(abs((now - value).total_seconds()) > 30 for value in times):
                    raise ValueError("Display sample is outside the allowed time range")
                expiry = payload["expiry"]
                if datetime.fromisoformat(expiry).date().isoformat() != expiry:
                    raise ValueError("Invalid expiry")
                entry = dict(zip(("as_of", "received_at", "displayed_at"), timestamps))
                entry["expiry"] = expiry
                with _DISPLAY_LOG_LOCK, (M.DATA / f"upstox-display-lag-{now.date()}.jsonl").open("a") as log:
                    log.write(json.dumps(entry) + "\n")
                return self.send_json({"recorded": True})
            if path == "/api/chat/jobs":
                return self.send_json({"job": CHAT_JOBS.start(payload.get("action"))}, 202)
            try:
                reply = CHAT.respond(payload, chat_tool)
            except (ValueError, TypeError, KeyError, UnicodeError) as error:
                CHAT.LOG.error("Chat response could not be processed (%s)", type(error).__name__)
                return self.send_json({"error": "Market Lab could not process the chat response. Try again."}, 502)
            return self.send_json(reply)
        except ACCOUNTS.PyMongoError:
            return self.send_json({"error": "Portfolio storage is unavailable. Check MongoDB configuration and connectivity."}, 503)
        except CHAT.ChatError as error:
            return self.send_json({"error": str(error)}, error.status)
        except (ValueError, TypeError, KeyError, UnicodeError):
            return self.send_json({"error": "Invalid JSON or request value."}, 400)

    def stream_market_panel(self, panel, symbols=(), monitor=False, groups=None):
        token = self.session_token()
        feed = LIVE_QUOTES.FEED
        initial = {}
        if panel == "portfolio":
            feed.subscribe(symbols)
        try:
            self.connection.settimeout(15)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if panel == "portfolio":
                try:
                    initial = PERSONAL.portfolio_quotes(",".join(symbols))
                except (OSError, ValueError, KeyError):
                    pass
            revision, sent = -1, None
            first = True
            watch_at = 0.0
            while ACCOUNTS.user(token):
                if HOSTED.enabled():
                    if symbols and time.monotonic() >= watch_at:
                        BRIDGE.watch(symbols)
                        watch_at = time.monotonic() + 25
                    refresh_hosted()
                else:
                    revision = feed.wait(revision)
                state, live = feed.snapshot()
                if panel == "smart":
                    payload = F.snapshot(paths=first, live=(state, live))
                    identity = (payload["time"], payload["freshness"]["feed_at"], payload["freshness"]["state"])
                elif panel == "sector":
                    payload = tick(list(U.U["list"]), (state, live))
                    identity = (payload["time"], payload["freshness"]["feed_at"], payload["freshness"]["state"])
                else:
                    mode = M.market_status()
                    quotes = {}
                    for symbol in symbols:
                        prior = initial.get(symbol, {})
                        base = L.price(symbol)
                        if (prior.get("time") or 0) >= (base.get("time") or 0):
                            base = prior
                        quotes[symbol] = {
                            **LIVE_QUOTES.overlay(base, live.get(symbol), mode == "open"),
                            "sector": (U.U["cls"].get(symbol) or {}).get("sector") or "Unclassified",
                        }
                    payload = {"quotes": quotes, "market": mode, "state": state}
                    identity = (state, mode, tuple((q.get("feed_at"), q.get("time"), q.get("ltp")) for q in quotes.values()))
                if identity != sent:
                    if monitor:
                        if panel == "portfolio":
                            for label, members in (groups or {}).items():
                                stamp = max((quotes.get(symbol, {}).get("feed_at") or 0 for symbol in members), default=0)
                                if stamp:
                                    QUOTE_CHECK.capture(label, "sent", stamp)
                        else:
                            stamp = payload["freshness"].get("feed_at")
                            if stamp:
                                QUOTE_CHECK.capture(panel, "sent", stamp)
                    encoded = json.dumps(payload, separators=(",", ":"))
                    self.wfile.write(f"data: {encoded}\n\n".encode())
                    sent = identity
                    first = panel == "smart" and not payload["stocks"]
                else:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
                time.sleep(0.75)
        except OSError:
            pass
        finally:
            if panel == "portfolio":
                feed.unsubscribe(symbols)

    def stream_option_setups(self, strategy):
        if strategy not in SETUPS.STRATEGIES:
            return self.send_json({"error": "Select a valid setup strategy."}, 400)
        token = self.session_token()
        self.connection.settimeout(15)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        revision, sent = -1, None
        try:
            while ACCOUNTS.user(token):
                if HOSTED.enabled():
                    refresh_hosted()
                    time.sleep(1)
                else:
                    revision = SETUPS.wait_for_update(revision)
                snapshots = [SETUPS.snapshot(symbol, strategy) for symbol in SETUPS.SYMBOLS]
                identity = tuple((item["status"], item.get("as_of") if item["status"] != "closed" else None)
                                 for item in snapshots)
                if identity != sent:
                    payload = json.dumps(snapshots, separators=(",", ":"), allow_nan=False)
                    self.wfile.write(f"data: {payload}\n\n".encode())
                    sent = identity
                else:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except OSError:
            pass

    def stream_option_chain(self):
        self.connection.settimeout(15)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        revision = -1
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                if HOSTED.enabled():
                    refresh_hosted()
                    current = CHAIN.STREAM.revision
                    snapshot = CHAIN.STREAM.snapshot(M.now_ist(), M.market_status()) if current != revision else None
                    revision = current
                    time.sleep(1)
                else:
                    revision, snapshot = CHAIN.STREAM.wait_for_snapshot(revision)
                if snapshot is None:
                    self.wfile.write(b": heartbeat\n\n")
                else:
                    self.wfile.write(b"data: " + json.dumps(snapshot, separators=(",", ":")).encode() + b"\n\n")
                self.wfile.flush()
        except OSError:
            pass

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == UPSTOX_OAUTH.CALLBACK:
            if HOSTED.enabled() and self.allowed_origin() == PUBLIC_ORIGIN and not q.get("state"):
                message, status = "Missing OAuth state. Start sign-in from Market Lab.", 400
            else:
                try:
                    message, status = UPSTOX_OAUTH.complete(self.headers.get("Host", ""), q)
                except ACCOUNTS.PyMongoError:
                    message, status = "Upstox sign-in storage is temporarily unavailable.", 503
            body = message.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            return self.wfile.write(body)
        if not self.allowed_origin():
            return self.send_error(404)
        username = ACCOUNTS.user(self.session_token())
        if not username:
            if self.login_page(u.path):
                return super().do_GET()
            return self.send_json({"error": "Sign in to Market Lab."}, 401)
        if u.path == "/api/auth/me":
            return self.send_json({"personal_space": ACCOUNTS.has_personal_space(username),
                                   "chat_scope": sha256(f"market-lab-chat:{username}".encode()).hexdigest()})
        if (u.path.startswith("/api/personal/") or u.path == "/personal.html") and not ACCOUNTS.has_personal_space(username):
            return self.send_json({"error": "Personal Space is private."}, 403)
        try:
            if HOSTED.enabled() and u.path.startswith("/api/"):
                refresh_hosted()
                if u.path in {"/api/status", "/api/horizon", "/api/sector", "/api/stock"}:
                    BRIDGE.load_history(sys.modules[__name__])
                if u.path in {"/api/options/setups/forward-paper", "/api/market/gap-tracking"}:
                    BRIDGE.sync_reports(live_only=True)
            if u.path == "/api/personal/portfolio":
                return self.send_json({"portfolio": ACCOUNTS.load(username)})
            if u.path == "/api/options/morning-scalper" and not HOSTED.enabled():
                return self.send_json(MORNING_SCALPER.snapshot())
            if u.path == "/api/market/ipos":
                return self.send_json(IPO_RANKINGS.snapshot())
            if u.path == "/api/market/ipo-profile":
                try:
                    return self.send_json(IPO_RANKINGS.profile(q.get("slug", ""), int(time.time() // 3600)))
                except ValueError:
                    return self.send_json({"error": "Invalid IPO profile."}, 400)
                except OSError:
                    return self.send_json({"error": "Issuer profile temporarily unavailable."}, 503)
            if u.path == "/api/chat/status":
                return self.send_json({"configured": bool(CHAT.credential()),
                                       "actions": CHAT.ACTIONS, "jobs": CHAT_JOBS.list()})
            # Smart Money
            if u.path in {"/api/sm/events", "/api/sector/events", "/api/personal/quotes/events"}:
                monitor = bool(q.get("verifyQuotes")) and q["verifyQuotes"] == ACCOUNTS.setting("MARKET_LAB_OPTION_CHECK_DATE")
                if u.path != "/api/personal/quotes/events":
                    panel = "smart" if u.path == "/api/sm/events" else "sector"
                    return self.stream_market_panel(panel, monitor=monitor)
                try:
                    symbols = PERSONAL.portfolio_symbols(q.get("symbols", "").upper(), limit=24)
                    groups = {name: PERSONAL.portfolio_symbols(q.get(name, "").upper())
                              for name in ("holdings", "watchlist")} if monitor else None
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
                return self.stream_market_panel("portfolio", symbols, monitor, groups)
            if u.path == "/api/sm/live":
                return self.send_json(F.snapshot(paths=q.get("paths", "1") == "1"))
            if u.path == "/api/sm/chart":
                return self.send_json(F.chart(q.get("sym", "NIFTY").upper(), q.get("tf", "5m")))
            if u.path == "/api/sm/quote":
                return self.send_json(F.quote(q.get("sym", "NIFTY").upper()))
            if u.path == "/api/research/long-term-picks":
                return self.send_json(long_term_quote_picks())
            # Research note under the stock chart
            if u.path == "/api/research":
                sym = q.get("sym", "").upper()
                if not re.fullmatch(r"[A-Z0-9][A-Z0-9_&-]{0,23}", sym) or sym in {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}:
                    return self.send_json({"error": "indices have no company report"})
                return self.send_json(RS.report(sym, fresh=q.get("fresh") == "1"))
            # Strategy Lab
            if u.path == "/api/lab/trades":
                sym = q.get("sym", "NIFTY").upper()
                if sym not in LV.B.INDICES:          # stocks: swing system only
                    return self.send_json(SW.trades_for(sym, q.get("strat") or None, q.get("exit") or None))
                if q.get("tf") == "1d":
                    return self.send_json({"trades": [], "note": "Index: the intraday system runs on the 5m chart."})
            if u.path == "/api/options/intraday-pcr":
                result = INTRADAY_PCR.status()
                label = CHAT.ACTIONS["replay_intraday_pcr"]
                result["job"] = next((job for job in CHAT_JOBS.list() if job["label"] == label), None)
                return self.send_json(result)
            if u.path == "/api/options/setups/session":
                try:
                    return self.send_json(SETUP_BACKTEST.session_playback(
                        q.get("symbol", "NIFTY").upper(), q.get("target", "T2"), q.get("date"),
                        q.get("strategy", "opening-range")))
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
                except Exception as error:
                    print(f"Intraday session replay: {type(error).__name__}: {error}", flush=True)
                    return self.send_json({"error": "Historical candles or option contracts are unavailable from Upstox."}, 503)
            if u.path == "/api/options/setups/forward-paper":
                return self.send_json(FORWARD_PAPER.stats())
            if u.path == "/api/options/setups/backtest":
                try:
                    reports = {"holdout": SETUP_BACKTEST.HOLDOUT, "windows": SETUP_BACKTEST.WINDOWS,
                               "regime": SETUP_BACKTEST.REGIME, "adx": SETUP_BACKTEST.ADX_SWEEP,
                               "fresh-adx": SETUP_BACKTEST.FRESH_ADX, "fresh-time": SETUP_BACKTEST.FRESH_TIME,
                               "dow": SETUP_BACKTEST.DOW_OUTPUT, "dow-time": SETUP_BACKTEST.DOW_TIME_OUTPUT,
                               "opening-range-holdout": SETUP_BACKTEST.OPENING_RANGE_HOLDOUT,
                               "opening-range-retest": SETUP_BACKTEST.OPENING_RANGE_RETEST,
                               "opening-range-lengths": SETUP_BACKTEST.OPENING_RANGE_LENGTHS,
                               "opening-range-length-holdout": SETUP_BACKTEST.OPENING_RANGE_LENGTH_HOLDOUT,
                               "opening-range-morning": SETUP_BACKTEST.OPENING_RANGE_MORNING,
                               "opening-range-time-holdout": SETUP_BACKTEST.OPENING_RANGE_TIME_HOLDOUT,
                               "opening-range-time-adx": SETUP_BACKTEST.OPENING_RANGE_TIME_ADX,
                               "index-time-holdout": SETUP_BACKTEST.INDEX_TIME_HOLDOUT,
                               "index-time-adx30": SETUP_BACKTEST.INDEX_TIME_ADX30}
                    report = reports.get(q.get("scope"), SETUP_BACKTEST.OUTPUT)
                    return self.send_json(json.loads(report.read_text()))
                except FileNotFoundError:
                    return self.send_json({"error": "No intraday setup replay has been saved yet."}, 404)
            if u.path == "/api/options/setups/events":
                return self.stream_option_setups(q.get("strategy", "opening-range"))
            if u.path == "/api/options/setups":
                try:
                    return self.send_json(SETUPS.snapshot(q.get("symbol", "NIFTY").upper(), q.get("strategy", "opening-range")))
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
            if u.path == "/api/options/chain/events":
                return self.stream_option_chain()
            if u.path == "/api/options/strike-chart":
                try:
                    return self.send_json(CHAIN.strike_chart(q.get("symbol", "NIFTY"), q.get("expiry"),
                                                            q.get("strike"), q.get("side"), q.get("interval", "5m")))
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
                except HTTPError as error:
                    message = ("Upstox rejected the market-data credentials. Check the Analytics Token or reconnect."
                               if error.code in (401, 403) else "Upstox candle data is temporarily unavailable.")
                    return self.send_json({"error": message}, 502)
                except (OSError, OVERVIEW.ConnectionError):
                    return self.send_json({"error": "Upstox candle data is temporarily unavailable."}, 503)
            if u.path == "/api/options/chain":
                try:
                    return self.send_json(CHAIN.snapshot(q.get("symbol", "NIFTY").upper(), q.get("expiry")))
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
            if u.path == "/api/lab/options":
                try:
                    report = json.loads(OPTIONS_BACKTEST.read_text())
                except FileNotFoundError:
                    return self.send_json({"error": "No NIFTY options backtest has been generated yet."}, 404)
                return self.send_json(report)
            if u.path == "/api/lab/daily-watchlist":
                return self.send_json(DAILY_WATCHLIST.snapshot())
            if u.path == "/api/lab/swing":
                return self.send_json(SW.summary())
            if u.path == "/api/lab/trades":
                return self.send_json(LV.chart_trades(q.get("sym", "NIFTY").upper(), q.get("tf", "5m"), q.get("strat") or None,
                                                      q.get("trend") or None, q.get("exit") or None))
            if u.path == "/api/lab/summary":
                p = M.DATA / "lab_summary.json"
                return self.send_json({**json.loads(p.read_text()), "list": list(STRATEGIES)} if p.exists() else {"error": "run python -m lab.report"})
            if u.path == "/api/lab/journal":
                return self.send_json(LV.journal())
            # Sector Map
            if u.path == "/api/personal/quotes":
                try:
                    return self.send_json({"quotes": PERSONAL.portfolio_quotes(q.get("symbols", "").upper())})
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
                except (OSError, OVERVIEW.ConnectionError):
                    return self.send_json({"error": "Upstox holdings quotes are temporarily unavailable."}, 503)
            if u.path == "/api/personal/swing-plans":
                return self.send_json(PERSONAL.swing_plans(SW.STATE["live"]))
            if u.path == "/api/personal/long-term":
                return self.send_json({"picks": PERSONAL.long_term_picks()})
            if u.path == "/api/personal/dividends":
                try:
                    return self.send_json(PERSONAL.scored_dividends())
                except (OSError, ValueError, KeyError):
                    return self.send_json({"error": "Dividend data is temporarily unavailable."}, 503)
            if u.path == "/api/personal/swing-exits":
                try:
                    return self.send_json(PERSONAL.swing_exit_report())
                except FileNotFoundError:
                    return self.send_json({"error": "Swing exit report unavailable."}, 404)
            if u.path == "/api/personal/news":
                try:
                    return self.send_json({"news": PERSONAL.portfolio_news(q.get("symbols", "").upper())})
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
            if u.path == "/api/personal/ipos":
                try:
                    return self.send_json(PERSONAL.current_ipos())
                except (OSError, ValueError):
                    return self.send_json({"error": "NSE IPO feed is temporarily unavailable."}, 503)
            if u.path == "/api/market/events":
                calendar = CAL.upcoming(M.now_ist())
                headlines = sector_headlines()
                if not headlines:
                    headlines = N.market()[:14]
                return self.send_json({**calendar, "headlines": [
                    {**row, "impact": CAL.impact(row["title"])} for row in headlines]})
            if u.path == "/api/market/dividends":
                try:
                    return self.send_json(CAL.dividends(M.now_ist().date()))
                except (OSError, ValueError):
                    return self.send_json({"error": "NSE corporate actions are temporarily unavailable."}, 503)
            if u.path == "/api/market/gap-tracking":
                return self.send_json(GAP_TRACKING.status())
            if u.path == "/api/market/gap-backtest":
                try:
                    if q.get("scope") == "bands":
                        earlier = json.loads(GAP_INPUTS_BACKTEST.OUTPUT.read_text())
                        return self.send_json(GAP_BACKTEST.flat_band_comparison(earlier))
                    reports = {"inputs": GAP_INPUTS_BACKTEST.OUTPUT, "windows": GAP_BACKTEST.WINDOWS_OUTPUT,
                               "band-holdout": GAP_BACKTEST.HOLDOUT_OUTPUT}
                    report = reports.get(q.get("scope"), GAP_BACKTEST.OUTPUT)
                    return self.send_json(json.loads(report.read_text()))
                except FileNotFoundError:
                    return self.send_json({"error": "No NIFTY opening-gap backtest is available."}, 404)
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 422)
            if u.path == "/api/market/breadth":
                return self.send_json(BREADTH_WATCH.breadth())
            if u.path == "/api/sector/watch":
                try:
                    symbols = PERSONAL.portfolio_symbols(q.get("symbols", "").upper(), limit=25)
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
                return self.send_json(BREADTH_WATCH.watch(symbols))
            if u.path == "/api/market/overview":
                return self.send_json(OVERVIEW.snapshot())
            if u.path == "/api/status":
                return self.send_json(platform_status())
            if u.path == "/api/sector/replay":
                return self.send_json(L.replay_session() or {"snaps": [], "error": "No recorded session is available yet."})
            if u.path == "/api/horizon":
                return self.send_json(horizon(q.get("range", "today")))
            if u.path == "/api/sector":
                return self.send_json(sector_view(q.get("name", "Energy"), q.get("range", "today")))
            if u.path == "/api/stock":
                return self.send_json(stock_view(q.get("sym", "RELIANCE")))
            if u.path == "/api/search":
                return self.send_json(search(q.get("q", "")))
            if u.path == "/api/chart":
                return self.send_json(chart(q.get("sym", "RELIANCE").upper(), q.get("tf", "5m")))
            if u.path == "/api/tick":
                return self.send_json(tick([s for s in q.get("syms", "").split(",") if s][:150]))
        except ACCOUNTS.PyMongoError:
            return self.send_json({"error": "Portfolio storage is unavailable. Check MongoDB configuration and connectivity."}, 503)
        except Exception as e:
            import traceback
            traceback.print_exc()
            return self.send_json({"error": str(e)}, 500)
        return super().do_GET()


def boot():
    log = lambda m: print(m, flush=True)
    U.U["list"] = U.nifty500()
    if U.CLS.exists():
        U.U["cls"] = json.loads(U.CLS.read_text())
    threading.Thread(target=L.run, kwargs={"log": log}, daemon=True).start()
    threading.Thread(target=F.run, kwargs={"log": log}, daemon=True).start()
    threading.Thread(target=LIVE_QUOTES.FEED.run, args=(quote_universe,), daemon=True).start()
    threading.Thread(target=CHAIN.STREAM.run, daemon=True).start()
    threading.Thread(target=SETUPS.run, daemon=True).start()
    threading.Thread(target=FORWARD_PAPER.run, daemon=True).start()
    if not HOSTED.enabled():
        threading.Thread(target=MORNING_SCALPER.run, daemon=True).start()
    threading.Thread(target=GAP_TRACKING.run, daemon=True).start()
    threading.Thread(target=LV.run, kwargs={"log": log}, daemon=True).start()
    threading.Thread(target=SW.run, kwargs={"log": log}, daemon=True).start()


    def personal_research():
        while True:
            try:
                PERSONAL.warm_research()
            except Exception as error:
                log(f"Personal Space research: {type(error).__name__}")
            time.sleep(3600)

    threading.Thread(target=personal_research, daemon=True).start()

    def slow():
        while True:
            try:
                U.build_classification(log)
                U.build_history(log)
            except Exception as e:
                log(f"universe: {e}")
            time.sleep(3600)
    threading.Thread(target=slow, daemon=True).start()

    def warm():
        while True:
            try:
                N.warm([s["name"] for s in U.SECTORS])
                _C["mk"] = (time.time(), N.market())
            except Exception as e:
                log(f"news: {e}")
            time.sleep(600)
    threading.Thread(target=warm, daemon=True).start()


def validate_deployment():
    if not PUBLIC_ORIGIN:
        if HOSTED.enabled():
            raise SystemExit("Set MARKET_LAB_PUBLIC_ORIGIN to the Vercel production origin.")
        return
    origin = urlparse(PUBLIC_ORIGIN)
    if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
            or origin.path or origin.query or origin.fragment):
        raise SystemExit("MARKET_LAB_PUBLIC_ORIGIN must be a bare HTTPS origin.")
    if ACCOUNTS.setting("MARKET_LAB_PASSWORD").strip() in {"", "admin"}:
        raise SystemExit("Set a non-default MARKET_LAB_PASSWORD before enabling a public origin.")


if __name__ == "__main__":
    if "--seed-reports" in sys.argv:
        BRIDGE.sync_reports(upload=True)
        BRIDGE.sync_daily_bars(upload=True)
        raise SystemExit(0)
    validate_deployment()
    if HOSTED.enabled() and "--worker" in sys.argv:
        BRIDGE.sync_reports(live_only=True)
        BRIDGE.sync_daily_bars()
        boot()
        BRIDGE.send_updates(sys.modules[__name__])
    if HOSTED.enabled():
        BRIDGE.sync_reports()
    else:
        boot()
    print(f"Market LAB: {PUBLIC_ORIGIN or f'http://localhost:{PORT}'}", flush=True)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
