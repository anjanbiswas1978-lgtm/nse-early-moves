"""Second-stage risk manager for the paper trader: every trade signal from the HL scanners is reviewed
against strict rules, and only an APPROVE opens a trade in the separate "risk-approved" paper book.
Default decision is REJECT: any failed rule, and any data needed for a rule that cannot be fetched,
rejects the trade. Telegram alerts are not changed by this.

Rules (numbers are env-configurable, see the constants below):
 R1 circuit breaker  >= 3 approved trades today, >= 2 losses in a row today, or today's loss
                     >= 2% of capital; an open approved trade in the same sector or correlated
                     group (all indices are one group, all crypto is one group, MCX by commodity
                     group, stocks by Nifty 500 industry)
 R2 liquidity        BSE stocks (SENSEX / BANKEX indices allowed); NSE stocks outside Nifty 500
                     and outside F&O; stocks priced < 100; average daily turnover < 10 cr (20 days;
                     crypto: 24 h turnover); bid-ask spread > 0.15%; 09:15-09:30 and 12:30-13:45
                     IST (Indian markets only)
 R3 confirmation     5-min volume < 1.5x the 20-candle average (indices: their nearest future);
                     estimated CVD against the trade (no tick data: from candles, buying vs selling
                     volume by where each candle closes in its range); price on the wrong side of
                     the previous week's or month's pivot; and on the wrong side of both the
                     previous quarter's and previous year's pivots
 R4 event risk       (F&O stocks, indices) an opposing open-interest wall within 0.4% of the entry
                     (a strike with >= half the largest OI on its side of the nearest-expiry
                     chain); India VIX up > 8% today without volume >= 2x and CVD in the trade's
                     direction; an event in events.csv within 60 minutes
 R5 risk / reward    stop just beyond the structural invalidation (the level, or the rejection
                     wick) by 0.1 daily ATR; target at the next structural level (week / month /
                     quarter / year highs and lows); net R:R after costs < 2.2; quantity so the
                     loss at the stop, costs included, is <= 1% of capital (reject if 1 share /
                     lot is already more), and the position value is at most 1x capital for cash
                     stocks, 5x for index futures and MCX, 3x for crypto (a tight stop is sized
                     down to that, not up to 1% risk)
Swing profile (review(..., profile="swing")): the same signals, reviewed for a multi-day hold.
Differences: BSE stocks and stocks outside Nifty 500 / F&O are allowed (the liquidity rules still
apply); only 09:15-09:30 is a no-trade window; volume = today's volume against the 20-day average,
in proportion to the session elapsed; events within 24 h reject; stop 0.25 daily ATR beyond the
invalidation; net R:R >= 3.0 after delivery / overnight costs; at most 5 open swing trades.
The review of each signal is written, in the reviewer's JSON format, to risk_decisions.jsonl."""
import csv, io, json, math, os, shutil, time, datetime as dt
from urllib.parse import quote
from zoneinfo import ZoneInfo
import requests

IST, UTC = ZoneInfo("Asia/Kolkata"), dt.timezone.utc
CAPITAL = float(os.getenv("RISK_CAPITAL", "1000000"))
RISK_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.0"))
DAILY_LOSS_PCT = float(os.getenv("RISK_DAILY_LOSS_PCT", "2.0"))
MAX_TRADES = int(os.getenv("RISK_MAX_TRADES", "3"))
MAX_CONSEC_LOSSES = int(os.getenv("RISK_MAX_CONSEC_LOSSES", "2"))
MIN_PRICE = float(os.getenv("RISK_MIN_PRICE", "100"))
MIN_TURNOVER_CR = float(os.getenv("RISK_MIN_TURNOVER_CR", "10"))
MAX_SPREAD_PCT = float(os.getenv("RISK_MAX_SPREAD_PCT", "0.15"))
VOL_MULT = float(os.getenv("RISK_VOL_MULT", "1.5"))
OI_WALL_PCT = float(os.getenv("RISK_OI_WALL_PCT", "0.4"))
VIX_SPIKE_PCT = float(os.getenv("RISK_VIX_SPIKE_PCT", "8"))
EVENT_MIN = int(os.getenv("RISK_EVENT_MIN", "60"))
MIN_RR = float(os.getenv("RISK_MIN_RR", "2.2"))
USDINR = float(os.getenv("RISK_USDINR", "88"))
STOP_BUF_ATR = 0.1
# position value cap, x capital: what the account can actually carry (cash 1x; futures / MCX / crypto on margin)
MAX_NOTIONAL_X = {"EQ": float(os.getenv("RISK_MAX_NOTIONAL_EQ", "1")), "FUT": float(os.getenv("RISK_MAX_NOTIONAL_FUT", "5")),
                  "MCX": float(os.getenv("RISK_MAX_NOTIONAL_MCX", "5")), "CRYPTO": float(os.getenv("RISK_MAX_NOTIONAL_CRYPTO", "3"))}
# round-trip costs as % of the entry: brokerage, STT / fees, exchange charges, GST, stamp duty, slippage
COST_PCT = {"EQ": float(os.getenv("RISK_COST_EQ", "0.12")), "FUT": float(os.getenv("RISK_COST_FUT", "0.06")),
            "MCX": float(os.getenv("RISK_COST_MCX", "0.06")), "CRYPTO": float(os.getenv("RISK_COST_CRYPTO", "0.12"))}
NOISE = (((9, 15), (9, 30)), ((12, 30), (13, 45)))
REF, DECISIONS, EVENTS = "risk_ref.json", "risk_decisions.jsonl", "events.csv"
REF_VERSION = 2              # bump when ref_data's contents change, to rebuild a copy made today
PROFILES = {
    "intraday": {"min_rr": MIN_RR, "stop_buf_atr": STOP_BUF_ATR, "cost": COST_PCT, "noise": NOISE,
                 "universe": True, "volume": "5m", "event_min": EVENT_MIN, "max_open": None},
    "swing": {"min_rr": float(os.getenv("SWING_MIN_RR", "3.0")),
              "stop_buf_atr": float(os.getenv("SWING_STOP_BUF_ATR", "0.25")),
              # round trip incl. slippage: cash delivery (STT 0.1% each side), futures, MCX, crypto (+ funding)
              "cost": {"EQ": float(os.getenv("SWING_COST_EQ", "0.25")), "FUT": float(os.getenv("SWING_COST_FUT", "0.06")),
                       "MCX": float(os.getenv("SWING_COST_MCX", "0.06")), "CRYPTO": float(os.getenv("SWING_COST_CRYPTO", "0.2"))},
              "noise": (((9, 15), (9, 30)),), "universe": False, "volume": "day",
              "event_min": int(os.getenv("SWING_EVENT_MIN", str(24 * 60))),
              "max_open": int(os.getenv("SWING_MAX_OPEN", "5"))},
}
SESSION_MIN = {"EQ": 375, "BSE": 375, "INDEX": 375, "MCX": 870, "CRYPTO": 1440}
UP = "https://api.upstox.com/v2"
VIX_KEY = "NSE_INDEX|India VIX"
MCX_GROUPS = {"BULLION": ("GOLD", "SILVER"), "ENERGY": ("CRUDE", "NATURALGAS", "NATGAS"),
              "BASE METALS": ("COPPER", "ZINC", "ALUMINI", "LEAD", "NICKEL")}
NIFTY500_URLS = ["https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
                 "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"]


def segment(key):
    if key.startswith(("DELTA:", "CDCX:")):
        return "CRYPTO"
    if key.startswith("MCX"):
        return "MCX"
    if "_INDEX|" in key:
        return "INDEX"
    if key.startswith("BSE_EQ"):
        return "BSE"
    return "EQ"


def isin(key):
    return key.split("|", 1)[1] if "|" in key else ""


def group(key, name, ref):
    """Correlation group for the one-trade-per-sector rule."""
    seg = segment(key)
    if seg in ("INDEX", "CRYPTO"):
        return seg
    if seg == "MCX":
        u = name.upper()
        return next((g for g, roots in MCX_GROUPS.items() if any(r in u for r in roots)), "MCX " + u.split()[0])
    return (ref.get("sector") or {}).get(isin(key)) or "STOCK " + key


# ---------------- reference data (once a day) ----------------
def fetch_nifty500():
    for url in NIFTY500_URLS:
        try:
            r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*"})
            r.raise_for_status()
            rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
            m = {x["ISIN Code"].strip(): x["Industry"].strip() for x in rows if x.get("ISIN Code")}
            if len(m) >= 400:
                return m
            print("risk: Nifty 500 list too short from", url)
        except Exception as e:
            print("risk: Nifty 500 list failed from", url, repr(e))
    return {}


def ref_data(today):
    """F&O underlyings, nearest futures and lot sizes, MCX lot sizes, Nifty 500 industries.
    Kept from the last good fetch if a source fails."""
    try:
        old = json.load(open(REF))
    except Exception:
        old = {}
    if old.get("date") == str(today) and old.get("version") == REF_VERSION:
        return old
    new = dict(old, date=str(today), version=REF_VERSION)
    try:
        import hl_current
        now_ms = time.time() * 1000
        fno, fut, lots = set(), {}, {}
        for ex in ("NSE", "BSE"):
            for i in hl_current.load(ex):
                if (i.get("segment") == f"{ex}_FO" and i.get("instrument_type") == "FUT"
                        and i.get("underlying_key") and (i.get("expiry") or 0) >= now_ms):
                    u = i["underlying_key"]; fno.add(u)
                    if u not in fut or i["expiry"] < fut[u]["expiry"]:
                        fut[u] = {"key": i["instrument_key"], "expiry": i["expiry"], "lot": i.get("lot_size") or 1}
        for i in hl_current.load("MCX"):
            if i.get("segment") == "MCX_FO" and i.get("instrument_type") == "FUT":
                # Units per lot. Upstox gives most MCX futures lot_size == qty_multiplier, both already
                # the lot in units (NATURALGAS 1250 and 1250, COPPER 2500 and 2500): multiplying them
                # made one lot 1250x too big. Only a multiplier that differs scales the lot.
                ls, qm = i.get("lot_size") or 1, i.get("qty_multiplier") or 1
                lots[i["instrument_key"]] = ls if ls == qm else ls * qm
        new.update(fno=sorted(fno), fut={u: {"key": v["key"], "lot": v["lot"]} for u, v in fut.items()}, mcx_lots=lots)
    except Exception as e:
        print("risk: instrument reference data failed, keeping the last copy:", repr(e))
    if not new.get("sector") or new.get("sector_date", "") < str(today - dt.timedelta(days=7)):
        s = fetch_nifty500()
        if s:
            new["sector"], new["sector_date"] = s, str(today)
    with open(REF + ".tmp", "w") as f:
        json.dump(new, f)
    os.replace(REF + ".tmp", REF)
    return new


def load_events():
    """events.csv: time_ist (YYYY-MM-DD HH:MM), scope (ALL, NSE, MCX, CRYPTO, or an instrument
    name as the alerts show it), description. Lines starting with # are ignored."""
    out = []
    try:
        for row in csv.reader(open(EVENTS)):
            if not row or row[0].strip().startswith("#") or row[0].strip() == "time_ist" or len(row) < 2:
                continue
            t = dt.datetime.strptime(row[0].strip(), "%Y-%m-%d %H:%M").replace(tzinfo=IST).timestamp()
            out.append((t, row[1].strip().upper(), (row[2] if len(row) > 2 else "").strip()))
    except FileNotFoundError:
        pass
    except Exception as e:
        print("risk: events.csv unreadable:", repr(e))
    return out


# ---------------- market data ----------------
def uget(path, **params):
    import hl_current
    return hl_current.uget(UP + path, params=params or None)


_QUOTES = {}                  # instrument key -> (fetch time, full quote), filled by prefetch_quotes
QUOTE_MAX_AGE = 60


def full_quotes(keys):
    """Full quotes (depth, volume, last price); one call per 100 keys. Quotes prefetched less than
    QUOTE_MAX_AGE seconds ago are reused."""
    now = time.time()
    keys = [k for k in dict.fromkeys(keys) if k]
    out = {k: _QUOTES[k][1] for k in keys if k in _QUOTES and now - _QUOTES[k][0] < QUOTE_MAX_AGE}
    todo = [k for k in keys if k not in out]
    for n in range(0, len(todo), 100):
        d = uget("/market-quote/quotes", instrument_key=",".join(todo[n:n + 100]))
        for v in (d.get("data") or {}).values():
            out[v.get("instrument_token")] = v
    return out


def prefetch_quotes(keys):
    """Quotes for a whole cycle's signals in a few calls, so the spread rule runs without a per-signal
    fetch and market_data reuses them."""
    now = time.time()
    for k, v in full_quotes(keys).items():
        _QUOTES[k] = (now, v)


def quote_spread(q):
    """Bid-ask spread in % of the mid price from a full quote, or None without both sides."""
    dep = (q or {}).get("depth") or {}
    bid = ((dep.get("buy") or [{}])[0]).get("price") or 0
    ask = ((dep.get("sell") or [{}])[0]).get("price") or 0
    if bid <= 0 or ask <= 0 or ask < bid:
        return None
    return (ask - bid) / ((ask + bid) / 2) * 100


CACHE_DIR = "risk_cache"      # daily candles per instrument for today (not committed); a new day starts empty


def _cache_path(key, today):
    return os.path.join(CACHE_DIR, str(today), key.replace("|", "_").replace(":", "_") + ".json")


def up_daily(key, today):
    """Daily candles before today. They do not change during the day, so each instrument is fetched
    once a day and kept in CACHE_DIR: repeat signals and the opening rush then need fewer API calls."""
    path = _cache_path(key, today)
    try:
        return [(dt.date.fromisoformat(r[0]),) + tuple(r[1:]) for r in json.load(open(path))]
    except (OSError, ValueError):
        pass
    frm = dt.date(today.year - 1, 1, 1)
    c = uget(f"/historical-candle/{quote(key, safe='')}/day/{today}/{frm}")["data"]["candles"]
    rows = [(dt.date.fromisoformat(x[0][:10]), x[1], x[2], x[3], x[4], x[5] or 0) for x in c]
    rows = sorted(r for r in rows if r[0] < today)
    try:
        if not os.path.isdir(os.path.dirname(path)):
            for old in os.listdir(CACHE_DIR) if os.path.isdir(CACHE_DIR) else []:
                shutil.rmtree(os.path.join(CACHE_DIR, old), ignore_errors=True)
            os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump([[r[0].isoformat()] + list(r[1:]) for r in rows], f)
        os.replace(path + ".tmp", path)
    except OSError as e:
        print("risk: daily cache write failed", key, repr(e))
    return rows


def turnover_cr(daily):
    """Average daily turnover of the last 20 sessions, in crore."""
    last20 = daily[-20:]
    return sum(r[4] * r[5] for r in last20) / len(last20) / 1e7 if last20 else 0


def cached_turnover(key, today):
    """Turnover from today's cached daily candles, or None if this instrument was not fetched yet today."""
    try:
        rows = json.load(open(_cache_path(key, today)))
    except (OSError, ValueError):
        return None
    return turnover_cr([tuple(r) for r in rows])


def priority(key, ref):
    """Review order inside a cycle: liquid instruments first (indices, MCX, crypto, F&O and Nifty 500
    stocks), then other NSE/BSE stocks, which mostly fail the turnover rule."""
    seg = segment(key)
    if seg in ("EQ", "BSE") and key not in set(ref.get("fno") or []) and isin(key) not in (ref.get("sector") or {}):
        return 1
    return 0


def up_5min(key, today):
    """5-minute candles: the previous trading day's and today's, built from 1-minute data."""
    k = quote(key, safe="")
    today_c = uget(f"/historical-candle/intraday/{k}/1minute")["data"]["candles"]
    prev = uget(f"/historical-candle/{k}/1minute/{today - dt.timedelta(days=1)}/{today - dt.timedelta(days=7)}")["data"]["candles"]
    if prev:
        last_day = max(x[0][:10] for x in prev)
        prev = [x for x in prev if x[0][:10] == last_day]
    return to_5min((dt.datetime.fromisoformat(x[0]).timestamp(), x[1], x[2], x[3], x[4], x[5] or 0)
                   for x in prev + today_c)         # the API returns newest first


def to_5min(rows):
    """5-minute candles from (time, open, high, low, close, volume) 1-minute rows."""
    out = []
    for t, o, h, l, c, v in sorted(rows):
        s = int(t // 300 * 300)
        if out and out[-1][0] == s:
            b = out[-1]
            out[-1] = (s, b[1], max(b[2], h), min(b[3], l), c, b[5] + v)
        else:
            out.append((s, o, h, l, c, v))
    return out


def crypto_data(key):
    import hl_current
    now = int(time.time())
    day_vol = None
    if key.startswith("DELTA:"):
        sym = key[6:]
        t = requests.get(f"{hl_current.DELTA}/v2/tickers/{sym}", timeout=20).json()["result"]
        q = t.get("quotes") or {}
        bid, ask = float(q.get("best_bid") or 0), float(q.get("best_ask") or 0)
        turnover_usd = float(t.get("turnover_usd") or 0)
        cd = lambda res, start: requests.get(f"{hl_current.DELTA}/v2/history/candles", timeout=20, params={
            "symbol": sym, "resolution": res, "start": start, "end": now}).json()["result"]
        conv = lambda r, div: (int(r["time"]) // div, float(r["open"]), float(r["high"]), float(r["low"]),
                               float(r["close"]), float(r.get("volume") or 0))
        daily = [conv(r, 1) for r in cd("1d", now - 800 * 86400)]
        m5 = [conv(r, 1) for r in cd("5m", now - 30 * 3600)]
    else:
        pair = key[5:]
        bid = ask = 0.0
        for url in (f"{hl_current.CDCX_PUB}/market_data/v3/orderbook/{pair}-futures/10",
                    f"{hl_current.CDCX_PUB}/market_data/orderbook?pair={pair}"):
            try:
                ob = requests.get(url, timeout=20).json()
                bids = [float(p) for p in (ob.get("bids") or {})]; asks = [float(p) for p in (ob.get("asks") or {})]
                if bids and asks:
                    bid, ask = max(bids), min(asks); break
            except Exception as e:
                print("risk: CoinDCX order book failed", url, repr(e))
        def cd(iv, n):
            # CoinDCX answers a request it will not serve with an error object, not a list; try
            # smaller limits (hl_current's 80 daily candles are known to work) before giving up.
            body = None
            for lim in dict.fromkeys((n, 500, 80)):
                if lim > n:
                    continue
                body = requests.get(f"{hl_current.CDCX_PUB}/market_data/candles", timeout=20,
                                    params={"pair": pair, "interval": iv, "limit": lim}).json()
                if isinstance(body, list) and body:
                    if lim != n:
                        print(f"risk: CoinDCX {pair} {iv} candles served with limit {lim} (not {n})")
                    return body
            raise ValueError(f"CoinDCX {iv} candles: {str(body)[:120]}")
        conv = lambda r: (int(r["time"]) // 1000, float(r["open"]), float(r["high"]), float(r["low"]),
                          float(r["close"]), float(r.get("volume") or 0))
        raw_daily = [conv(r) for r in cd("1d", 800)]
        # CoinDCX futures refuse 5m candles (422 BFF-SO-004); 1m works, so build 5m from up to
        # 1000 one-minute candles (about 16 hours).
        m5 = to_5min(conv(r) for r in cd("1m", 1000))
        today0 = dt.datetime.combine(dt.datetime.now(UTC).date(), dt.time(), UTC).timestamp()
        day_vol = sum(r[5] for r in raw_daily if r[0] >= today0)   # today's daily candle, not the 16 h window
        daily = raw_daily
        turnover_usd = None
    today = dt.datetime.now(UTC).date()
    daily = sorted((dt.datetime.fromtimestamp(r[0], UTC).date(),) + r[1:] for r in daily)
    daily = [r for r in daily if r[0] < today]
    if turnover_usd is None:                         # CoinDCX: 20-day average of volume x close
        last = daily[-20:]
        turnover_usd = sum(r[4] * r[5] for r in last) / len(last) if last else 0
    start = dt.datetime.combine(today, dt.time(), UTC).timestamp()
    day_volume = day_vol or sum(r[5] for r in m5 if r[0] >= start)
    return {"bid": bid, "ask": ask, "turnover_cr": turnover_usd * USDINR / 1e7, "daily": daily,
            "m5": sorted(m5), "session_start": start, "day_volume": day_volume}


def option_wall(key, entry, d):
    """Strike with an opposing OI wall within OI_WALL_PCT of the entry, or None."""
    con = uget("/option/contract", instrument_key=key).get("data") or []
    today = dt.datetime.now(IST).date().isoformat()
    exp = sorted({c.get("expiry") for c in con if c.get("expiry") and c["expiry"] >= today})
    if not exp:
        raise ValueError("no option expiry")
    chain = uget("/option/chain", instrument_key=key, expiry_date=exp[0]).get("data") or []
    side = "call_options" if d == 1 else "put_options"
    ois = [((r.get(side) or {}).get("market_data") or {}).get("oi") or 0 for r in chain]
    if not ois or max(ois) <= 0:
        raise ValueError("empty option chain")
    lo, hi = (entry, entry * (1 + OI_WALL_PCT / 100)) if d == 1 else (entry * (1 - OI_WALL_PCT / 100), entry)
    for r, oi in zip(chain, ois):
        s = r.get("strike_price") or 0
        if lo < s <= hi if d == 1 else lo <= s < hi:
            if oi >= 0.5 * max(ois):
                return s
    return None


# ---------------- calculations ----------------
def period_rows(daily, start, end):
    return [r for r in daily if start <= r[0] < end]


def pivots_and_levels(daily, today):
    """Previous week / month / quarter / year pivots (H+L+C)/3, and structural highs/lows."""
    wk = today - dt.timedelta(days=today.weekday())
    mo = today.replace(day=1)
    qt = today.replace(month=(today.month - 1) // 3 * 3 + 1, day=1)
    yr = today.replace(month=1, day=1)
    prev_mo = (mo - dt.timedelta(days=1)).replace(day=1)
    prev_qt_end = qt; prev_qt = (qt - dt.timedelta(days=1)).replace(day=1)
    prev_qt = prev_qt.replace(month=(prev_qt.month - 1) // 3 * 3 + 1)
    spans = {"W": (wk - dt.timedelta(days=7), wk), "M": (prev_mo, mo), "Q": (prev_qt, prev_qt_end),
             "Y": (yr.replace(year=yr.year - 1), yr)}
    piv, lv = {}, {}
    for tag, (a, b) in spans.items():
        rs = period_rows(daily, a, b)
        if rs:
            h, l, c = max(r[2] for r in rs), min(r[3] for r in rs), rs[-1][4]
            piv[tag] = (h + l + c) / 3
            lv[f"Prev {tag} High"], lv[f"Prev {tag} Low"] = h, l
    for tag, a in (("Week", wk), ("Month", mo), ("Quarter", qt), ("Year", yr)):
        rs = period_rows(daily, a, today)
        if rs:
            lv[f"{tag} High"], lv[f"{tag} Low"] = max(r[2] for r in rs), min(r[3] for r in rs)
    return piv, lv


def atr(daily, n=14):
    tr = [max(r[2] - r[3], abs(r[2] - p[4]), abs(r[3] - p[4])) for p, r in zip(daily, daily[1:])][-n:]
    return sum(tr) / len(tr) if tr else 0


def volume_ratio(m5, now):
    """Volume of the breakout candle (the last completed 5-min candle, or the forming one scaled to a
    full candle, whichever is larger) over the average of the 20 candles before it."""
    if len(m5) < 7:
        return None
    cur = m5[-1]
    forming = cur[0] + 300 > now
    done = m5[:-1] if forming else m5
    last = done[-1]
    base = done[-21:-1]
    avg = sum(r[5] for r in base) / len(base) if base else 0
    if avg <= 0:
        return None
    v = last[5]
    elapsed = now - cur[0]
    if forming and elapsed >= 150:                   # a forming candle counts once half of it is done,
        v = max(v, cur[5] * 300 / elapsed)           # at its pace so far (scaled at most 2x)
    return v / avg


def cvd_estimate(m5, session_start):
    """Buying minus selling volume, each candle's volume split by where it closed in its range."""
    tot = 0.0
    for r in m5:
        if r[0] >= session_start and r[2] > r[3]:
            tot += r[5] * ((r[4] - r[3]) - (r[2] - r[4])) / (r[2] - r[3])
    return tot


# ---------------- the review ----------------
def day_volume_ratio(md, seg, now):
    """Today's volume so far against the 20-day average daily volume, in proportion to the part of
    the session that has passed (counted as at least a fifth, so an early hour is not scaled > 5x)."""
    vols = [r[5] for r in (md.get("vol_daily") or md["daily"])[-20:] if r[5]]
    if len(vols) < 10 or not md.get("day_volume"):
        return None
    frac = min(1.0, max(0.2, (now - md["session_start"]) / 60 / SESSION_MIN[seg]))
    return md["day_volume"] / (sum(vols) / len(vols) * frac)


def review(s, state, ref, events, now, gather=None, profile="intraday"):
    """Returns (decision dict in the reviewer's JSON format, plan for the paper book or None)."""
    P = PROFILES[profile]
    key, name, d = s["key"], s["name"], 1 if s["side"] == "long" else -1
    seg = segment(key)
    fails, facts = [], {}
    t = dt.datetime.fromtimestamp(now, IST)
    max_risk = CAPITAL * RISK_PCT / 100

    # R1 circuit breaker (approved book, today IST)
    if state["taken"] >= MAX_TRADES:
        fails.append(f"R1 trades_taken_today {state['taken']} >= {MAX_TRADES}")
    if state["consec_losses"] >= MAX_CONSEC_LOSSES:
        fails.append(f"R1 consecutive_losses_today {state['consec_losses']} >= {MAX_CONSEC_LOSSES}")
    if state["pnl_inr"] <= -CAPITAL * DAILY_LOSS_PCT / 100:
        fails.append(f"R1 daily_pnl {state['pnl_inr']:,.0f} <= -{CAPITAL * DAILY_LOSS_PCT / 100:,.0f}")
    g = group(key, name, ref)
    clash = [p["name"] for p in state["open"] if group(p["key"], p["name"], ref) == g]
    if clash:
        fails.append(f"R1 open trade in the same sector/correlated group ({g}: {clash[0]})")
    if P["max_open"] is not None and len(state["open"]) >= P["max_open"]:
        fails.append(f"R1 open {profile} trades {len(state['open'])} >= {P['max_open']}")
    # R2 instrument quality (static)
    if seg == "BSE" and P["universe"]:
        fails.append("R2 BSE stock")
    if P["universe"] and seg == "EQ" and key not in set(ref.get("fno") or []) and isin(key) not in (ref.get("sector") or {}):
        fails.append("R2 outside Nifty 500 and NSE F&O" + ("" if ref.get("sector") else " (Nifty 500 list unavailable)"))
    if seg in ("EQ", "BSE") and s["entry"] < MIN_PRICE:
        fails.append(f"R2 price {s['entry']:.2f} < {MIN_PRICE:g}")
    if seg != "CRYPTO" and any(a <= (t.hour, t.minute) < b for a, b in P["noise"]):
        wins = ", ".join(f"{a[0]:02d}:{a[1]:02d}-{b[0]:02d}:{b[1]:02d}" for a, b in P["noise"])
        fails.append(f"R2 time {t:%H:%M} in a no-trade window ({wins})")
    # R4 scheduled events
    for et, scope, desc in events:
        hit = scope in ("ALL", name.upper()) or (scope == "NSE" and seg in ("EQ", "INDEX")) or scope == seg
        if hit and -3600 <= et - now <= P["event_min"] * 60:   # an hour after, up to the window ahead
            span = f"{P['event_min'] // 60} h" if P["event_min"] >= 120 else f"{P['event_min']} min"
            fails.append(f"R4 event within {span}: {desc or scope}")
            break
    if seg in ("EQ", "BSE"):                         # known without a per-signal API call
        tc = cached_turnover(key, t.date())
        if tc is not None and tc < MIN_TURNOVER_CR:
            fails.append(f"R2 avg_daily_turnover {tc:.1f} cr < {MIN_TURNOVER_CR:g} cr")
        pq = _QUOTES.get(key)
        sp = quote_spread(pq[1]) if pq and time.time() - pq[0] < QUOTE_MAX_AGE else None
        if sp is not None and sp > MAX_SPREAD_PCT:
            fails.append(f"R2 bid_ask_spread {sp:.2f}% > {MAX_SPREAD_PCT}%")
    if fails:
        return decide(s, fails, None, facts, "static checks failed; market data not fetched")

    try:
        md = (gather or market_data)(s, seg, ref, now)
    except Exception as e:
        return decide(s, [f"R0 market data unavailable ({type(e).__name__}: {str(e)[:80]})"], None, facts, "")
    last, daily = md["last"], md["daily"]
    a = atr(daily)
    if a <= 0 or not last:
        return decide(s, ["R0 not enough price history"], None, facts, "")

    # R2 liquidity (data)
    if md.get("turnover_cr") is not None and md["turnover_cr"] < MIN_TURNOVER_CR:
        fails.append(f"R2 avg_daily_turnover {md['turnover_cr']:.1f} cr < {MIN_TURNOVER_CR:g} cr")
    bid, ask = md.get("bid") or 0, md.get("ask") or 0
    if bid <= 0 or ask <= 0 or ask < bid:
        fails.append("R2 no bid/ask to measure the spread")
    else:
        sp = (ask - bid) / ((ask + bid) / 2) * 100; facts["spread_pct"] = round(sp, 3)
        if sp > MAX_SPREAD_PCT:
            fails.append(f"R2 bid_ask_spread {sp:.2f}% > {MAX_SPREAD_PCT}%")
    # R3 order flow and structure
    if P["volume"] == "day":
        vr = day_volume_ratio(md, seg, now); what = "today's volume", "20-day average (time-adjusted)"
    else:
        vr = volume_ratio(md["m5"], now); what = "breakout volume", "20-candle average"
    facts["volume_ratio"] = round(vr, 2) if vr else None
    if vr is None:
        fails.append(f"R3 not enough volume history for {what[0]}")
    elif vr < VOL_MULT:
        fails.append(f"R3 {what[0]} {vr:.2f}x < {VOL_MULT}x the {what[1]}")
    cvd = cvd_estimate(md["m5"], md["session_start"]); facts["cvd_estimate"] = round(cvd)
    if d * cvd < 0:
        fails.append(f"R3 price-CVD divergence (estimated CVD {'negative' if d == 1 else 'positive'} on a {s['side']})")
    piv, lv = pivots_and_levels(daily, t.date() if seg != "CRYPTO" else dt.datetime.fromtimestamp(now, UTC).date())
    for tag, nm in (("W", "weekly"), ("M", "monthly")):
        if tag not in piv:
            fails.append(f"R3 no {nm} pivot (history)")
        elif d * (last - piv[tag]) < 0:
            fails.append(f"R3 against the {nm} pivot {piv[tag]:.6g}")
    hq = [tag for tag in ("Q", "Y") if tag in piv]
    if not hq:
        fails.append("R3 no quarterly/yearly pivot (history)")
    elif not any(d * (last - piv[tag]) > 0 for tag in hq):
        fails.append("R3 no alignment with the quarterly or yearly pivot")
    # R4 option chain and VIX (F&O stocks and indices)
    if md.get("oi_wall") is not None:
        fails.append(f"R4 opposing OI wall at strike {md['oi_wall']:g} within {OI_WALL_PCT}% of entry")
    if md.get("oi_error"):
        fails.append(f"R4 option chain unavailable ({md['oi_error']})")
    vix = md.get("vix_change_pct")
    if vix is not None:
        facts["vix_change_pct"] = round(vix, 2)
        if vix > VIX_SPIKE_PCT and not (vr and vr >= 2 and d * cvd > 0):
            fails.append(f"R4 India VIX +{vix:.1f}% today without directional volume confirmation")
    # R5 structural stop, target, net R:R, size
    entry = s["entry"]
    buf = P["stop_buf_atr"] * a
    inval = s.get("inval") if s.get("inval") is not None else s["sl"]
    sl = inval - d * buf
    cost_key = {"EQ": "EQ", "BSE": "EQ", "INDEX": "FUT", "MCX": "MCX", "CRYPTO": "CRYPTO"}[seg]
    cost = entry * P["cost"][cost_key] / 100
    plan = None
    if d * (entry - sl) <= 0:
        fails.append(f"R5 entry {entry:.6g} already beyond the structural stop {sl:.6g}")
    else:
        tg = sorted(((v, k) for k, v in lv.items() if d * (v - entry) > 0.1 * a), key=lambda x: d * (x[0] - entry))
        if not tg:
            fails.append("R5 no structural target beyond the entry")
        else:
            target, tname = tg[0]
            rr = (abs(target - entry) - cost) / (abs(entry - sl) + cost)
            facts.update(target_level=tname, net_rr=round(rr, 2))
            if rr < P["min_rr"]:
                fails.append(f"R5 net_risk_reward {rr:.2f} < {P['min_rr']} (target {tname} {target:.6g})")
            unit, fx = 1.0, 1.0
            if seg == "INDEX":
                unit = (ref.get("fut") or {}).get(key, {}).get("lot")
            elif seg == "MCX":
                unit = (ref.get("mcx_lots") or {}).get(key)
            elif seg == "CRYPTO":
                fx = USDINR
            if not unit:
                fails.append("R5 lot size unknown")
            else:
                loss1 = (abs(entry - sl) + cost) * unit * fx       # loss at the stop for 1 share / lot / coin
                value1 = entry * unit * fx                         # position value of 1 share / lot / coin
                raw = min(max_risk / loss1, CAPITAL * MAX_NOTIONAL_X[cost_key] / value1)
                if seg == "CRYPTO":                                # coins, rounded down to 3 significant digits
                    mag = 10 ** (math.floor(math.log10(raw)) - 2)
                    qty = round(math.floor(raw / mag) * mag, 10)
                else:
                    qty = math.floor(raw)
                facts["size_capped_by_value"] = raw < max_risk / loss1
                if qty <= 0 or (seg != "CRYPTO" and qty < 1):
                    if max_risk / loss1 < 1:
                        fails.append(f"R5 one {'lot' if unit != 1 else 'share'} risks {loss1:,.0f} > 1% of capital ({max_risk:,.0f})")
                    else:
                        fails.append(f"R5 one {'lot' if unit != 1 else 'share'} is worth {value1:,.0f}, over "
                                     f"{MAX_NOTIONAL_X[cost_key]:g}x capital")
                else:
                    plan = {"entry": entry, "sl": sl, "target": target, "rr": rr, "qty": qty, "unit": unit,
                            "fx": fx, "cost_pct": P["cost"][cost_key], "risk_inr": qty * loss1, "target_name": tname}
    return decide(s, fails, plan, facts, "", P["min_rr"])


def market_data(s, seg, ref, now):
    key, d = s["key"], 1 if s["side"] == "long" else -1
    if seg == "CRYPTO":
        c = crypto_data(key)
        last = c["m5"][-1][4] if c["m5"] else None
        return dict(c, last=last)
    today = dt.datetime.fromtimestamp(now, IST).date()
    fut = (ref.get("fut") or {}).get(key, {}).get("key") if seg == "INDEX" else None
    book_key = fut or key                            # indices: spread and volume from the nearest future
    keys = [key, book_key] + ([VIX_KEY] if seg in ("EQ", "BSE", "INDEX") else [])
    q = full_quotes(keys)
    qk, qb = q.get(key) or {}, q.get(book_key) or {}
    dep = qb.get("depth") or {}
    bid = ((dep.get("buy") or [{}])[0]).get("price") or 0
    ask = ((dep.get("sell") or [{}])[0]).get("price") or 0
    daily = up_daily(key, today)
    md = {"last": qk.get("last_price"), "bid": bid, "ask": ask, "daily": daily,
          "m5": up_5min(book_key, today),
          "session_start": dt.datetime.combine(today, dt.time(9, 0) if seg == "MCX" else dt.time(9, 15), IST).timestamp(),
          "day_volume": qb.get("volume")}
    if fut:                                          # an index has no volume: its future's daily volume
        try:
            md["vol_daily"] = up_daily(fut, today)
        except Exception as e:
            print("risk: future daily volume failed", fut, repr(e))
    if seg in ("EQ", "BSE"):
        md["turnover_cr"] = turnover_cr(daily)
    if seg in ("EQ", "BSE", "INDEX"):
        v = q.get(VIX_KEY) or {}
        if v.get("last_price") and v.get("net_change") is not None:
            prev = v["last_price"] - v["net_change"]
            md["vix_change_pct"] = v["net_change"] / prev * 100 if prev else None
        else:
            md["vix_change_pct"] = None
        if key in set(ref.get("fno") or []) or seg == "INDEX":
            try:
                md["oi_wall"] = option_wall(key, s["entry"], d)
            except Exception as e:
                md["oi_error"] = f"{type(e).__name__}: {str(e)[:60]}"
    return md


def decide(s, fails, plan, facts, extra, min_rr=MIN_RR):
    sym = s["name"]
    if fails or not plan:
        fails = fails or ["R5 no trade plan"]
        conf = min(100, 70 + 10 * len(fails))
        note = f"Rejected: {fails[0][3:] if fails[0][:1] == 'R' else fails[0]}."
        if len(fails) > 1:
            note += f" {len(fails) - 1} other rule(s) also failed" + (f" ({extra})." if extra else ".")
        elif extra:
            note += f" ({extra})."
        out = {"decision": "REJECT", "confidence_score": conf, "failed_rules": fails,
               "trade_plan": {"symbol": sym, "direction": "NONE", "entry_price": None, "stop_loss": None,
                              "target_price": None, "net_rr_ratio": None, "max_risk_inr": None,
                              "recommended_qty": None},
               "risk_manager_note": note}
        return out, None
    vr = facts.get("volume_ratio") or 0
    conf = int(min(100, 50 + min(25, (plan["rr"] - min_rr) * 10) + min(25, (vr - VOL_MULT) * 10)))
    worry = (f"volume only {vr:.1f}x average" if vr < 2 else
             f"spread {facts['spread_pct']:.2f}%" if facts.get("spread_pct", 0) > MAX_SPREAD_PCT / 2 else
             f"target is the {plan['target_name']} at {plan['target']:.6g}")
    out = {"decision": "APPROVE", "confidence_score": conf, "failed_rules": [],
           "trade_plan": {"symbol": sym, "direction": "LONG" if s["side"] == "long" else "SHORT",
                          "entry_price": round(plan["entry"], 6), "stop_loss": round(plan["sl"], 6),
                          "target_price": round(plan["target"], 6), "net_rr_ratio": round(plan["rr"], 2),
                          "max_risk_inr": round(plan["risk_inr"], 2), "recommended_qty": plan["qty"]},
           "risk_manager_note": f"Approved at {plan['rr']:.2f} net R:R risking {plan['risk_inr']:,.0f} INR. "
                                f"Biggest risk to watch: {worry}."}
    return out, plan


def log_decision(s, out, now, profile="intraday"):
    if out["decision"] != "APPROVE":   # a rejection's plan is all nulls: keep the log small (it is committed)
        out = {"decision": out["decision"], "failed_rules": out["failed_rules"]}
    rec = {"time_ist": dt.datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d %H:%M"), "key": s["key"],
           "source": s["src"], "signal": s["kind"], "profile": profile, "review": out}
    with open(DECISIONS, "a") as f:
        f.write(json.dumps(rec) + "\n")


def prune_decisions(keep_days=7):
    try:
        cut = (dt.datetime.now(IST) - dt.timedelta(days=keep_days)).strftime("%Y-%m-%d")
        lines = [l for l in open(DECISIONS) if json.loads(l)["time_ist"] >= cut]
        with open(DECISIONS + ".tmp", "w") as f:
            f.writelines(lines)
        os.replace(DECISIONS + ".tmp", DECISIONS)
    except FileNotFoundError:
        pass
