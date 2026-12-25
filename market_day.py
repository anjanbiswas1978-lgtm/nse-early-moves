"""Has a segment actually traded today? Guards the HL scanners against exchange holidays.

On a weekday holiday Upstox quotes still return the previous session's OHLC, so price checks
against levels re-fire yesterday's alerts. Instead of keeping a holiday calendar, we check whether
a liquid reference instrument has any 1-minute candle dated today:
  EQ  (NSE / BSE cash, indices): Reliance, Nifty 50, Nifty Bank
  MCX: the caller's MCX futures keys (first few)
This also handles MCX evening-only sessions on equity holidays, special sessions, and the first
minute after the open, before anything has traded.

A "traded" answer is cached for the day in a temp file shared by hl_scanner.py and hl_current.py;
a "not traded" answer is re-checked after RECHECK_SEC, so a late open is picked up."""
import datetime as dt
import json
import os
import tempfile
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

import upstox_rl

API = "https://api.upstox.com/v2"
IST = ZoneInfo("Asia/Kolkata")
EQ_REFS = ["NSE_EQ|INE002A01018", "NSE_INDEX|Nifty 50", "NSE_INDEX|Nifty Bank"]   # Reliance first: a stock has a last-trade time from the first tick
RECHECK_SEC = 240
CACHE = os.environ.get("MARKET_DAY_FILE") or os.path.join(tempfile.gettempdir(), "market_day.json")


def _load():
    try:
        with open(CACHE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save(data):
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, CACHE)


def _traded_by_quote(key, today):
    """True if the quote's last trade is from today (works from the first tick, when no 1-minute
    candle exists yet); None if unknown. On a holiday the last trade is from the previous session."""
    upstox_rl.acquire()
    try:
        r = requests.get(f"{API}/market-quote/quotes", params={"instrument_key": key},
                         headers={"Accept": "application/json",
                                  "Authorization": f"Bearer {os.environ.get('UPSTOX_TOKEN', '')}"},
                         timeout=20)
        if r.status_code == 429:
            upstox_rl.cooldown(8)
        if r.status_code != 200:
            return None
        for v in (r.json().get("data") or {}).values():
            t = float(v.get("last_trade_time") or 0)
            if t:
                return True if _ist_date(t / 1000 if t > 1e11 else t) == str(today) else None
    except (requests.RequestException, ValueError, TypeError):
        return None
    return None


def _ist_date(epoch):
    return str(dt.datetime.fromtimestamp(epoch, IST).date())


def _has_candle_today(key, today):
    """True / False, or None if the answer is unknown (network or API error)."""
    if _traded_by_quote(key, today):                # first seconds after the open: no candle yet
        return True
    upstox_rl.acquire()
    try:
        r = requests.get(f"{API}/historical-candle/intraday/{quote(key, safe='')}/1minute",
                         headers={"Accept": "application/json",
                                  "Authorization": f"Bearer {os.environ.get('UPSTOX_TOKEN', '')}"},
                         timeout=20)
    except requests.RequestException:
        return None
    if r.status_code == 429:
        upstox_rl.cooldown(8)
        return None
    if r.status_code != 200:
        return None
    try:
        candles = (r.json().get("data") or {}).get("candles") or []
    except ValueError:
        return None
    return any(str(c[0])[:10] == str(today) for c in candles)


MCX_LIQUID = ("CRUDEOIL", "GOLD", "SILVER", "NATURALGAS")


def mcx_refs(pairs):
    """pairs: [(instrument_key, name)] of MCX futures -> keys, most liquid commodities first."""
    rank = lambda p: next((i for i, s in enumerate(MCX_LIQUID) if str(p[1]).upper().startswith(s)), 99)
    return [k for k, _ in sorted(pairs, key=rank)][:3]


def traded_today(segment, now, ref_keys=None):
    """segment: "EQ" or "MCX". ref_keys: instruments to check (required for MCX).
    Unknown (API errors on every reference) counts as traded, so an outage of this check never
    silences the scanners; a clear "no candles today" counts as closed."""
    today = str(now.date())
    refs = list(EQ_REFS if ref_keys is None else ref_keys)[:3]
    if not refs:
        return True
    data = _load()
    if data.get("date") != today:
        data = {"date": today}
    seg = data.get(segment) or {}
    if seg.get("traded"):
        return True
    if time.time() - seg.get("checked", 0) < RECHECK_SEC:
        return False
    answers = []
    for k in refs:                                  # stop at the first reference that traded
        answers.append(_has_candle_today(k, now.date()))
        if answers[-1] is True:
            break
    if any(a is True for a in answers):
        traded = True
    elif any(a is False for a in answers):
        traded = False
    else:
        print(f"market_day: could not check {segment}, assuming open", flush=True)
        return True
    data[segment] = {"traded": traded, "checked": time.time()}
    _save(data)
    if not traded:
        print(f"market_day: no {segment} trades yet today ({now:%H:%M} IST) - holiday or not open yet", flush=True)
    return traded
