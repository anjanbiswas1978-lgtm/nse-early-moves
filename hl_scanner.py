#!/usr/bin/env python3
"""
Weekly / Monthly High-Low scanner for NSE + BSE cash, F&O and MCX (Upstox).

Modes
  python hl_scanner.py levels   # builds/refreshes prev-week & prev-month H/L -> levels.json
  python hl_scanner.py scan     # live check vs. levels every run (use every 5 min) -> Telegram

Levels = high/low of the LAST COMPLETED weekly and monthly candle.
Alert states per level (highest state wins, each state alerts once per day):
  NEAR   : price within NEAR_PCT of the level (not yet there)
  TOUCH  : day's high/low reached within TOUCH_PCT of the level, price not beyond it
  BREAK  : price beyond the level by > BREAK_BUF_PCT, crossed TODAY (previous close was inside it).
           Levels the previous close was already beyond are old news and are skipped.
           SL (stops.py): the nearest of the week high, month high and latest 4h candle high + 1 point
           for a downside break (lows - 1 point upside), others shown as alt SL; SL_PCT beyond the
           level without any. T1/T2 = 1R/2R. Each message starts with the breaks whose stop is nearest.
  REJECTION: a completed RJ_TF-minute candle reaches the level (or pokes past it), closes back on the
             original side with a long wick (>= RJ_WICK of its range) -> separate alert with SL/targets

Env: UPSTOX_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Optional env: MIN_PRICE (20, cash stocks below it are left out; 0 = off), HL_SCAN_VERBOSE (1 = Telegram status messages for a hand-run scan), NEAR_PCT (0.30), TOUCH_PCT (0.05), BREAK_BUF_PCT (0.10), SL_PCT (0.60), INCLUDE_BSE (1),
              INCLUDE_MCX (1), MCX_ROLL_DAYS (2), RJ_ENABLE (1), RJ_TF (15), RJ_WICK (0.5), RJ_SL_BUF (0.10), MAX_MINUTES (50), FORCE (1 = ignore market hours)
"""
import gzip
import io
import json
import os
import sys
import time
import datetime as dt
from urllib.parse import quote

import requests

import market_day
import paper
import stops
import hl_current                                    # Telegram sending with outbox + pacing
import flow
import upstox_rl

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
API = "https://api.upstox.com/v2"
INSTR_URL = "https://assets.upstox.com/market-quote/instruments/exchange/{}.json.gz"
TOKEN = os.environ.get("UPSTOX_TOKEN", "")
HDR = {"Accept": "application/json", "Authorization": f"Bearer {TOKEN}"}

NEAR_PCT = float(os.environ.get("NEAR_PCT", "0.30"))
TOUCH_PCT = float(os.environ.get("TOUCH_PCT", "0.05"))
BREAK_BUF_PCT = float(os.environ.get("BREAK_BUF_PCT", "0.10"))  # price must clear the level by this %
SL_PCT = float(os.environ.get("SL_PCT", "0.60"))
H4_FETCH_MAX = int(os.environ.get("H4_FETCH_MAX", "40"))   # 4h-candle downloads per scan for BREAK stops
FLOW_FETCH_MAX = int(os.environ.get("FLOW_FETCH_MAX", "40"))  # 1-minute candle downloads per scan for delta/CVD
MIN_PRICE = float(os.environ.get("MIN_PRICE", "20"))   # cash stocks below this price are left out (as hl_current)
INCLUDE_BSE = os.environ.get("INCLUDE_BSE", "1") == "1"
INCLUDE_MCX = os.environ.get("INCLUDE_MCX", "1") == "1"
MCX_ROLL_DAYS = int(os.environ.get("MCX_ROLL_DAYS", "2"))  # switch to next contract this many days before expiry
RJ_ENABLE = os.environ.get("RJ_ENABLE", "1") == "1"      # rejection-candle alerts
RJ_TF = int(os.environ.get("RJ_TF", "15"))                  # rejection candle timeframe, minutes
RJ_WICK = float(os.environ.get("RJ_WICK", "0.5"))           # min wick as share of candle range
RJ_SL_BUF = float(os.environ.get("RJ_SL_BUF", "0.10"))      # SL buffer beyond the rejection candle, %
RJ_POKE_PCT = float(os.environ.get("RJ_POKE_PCT", "1.0"))   # ignore levels the day's high/low pushed beyond by more than this %
SCAN_BUDGET_SEC = float(os.environ.get("SCAN_BUDGET_SEC", "150"))  # max time spent on rejection checks per run
RJ_MAX_CHECKS = int(os.environ.get("RJ_MAX_CHECKS", "80"))         # max rejection checks (API calls) per run
CYCLE_DEADLINE = float(os.environ.get("CYCLE_DEADLINE") or 0)      # epoch set by hl_loop.py; 0 = none


def time_left():
    return CYCLE_DEADLINE - time.time() if CYCLE_DEADLINE else float("inf")
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "50"))
FORCE = os.environ.get("FORCE", "0") == "1"

LEVELS_FILE = "levels.json"
STATE_FILE = "state.json"
RANK = {"NEAR": 1, "TOUCH": 2, "BREAK": 3}
LEVEL_NAMES = {"pwh": "Prev Week High", "pwl": "Prev Week Low",
               "pmh": "Prev Month High", "pml": "Prev Month Low"}


# ----------------------------------------------------------------- helpers
def now_ist():
    return dt.datetime.now(IST)


def tg(text):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("telegram secrets missing (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        print(text)
        return
    for i in range(0, len(text), 3800):
        chunk = text[i:i + 3800]
        for attempt in range(3):
            try:
                r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                                  data={"chat_id": chat, "text": chunk}, timeout=20)
                print("telegram", r.status_code, r.text[:200])
                if r.status_code != 429:
                    break
                wait = (r.json().get("parameters") or {}).get("retry_after", 5)
                time.sleep(min(float(wait) + 1, 60))
            except Exception as e:  # noqa
                print("telegram error", e)
                break


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    """Write to a temp file, then rename: a job killed mid-write never leaves a half-written file
    (which the always-run commit step would otherwise commit)."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def get(url, params=None, retries=4):
    """Upstox GET. Retries 429s and network errors (timeouts, resets); returns the last response,
    or None if every attempt failed at the network level. Raises PermissionError on 401/403."""
    r = None
    for attempt in range(retries):
        upstox_rl.acquire()
        try:
            r = requests.get(url, headers=HDR, params=params, timeout=30)
        except requests.RequestException as e:
            print(f"network error ({type(e).__name__}), attempt {attempt + 1}/{retries}: {url[:90]}")
            r = None
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 429:
            print("upstox 429, cooling down")
            upstox_rl.cooldown(8 * (attempt + 1))   # every caller on this runner backs off
            continue
        if r.status_code in (401, 403):
            raise PermissionError(f"Upstox auth failed ({r.status_code}): {r.text[:200]}")
        return r
    return r


def fmt(x):
    return f"{x:,.2f}"


# ----------------------------------------------------------------- universe
def fetch_instruments(exch, tries=3):
    for attempt in range(tries):
        try:
            r = requests.get(INSTR_URL.format(exch), timeout=120)
            r.raise_for_status()
            return json.loads(gzip.GzipFile(fileobj=io.BytesIO(r.content)).read())
        except (requests.RequestException, OSError, ValueError) as e:
            if attempt == tries - 1:
                raise
            print(f"instrument list {exch} failed ({e}), retrying")
            time.sleep(10 * (attempt + 1))


def build_universe():
    """Return ordered dict: instrument_key -> {sym, seg, fno}. F&O first, then NSE cash, then BSE-only."""
    nse = fetch_instruments("NSE")
    eq = {r["trading_symbol"]: r["instrument_key"] for r in nse
          if r.get("segment") == "NSE_EQ" and r.get("instrument_type") == "EQ"}
    idx = {r["instrument_key"]: r for r in nse if r.get("segment") == "NSE_INDEX"}
    idx_by_name = {}
    for r in idx.values():
        idx_by_name[(r.get("name") or "").upper().replace(" ", "")] = r["instrument_key"]
        idx_by_name[(r.get("trading_symbol") or "").upper().replace(" ", "")] = r["instrument_key"]

    fno_keys = set()
    for r in nse:
        if r.get("segment") == "NSE_FO" and r.get("instrument_type") == "FUT":
            uk = r.get("underlying_key")
            if not uk:
                s = (r.get("underlying_symbol") or "").upper()
                uk = eq.get(s) or idx_by_name.get(s.replace(" ", ""))
            if uk:
                fno_keys.add(uk)

    uni = {}
    # 1) F&O underlyings (stocks + indices)
    for k in fno_keys:
        if k in idx:
            uni[k] = {"sym": idx[k].get("trading_symbol") or idx[k].get("name"), "seg": "INDEX", "fno": True}
    for s, k in eq.items():
        if k in fno_keys:
            uni[k] = {"sym": s, "seg": "NSE", "fno": True}
    # 2) NSE cash
    for s, k in eq.items():
        uni.setdefault(k, {"sym": s, "seg": "NSE", "fno": False})
    # 3) MCX: nearest-expiry future per commodity (no spot on MCX, so the contract itself is scanned)
    if INCLUDE_MCX:
        mcx = fetch_instruments("MCX")
        today_ms = (now_ist() + dt.timedelta(days=MCX_ROLL_DAYS)).timestamp() * 1000
        best = {}
        for r in mcx:
            if r.get("segment") == "MCX_FO" and r.get("instrument_type") == "FUT":
                u, exp = r.get("underlying_symbol") or r.get("name"), r.get("expiry")
                if not u or not exp or exp < today_ms:
                    continue
                if u not in best or exp < best[u][0]:
                    best[u] = (exp, r)
        for u, (_, r) in best.items():
            uni[r["instrument_key"]] = {"sym": r["trading_symbol"], "seg": "MCX", "fno": False}
    # 4) BSE-only cash. Matched by ISIN, not symbol: a company's BSE symbol can differ from its NSE one
    #    (it was then scanned twice), and an unrelated BSE company can share an NSE symbol (it was then
    #    skipped). Only company shares (ISIN "INE..."): BSE_EQ also lists government securities and
    #    state loans (IN0..IN9) and mutual fund / ETF units (INF).
    if INCLUDE_BSE:
        nse_isins = {isin_of(r) for r in nse
                     if r.get("segment") == "NSE_EQ" and r.get("instrument_type") == "EQ"}
        bse = fetch_instruments("BSE")
        for r in bse:
            if r.get("segment") != "BSE_EQ":
                continue
            s, isin = r.get("trading_symbol"), isin_of(r)
            if s and isin.startswith("INE") and isin not in nse_isins:
                uni.setdefault(r["instrument_key"], {"sym": s, "seg": "BSE", "fno": False})
    return uni


def isin_of(r):
    """ISIN of an equity instrument: the isin field, else the part of the key after '|'."""
    return (r.get("isin") or str(r.get("instrument_key", "")).split("|", 1)[-1]).upper()


# ----------------------------------------------------------------- levels
def compute_levels(key):
    today = now_ist().date()
    frm = today - dt.timedelta(days=75)
    url = f"{API}/historical-candle/{quote(key, safe='')}/day/{today}/{frm}"
    r = get(url)
    if r is None:                                   # every attempt failed at the network level
        raise ConnectionError(f"no response for {key}")
    if r.status_code == 429 or r.status_code >= 500:  # temporary: an error, retried, never "no data"
        raise RuntimeError(f"HTTP {r.status_code} for {key}")
    if r.status_code != 200:                        # definite (e.g. 400 unknown instrument): no data
        return None
    candles = (r.json().get("data") or {}).get("candles") or []
    cur_wk = today.isocalendar()[:2]
    cur_mo = (today.year, today.month)
    wk, mo = {}, {}
    for c in candles:
        d = dt.date.fromisoformat(c[0][:10])
        h, l = float(c[2]), float(c[3])
        for bucket, k in ((wk, d.isocalendar()[:2]), (mo, (d.year, d.month))):
            if k in bucket:
                bucket[k] = (max(bucket[k][0], h), min(bucket[k][1], l))
            else:
                bucket[k] = (h, l)
    pw = [k for k in wk if k < cur_wk]
    pm = [k for k in mo if k < cur_mo]
    if not pw or not pm:
        return None
    w, m = wk[max(pw)], mo[max(pm)]
    return {"pwh": w[0], "pwl": w[1], "pmh": m[0], "pml": m[1],
            "wk": f"{cur_wk[0]}-{cur_wk[1]}", "mo": f"{cur_mo[0]}-{cur_mo[1]}"}


def price_filtered(meta):
    """MIN_PRICE applies to cash stocks only: F&O stocks, indices and MCX are always kept."""
    return meta.get("seg") in ("NSE", "BSE") and not meta.get("fno")


def apply_min_price(uni):
    """Leave out cash stocks whose last price is below MIN_PRICE. One quote sweep (~40 calls).
    Only a known low price removes a stock: a missing quote never does."""
    if MIN_PRICE <= 0:
        return uni
    cash = [k for k, v in uni.items() if price_filtered(v)]
    try:
        q = fetch_quotes(cash)
    except PermissionError as e:
        tg(f"⚠️ HL scanner levels job: {e}")
        raise
    low = {k for k in cash if isinstance((q.get(k) or {}).get("last_price"), (int, float))
           and q[k]["last_price"] < MIN_PRICE}
    print(f"min price {MIN_PRICE:g}: {len(low)} of {len(cash)} cash stocks left out "
          f"({len(cash) - len(q)} without a quote kept)")
    return {k: v for k, v in uni.items() if k not in low}


def shared_levels(today):
    """Levels hl_current.py built today (levels_cur.json, pushed by HL live) from the same daily
    candles: its PWH/PWL/PMH/PML are exactly this scanner's pwh/pwl/pmh/pml, so they are reused
    instead of downloading the candles a second time. (Older versions kept them in state_cur.json.)"""
    for path in ("levels_cur.json", "state_cur.json"):
        st = load_json(path, {})
        if st.get("date") == str(today) and st.get("levels"):
            return st["levels"]
    return {}


def from_shared(entry, cur_wk, cur_mo):
    """Our level entry from an hl_current entry, or None if it is missing or incomplete (then the
    candles are downloaded here as before, e.g. a previous week with no trading days)."""
    lv = (entry or {}).get("lv") or {}
    if not all(isinstance(lv.get(k), (int, float)) for k in ("PWH", "PWL", "PMH", "PML")):
        return None
    return {"pwh": lv["PWH"], "pwl": lv["PWL"], "pmh": lv["PMH"], "pml": lv["PML"], "wk": cur_wk, "mo": cur_mo}


def levels_mode():
    start = time.time()
    today = now_ist().date()
    cur_wk = "%d-%d" % today.isocalendar()[:2]
    cur_mo = f"{today.year}-{today.month}"
    uni = apply_min_price(build_universe())
    store = load_json(LEVELS_FILE, {"items": {}})
    items = store["items"]
    # drop instruments no longer in the universe
    for k in list(items):
        if k not in uni:
            del items[k]
    # Instruments that gave no levels this week/month (too little history, unknown to Upstox) are
    # remembered and not downloaded again until the week or month changes; they used to be retried
    # every day, filling the run up to MAX_MINUTES.
    period = f"{cur_wk}|{cur_mo}"
    nodata = store["nodata"] = {k: p for k, p in (store.get("nodata") or {}).items()
                                if k in uni and p == period}
    todo = [k for k in uni if nodata.get(k) != period
            and not (k in items and items[k].get("wk") == cur_wk and items[k].get("mo") == cur_mo)]
    shared = shared_levels(today)
    print(f"universe={len(uni)} to_refresh={len(todo)} no_data_skipped={len(nodata)} "
          f"shared_from_hl_current={len(shared)}")
    done, failed, streak, note, reused = 0, 0, 0, "", 0
    try:
        for k in todo:
            if (time.time() - start) / 60 > MAX_MINUTES:
                note = f" Stopped at the {MAX_MINUTES:g}-minute cap."
                break
            lv = from_shared(shared.get(k), cur_wk, cur_mo)
            if lv:                                  # no download needed
                lv.update(uni[k]); items[k] = lv; reused += 1
                continue
            try:
                lv = compute_levels(k)
                streak = 0
                if not lv:                          # answered, but no levels: skip until next week/month
                    nodata[k] = period
            except PermissionError:
                raise
            except Exception as e:                  # one bad instrument must not end the job
                print("levels failed", k, repr(e)[:150])
                lv, failed, streak = None, failed + 1, streak + 1
                if streak >= 25:                    # network is down, not one bad symbol: stop, keep what we have
                    note = f" Stopped after {streak} errors in a row: {repr(e)[:120]}"
                    break
            if lv:
                lv.update(uni[k])
                items[k] = lv
                nodata.pop(k, None)
            elif k in items:
                items[k].update(uni[k])
            done += 1
            time.sleep(0.95)  # stays under Upstox 2000 requests / 30 min
            if done % 100 == 0:
                save_json(LEVELS_FILE, store)
    except PermissionError as e:
        tg(f"⚠️ HL scanner levels job: {e}")
        raise
    finally:                                        # always keep the levels computed so far
        store["updated"] = now_ist().isoformat()
        save_json(LEVELS_FILE, store)
    fresh = sum(1 for v in items.values() if v.get("wk") == cur_wk and v.get("mo") == cur_mo)
    tg(f"📚 HL levels refreshed: {fresh}/{len(uni)} instruments ready "
       f"(F&O {sum(1 for v in items.values() if v.get('fno'))}), {reused} reused from HL live, "
       f"{done} downloaded, {len(nodata)} without data (skipped until next week/month), {failed} errors.{note}")


# ----------------------------------------------------------------- scan
def classify(ltp, hi, lo, level, side, pc=None):
    """side 'H' = resistance (prev high), 'L' = support (prev low). pc = previous close (None = unknown)."""
    if side == "H":
        if pc is not None and pc > level:          # broken on an earlier day: not news today
            return None
        if ltp > level * (1 + BREAK_BUF_PCT / 100):
            return "BREAK"
        if hi >= level * (1 - TOUCH_PCT / 100):
            return "TOUCH"
        if ltp >= level * (1 - NEAR_PCT / 100):
            return "NEAR"
    else:
        if pc is not None and pc < level:
            return None
        if ltp < level * (1 - BREAK_BUF_PCT / 100):
            return "BREAK"
        if lo <= level * (1 + TOUCH_PCT / 100):
            return "TOUCH"
        if ltp <= level * (1 + NEAR_PCT / 100):
            return "NEAR"
    return None


def fetch_quotes(keys):
    out = {}
    for i in range(0, len(keys), 100):
        batch = keys[i:i + 100]
        r = get(f"{API}/market-quote/quotes", params={"instrument_key": ",".join(batch)})
        if r is None or r.status_code != 200:
            print("quote error", "network" if r is None else f"{r.status_code} {r.text[:150]}")
            continue
        for q in (r.json().get("data") or {}).values():
            tokn = q.get("instrument_token")
            if tokn:
                out[tokn] = q
        time.sleep(0.2)
    return out


def intraday_candles(key, tf, offset_min, now):
    """Today's completed tf-minute candles, built from 1-minute data. Returns [(idx, start_min, [o,h,l,c])]."""
    r = get(f"{API}/historical-candle/intraday/{quote(key, safe='')}/1minute")
    if r is None or r.status_code != 200:
        return []
    raw = (r.json().get("data") or {}).get("candles") or []
    buckets = {}
    for c in reversed(raw):  # API returns newest first
        t = dt.datetime.fromisoformat(c[0])
        m = t.hour * 60 + t.minute
        if m < offset_min:
            continue
        idx = (m - offset_min) // tf
        o, h, l, cl = (float(x) for x in c[1:5])
        b = buckets.get(idx)
        if b is None:
            buckets[idx] = [o, h, l, cl]
        else:
            b[1], b[2], b[3] = max(b[1], h), min(b[2], l), cl
    nowm = now.hour * 60 + now.minute
    return [(i, offset_min + i * tf, b) for i, b in sorted(buckets.items())
            if nowm >= offset_min + (i + 1) * tf]


def is_rejection(b, level, side):
    """Candle reached the level (or poked beyond it), closed back on the right side, with a long wick."""
    o, h, l, c = b
    rng = h - l
    if rng <= 0:
        return None
    if side == "H":
        wick = (h - max(o, c)) / rng
        if h >= level * (1 - TOUCH_PCT / 100) and c < level and wick >= RJ_WICK:
            return wick
    else:
        wick = (min(o, c) - l) / rng
        if l <= level * (1 + TOUCH_PCT / 100) and c > level and wick >= RJ_WICK:
            return wick
    return None


# Telegram status messages for a hand-run debug scan ("started", "no alerts", ...). This used to be
# switched on by GITHUB_EVENT_NAME == workflow_dispatch (the old HL scan workflow), but HL live now
# restarts itself with workflow_dispatch, which would send these on every 5-minute scan.
MANUAL = os.environ.get("HL_SCAN_VERBOSE") == "1"


def scan_mode():
    n = now_ist()
    if MANUAL:
        tg("HL scan manual run started - Telegram connection OK.")
    if not FORCE and n.weekday() > 4:
        print("weekend")
        if MANUAL:
            tg("HL scan manual run OK - weekend, markets closed.")
        return
    equity_open = dt.time(9, 15) <= n.time() <= dt.time(15, 35)
    mcx_open = dt.time(9, 0) <= n.time() <= dt.time(23, 35)
    if not FORCE and not (equity_open or mcx_open):
        print("outside market hours")
        if MANUAL:
            tg("HL scan manual run OK - outside market hours.")
        return
    store = load_json(LEVELS_FILE, {"items": {}})
    today = n.date()
    cur_wk = "%d-%d" % today.isocalendar()[:2]
    cur_mo = f"{today.year}-{today.month}"
    items = {}
    for k, v in store["items"].items():
        if v.get("wk") != cur_wk or v.get("mo") != cur_mo:
            continue
        is_mcx = v.get("seg") == "MCX"
        if FORCE or (mcx_open if is_mcx else equity_open):
            items[k] = v
    if not items:
        print("no fresh levels; run levels mode first")
        if MANUAL:
            tg("HL scan manual run: no levels ready for the open segments. Run HL levels first.")
        return
    if not FORCE:
        # exchange holidays: quotes still show the previous session, so skip segments that have
        # not traded today (checked on a reference instrument, see market_day.py)
        open_seg = {}
        if equity_open and any(v.get("seg") != "MCX" for v in items.values()):
            open_seg["EQ"] = market_day.traded_today("EQ", n)
        mcx = [(k, v.get("sym")) for k, v in items.items() if v.get("seg") == "MCX"]
        if mcx_open and mcx:
            open_seg["MCX"] = market_day.traded_today("MCX", n, market_day.mcx_refs(mcx))
        items = {k: v for k, v in items.items() if open_seg.get("MCX" if v.get("seg") == "MCX" else "EQ")}
        if not items:
            print("no segment has traded today (holiday or not open yet)")
            if MANUAL:
                tg("HL scan manual run OK - no trades today in the open segments (exchange holiday?).")
            return

    state = load_json(STATE_FILE, {})
    if state.get("date") != str(today):
        state = {"date": str(today), "sent": {}}
    sent = state["sent"]

    try:
        quotes = fetch_quotes(list(items))
    except PermissionError as e:
        tg(f"⚠️ HL scanner: {e}")
        raise

    alerts = {}
    pending = []
    for k, lv in items.items():
        q = quotes.get(k)
        if not q:
            continue
        ltp = q.get("last_price")
        ohlc = q.get("ohlc") or {}
        hi, lo = ohlc.get("high") or ltp, ohlc.get("low") or ltp
        if not ltp:
            continue
        if ltp < MIN_PRICE and price_filtered(lv):     # fell below MIN_PRICE since the levels were built
            continue
        nc = q.get("net_change")
        pc = ltp - nc if nc is not None else None   # previous close
        hits = []
        for name in ("pwh", "pwl", "pmh", "pml"):
            side = "H" if name.endswith("h") else "L"
            st = classify(ltp, hi, lo, lv[name], side, pc)
            if not st:
                continue
            sk = f"{k}|{name}"
            if RANK[st] <= sent.get(sk, 0):
                continue
            sent[sk] = RANK[st]
            if (st in ("NEAR", "TOUCH") and not lv.get("fno") and lv.get("seg") != "MCX"
                    and n.strftime("%H:%M") < hl_current.QUIET_UNTIL):
                continue                             # the open's flood: cash NEAR/TOUCH recorded, not sent
            hits.append((name, side, st))
        if hits:
            alerts[k] = [lv, ltp, hits, []]
        if RJ_ENABLE:
            cands, prox = [], 9.9
            for name in ("pwh", "pwl", "pmh", "pml"):
                lvl = lv[name]
                if name.endswith("h"):
                    if lvl * (1 - TOUCH_PCT / 100) <= hi <= lvl * (1 + RJ_POKE_PCT / 100):
                        cands.append((name, "H"))
                        prox = min(prox, abs(hi / lvl - 1))
                else:
                    if lvl * (1 - RJ_POKE_PCT / 100) <= lo <= lvl * (1 + TOUCH_PCT / 100):
                        cands.append((name, "L"))
                        prox = min(prox, abs(lo / lvl - 1))
            if cands:
                pending.append((prox, k, lv, ltp, cands))

    # rejection checks: closest-to-level first, within a fixed time budget
    pending.sort(key=lambda x: x[0])
    t0, checked = time.time(), 0
    for prox, k, lv, ltp, cands in pending:
        if time.time() - t0 > SCAN_BUDGET_SEC or checked >= RJ_MAX_CHECKS or time_left() < 15:
            print(f"rejection budget reached after {checked} of {len(pending)} checks")
            break
        offset = 9 * 60 if lv.get("seg") == "MCX" else 9 * 60 + 15
        candles = intraday_candles(k, RJ_TF, offset, n)
        checked += 1
        time.sleep(0.15)
        rj = []
        for idx, start, b in candles[-3:]:
            for name, side in cands:
                wick = is_rejection(b, lv[name], side)
                sk = f"{k}|{name}|RJ"
                if wick is not None and idx > sent.get(sk, -1):
                    sent[sk] = idx
                    rj.append((name, side, start, b, wick))
        if rj:
            alerts.setdefault(k, [lv, ltp, [], []])[3].extend(rj)
    print(f"quotes={len(quotes)}/{len(items)} rejection_checks={checked}/{len(pending)} alerts={len(alerts)} "
          f"rate_limit_wait={upstox_rl.waited()}s")
    alerts = [(k, v[0], v[1], v[2], v[3]) for k, v in alerts.items()]

    if not alerts:
        print("no new alerts")
        if state.get("outbox"):                      # still deliver what an earlier scan could not
            try:
                hl_current.send("", state["outbox"])
            except Exception as e:
                print("send failed:", repr(e))
        save_json(STATE_FILE, state)
        if MANUAL:
            tg(f"HL scan manual run OK - checked {len(quotes)} of {len(items)} instruments, {checked} rejection checks, no new alerts.")
        return

    alerts.sort(key=lambda a: -max([RANK[h[2]] for h in a[3]] + ([4] if a[4] else [])))
    lines = [f"📊 Week/Month H-L scan  {n:%d-%b %H:%M} IST"]
    cur_lv = shared_levels(today)                    # hl_current's: current week H/L and 4h candles
    po = load_json("state_cur.json", {})              # hl_current's pre-open sentiment for today
    po = (po.get("preopen") or {}).get("sentiment") if po.get("date") == str(today) else None
    h4cache, h4left, short, breaks, flows = state.setdefault("h4", {}), [H4_FETCH_MAX], [], [], []

    def uget(url):
        r = get(url)
        if r is None or r.status_code != 200:
            raise RuntimeError("no response" if r is None else f"HTTP {r.status_code}")
        return r.json()
    for k, lv, ltp, hits, rj in alerts:
        oh = (quotes.get(k) or {}).get("ohlc") or {}
        dh, dl = oh.get("high") or ltp, oh.get("low") or ltp
        tag = ("F&O·" if lv.get("fno") else "") + lv.get("seg", "")
        lines.append(f"\n{lv['sym']} [{tag}]  ₹{fmt(ltp)}")
        vol = (quotes.get(k) or {}).get("volume")
        fl = {"key": k, "sym": lv["sym"], "ltp": ltp, "vol": vol, "pri": 9, "d": 0,
              "rvol": flow.rvol(k, vol, (cur_lv.get(k) or {}).get("av"), n)}
        for name, side, st in hits:
            pri = {"BREAK": 0, "TOUCH": 2, "NEAR": 3}[st]
            if pri < fl["pri"]:
                fl["pri"], fl["d"] = pri, 1 if side == "H" else -1
            lvl = lv[name]
            icon = {"BREAK": "🟢⬆️" if side == "H" else "🔴⬇️", "TOUCH": "🎯", "NEAR": "👀"}[st]
            lines.append(f" {icon} {st} {LEVEL_NAMES[name]} {fmt(lvl)} ({(ltp / lvl - 1) * 100:+.2f}%)")
            if st == "BREAK":
                d = 1 if side == "H" else -1
                info = cur_lv.get(k) or {}
                levels = stops.stop_levels(info.get("lv") or {}, d, {"W": lv["pwl"] if d == 1 else lv["pwh"],
                                                                     "M": lv["pml"] if d == 1 else lv["pmh"]})
                try:
                    h4 = stops.upstox_h4(k, info, n, h4cache, uget, API, h4left)(True)
                except Exception as e:
                    print("4h candle failed:", k, repr(e)[:100]); h4 = None
                got = stops.plan(d, ltp, levels, h4, 1.0)
                if got:
                    (_, sl, t1, t2), cands = got
                    risk = abs(ltp - sl)
                else:
                    cands = None
                    sl = lvl * (1 - d * SL_PCT / 100)
                    risk = d * (ltp - sl)
                    t1, t2 = ltp + d * risk, ltp + 2 * d * risk
                if risk > 0:
                    lines.append(f"    SL {fmt(sl)}" + (f" ({cands[0][0]})" if cands else "")
                                 + f" | T1 {fmt(t1)} | T2 {fmt(t2)}"
                                 + ("".join(f", {fmt(v)} ({nm_})" for nm_, v in cands[1:]).replace(", ", " | alt SL ", 1)
                                    if cands and len(cands) > 1 else ""))
                    breaks.append((fl, d))
                    against = bool(po) and (po == "bullish") != (d == 1)
                    mark = ("⚠️ " if against else "✅ ") if po else ""
                    short.append((risk / ltp * 100, f"{mark}{lv['sym']} {'Long' if d == 1 else 'Short'} ₹{fmt(ltp)} SL {fmt(sl)}"
                                  + (f" ({cands[0][0]})" if cands else ""), against))
                    paper.signal("prev", k, lv["sym"], "long" if side == "H" else "short", ltp, sl, t1, t2,
                                 f"BREAK {LEVEL_NAMES[name]}", "market", dh, dl, lvl, lvl)
        for name, side, start, b, wick in rj:
            lvl = lv[name]
            o_, h_, l_, c_ = b
            if side == "H":
                sl = h_ * (1 + RJ_SL_BUF / 100)
                risk = sl - c_
                t1, t2 = c_ - risk, c_ - 2 * risk
                label, icon = "bearish (short / exit-long)", "🔻"
            else:
                sl = l_ * (1 - RJ_SL_BUF / 100)
                risk = c_ - sl
                t1, t2 = c_ + risk, c_ + 2 * risk
                label, icon = "bullish (long / exit-short)", "🔺"
            if fl["pri"] > 1:
                fl["pri"], fl["d"] = 1, -1 if side == "H" else 1
            lines.append(f" {icon} REJECTION {RJ_TF}m {start // 60:02d}:{start % 60:02d} at {LEVEL_NAMES[name]} "
                         f"{fmt(lvl)} - {label}, wick {wick * 100:.0f}%")
            if risk > 0:
                lines.append(f"    Entry {fmt(c_)} | SL {fmt(sl)} | T1 {fmt(t1)} | T2 {fmt(t2)}")
                # paper fill at the price now (the candle close is already past); the stop and targets
                # stay where the alert puts them, so a fill already past T1 or the stop is not taken
                paper.signal("prev", k, lv["sym"], "short" if side == "H" else "long", ltp, sl, t1, t2,
                             f"REJECTION {LEVEL_NAMES[name]}", "market", dh, dl, lvl, h_ if side == "H" else l_)
        fl["i"] = len(lines); lines.append("")          # volume / delta line, filled in below
        flows.append(fl)
    left = FLOW_FETCH_MAX          # delta / CVD: breaks first, then rejections, touches, near; by volume pace
    for b in sorted(flows, key=lambda b: (b["pri"], -(b["rvol"] or 0))):
        f = {"vol": b["vol"], "rvol": b["rvol"]}
        if left > 0 and b["vol"] and hl_current.time_left() > 30:
            left -= 1
            try:
                f["delta"], f["cvd"] = flow.delta_cvd(flow.upstox_candles(b["key"], uget, API, today), n)
            except Exception as e:
                print("1m candles failed:", b["sym"], repr(e)[:80])
        b["flow"], ln = f, flow.line(f)
        lines[b["i"]] = f"    {ln}" if ln else None
    lines = [x for x in lines if x is not None]
    hot = flow.shortlist([(b["rvol"], f"{b['sym']} {'Long' if d == 1 else 'Short'} ₹{fmt(b['ltp'])}"
                           + (f" Δ{flow.RECENT_MIN}m {flow.signed(b['flow']['delta'])} CVD {flow.signed(b['flow']['cvd'])}"
                              if b["flow"].get("cvd") is not None else ""),
                           flow.confirms(b["flow"], d)) for b, d in breaks])
    if hot:
        lines[1:1] = hot + [""]
    top = stops.shortlist(short)
    if top:
        lines[1:1] = ([f"Pre-open: {'🟢 Bullish' if po == 'bullish' else '🔴 Bearish'}"] if po else []) + top
    outbox = state.setdefault("outbox", [])          # undelivered messages are retried next scan
    try:
        hl_current.send("\n".join(lines), outbox)
    except Exception as e:
        print("send failed:", repr(e))
    save_json(STATE_FILE, state)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if mode == "levels":
        levels_mode()
    else:
        scan_mode()
