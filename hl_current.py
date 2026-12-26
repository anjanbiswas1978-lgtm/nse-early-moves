"""Current WEEK / MONTH high-low scanner -> Telegram, with trade plans.
Levels = high/low of the CURRENT week / month so far, EXCLUDING today, so today's price can
touch, reject from, or break them. Previous week/month levels are used only as "next level" info.
Universe (priority order): F&O underlyings, MCX, NSE/BSE cash (price >= MIN_PRICE), Delta + CoinDCX.

Alert kinds (ATR = 14-day average true range from daily candles):
  NEAR       price within NEAR_PCT (min 0.15 ATR) of the level
  TOUCH      today's high/low reached the level (or pierced it < 0.1 ATR)
  REJECTION  today's candle touched the level, closed back inside, long wick (>=50% of range),
             range >= 0.5 ATR, pullback from the extreme >= 0.3 ATR
  BREAKOUT / BREAKDOWN  price beyond the level by >= 0.1 ATR
Plans: R = |entry - SL|, T1 = entry +/- 1R, T2 = entry +/- 2R; next structural level is shown.
  Breakout / breakdown (see stops.py): SL = the nearest of week low, month low and the latest 4h
            candle low, - 1 point (breakdown: highs + 1 point); the others are shown as "alt SL".
            Without any, SL = level -/+ 0.25 ATR (0.5-1.5 ATR from entry).
            If price is > 1 ATR beyond the level it is "extended" -> plan is a retest entry at the level.
  Each message starts with the breakouts / breakdowns whose stop is nearest (smallest risk), those
  with the pre-open sentiment first (Nifty 50 + Sensex open vs previous close: bullish favours longs,
  bearish shorts; marked ✅ with / ⚠️ against).
  Rejection: SL = beyond the rejection extreme +/- 0.1 ATR (at least 0.5 ATR from entry)."""
import os, json, gzip, time, datetime as dt, requests
import upstox_rl
import paper
import market_day
import stops
import flow
import tgpace
from urllib.parse import quote
from zoneinfo import ZoneInfo

IST, UTC = ZoneInfo("Asia/Kolkata"), dt.timezone.utc
UP = "https://api.upstox.com/v2"
INST = "https://assets.upstox.com/market-quote/instruments/exchange/{}.json.gz"
DELTA = os.getenv("DELTA_BASE", "https://api.india.delta.exchange")
CDCX_PUB, CDCX_API = "https://public.coindcx.com", "https://api.coindcx.com"
STATE = "state_cur.json"        # small: alerts sent, crypto state, outbox (checkpointed every 30 min)
LEVELS_CACHE = "levels_cur.json"  # large, rebuildable: today's universe and levels (saved less often)
NEAR = float(os.getenv("NEAR_PCT", "0.3")) / 100
TOUCH_TOL = 0.0005
MIN_PRICE = float(os.getenv("MIN_PRICE", "20"))
BUILD_SECONDS = int(os.getenv("BUILD_SECONDS", "200"))   # level-building time per run
CYCLE_DEADLINE = float(os.getenv("CYCLE_DEADLINE") or 0)  # epoch set by hl_loop.py; 0 = none
SCAN_RESERVE = int(os.getenv("SCAN_RESERVE", "100"))      # s kept for quotes + crypto after level building

def time_left():
    return CYCLE_DEADLINE - time.time() if CYCLE_DEADLINE else float("inf")
CALL_GAP = float(os.getenv("CALL_GAP", "0.9"))           # s between Upstox history calls (rate limit)
DELTA_TOP = int(os.getenv("DELTA_TOP", "44"))
COINDCX_TOP = int(os.getenv("COINDCX_TOP", "60"))
CASH = os.getenv("CASH", "1") == "1"
CRYPTO = os.getenv("CRYPTO", "1") == "1"
DRY = os.getenv("DRY_RUN") == "1"
PREOPEN_KEYS = {"NSE_INDEX|Nifty 50": "Nifty", "BSE_INDEX|SENSEX": "Sensex"}
PREOPEN = {}                                         # today's pre-open sentiment, set by main()
H4_FETCH_MAX = int(os.getenv("H4_FETCH_MAX", "40"))   # 4h-candle downloads per run for alert stops
FLOW_FETCH_MAX = int(os.getenv("FLOW_FETCH_MAX", "60"))  # 1-minute candle downloads per run for delta/CVD
FLOWS = []                                           # one volume / delta line per alerted instrument
BREAKS = []                                          # this run's breakouts/breakdowns, for the 🔥 shortlist
PRIORITY = {"BREAKOUT": 0, "BREAKDOWN": 0, "REJECTION": 1, "TOUCH": 2, "NEAR": 3}   # who gets delta/CVD first
HIST_DAYS = 80
RANK = {"NEAR": 1, "TOUCH": 2, "REJECTION": 3, "BREAKOUT": 3, "BREAKDOWN": 3}
NAMES = {"WH": "Week High", "WL": "Week Low", "MH": "Month High", "ML": "Month Low",
         "PWH": "Prev Wk High", "PWL": "Prev Wk Low", "PMH": "Prev Mo High", "PML": "Prev Mo Low"}
ICON = {"BREAKOUT": "🚨", "BREAKDOWN": "🚨", "REJECTION": "↩️", "TOUCH": "🎯", "NEAR": "👀"}

def fmt(x): return f"{x:,.6g}"

# ---------------- generic logic ----------------
def analyze(rows, today):
    """rows: [(date, open, high, low, close)]. Returns {"lv": levels, "atr": ATR14} from completed days."""
    rows = sorted(r for r in rows if r[0] < today)
    monday = today - dt.timedelta(days=today.weekday())
    first = today.replace(day=1)
    pm_start = (first - dt.timedelta(days=1)).replace(day=1)
    pw_start = monday - dt.timedelta(days=7)
    sel = {"W": [r for r in rows if r[0] >= monday], "M": [r for r in rows if r[0] >= first],
           "PW": [r for r in rows if pw_start <= r[0] < monday], "PM": [r for r in rows if pm_start <= r[0] < first]}
    lv = {}
    for tag, rs in sel.items():
        if rs: lv[tag + "H"], lv[tag + "L"] = max(r[2] for r in rs), min(r[3] for r in rs)
    tr = [max(r[2] - r[3], abs(r[2] - p[4]), abs(r[3] - p[4])) for p, r in zip(rows, rows[1:])][-14:]
    return {"lv": lv, "atr": sum(tr) / len(tr) if tr else 0, "pc": rows[-1][4] if rows else None,
            "av": flow.avg_volume(rows)}

def classify(side, lvl, o, last, hi, lo, atr):
    rng = hi - lo
    near = max(lvl * NEAR, 0.15 * atr)
    if side == "H":
        if last >= lvl + 0.1 * atr: return "BREAKOUT"
        if (hi >= lvl * (1 - TOUCH_TOL) and last < lvl and rng >= 0.5 * atr
                and hi - last >= 0.3 * atr and hi - max(o, last) >= 0.5 * rng): return "REJECTION"
        if hi >= lvl * (1 - TOUCH_TOL): return "TOUCH"
        if last >= lvl - near: return "NEAR"
    else:
        if last <= lvl - 0.1 * atr: return "BREAKDOWN"
        if (lo <= lvl * (1 + TOUCH_TOL) and last > lvl and rng >= 0.5 * atr
                and last - lo >= 0.3 * atr and min(o, last) - lo >= 0.5 * rng): return "REJECTION"
        if lo <= lvl * (1 + TOUCH_TOL): return "TOUCH"
        if last <= lvl + near: return "NEAR"

def mk(entry, sl, d):
    r = abs(entry - sl)
    return entry, sl, entry + d * r, entry + d * 2 * r

def breakout_plan(side, lvl, last, atr, lv=None, h4=None, pt=1.0, buf="1"):
    """Returns (entry, sl, t1, t2), tag, stop candidates [(name, stop)] nearest first (None when the
    ATR stop is used). Stops: see stops.py."""
    d = 1 if side == "H" else -1
    extended = abs(last - lvl) > atr                 # don't chase, plan a retest of the level
    entry, tag = (lvl, "extended - wait retest") if extended else (last, "")
    got = stops.plan(d, entry, stops.stop_levels(lv or {}, d), h4, pt, buf)
    if got:
        return got[0], tag, got[1]
    if extended:
        return mk(lvl, lvl - d * 0.5 * atr, d), tag, None
    sl = lvl - d * 0.25 * atr
    sl = min(sl, last - 0.5 * atr) if d == 1 else max(sl, last + 0.5 * atr)
    sl = max(sl, last - 1.5 * atr) if d == 1 else min(sl, last + 1.5 * atr)
    return mk(last, sl, d), tag, None

def reject_plan(side, lvl, entry, hi, lo, atr):
    if side == "H":                                  # short from resistance
        sl = max(max(hi, lvl) + 0.1 * atr, entry + 0.5 * atr); d = -1
    else:                                            # long from support
        sl = min(min(lo, lvl) - 0.1 * atr, entry - 0.5 * atr); d = 1
    p = mk(entry, sl, d)
    return p, ("wide SL - size down" if abs(entry - sl) > 1.5 * atr else "")

def next_level(lv, entry, d, atr):
    c = [(NAMES[k], v) for k, v in lv.items() if d * (v - entry) > 0.25 * atr]
    return min(c, key=lambda x: abs(x[1] - entry)) if c else None

def plan_line(arrow, word, trig, plan, tag, lv, atr, cands=None):
    entry, sl, t1, t2 = plan
    d = 1 if t1 > entry else -1
    nx = next_level(lv, entry, d, atr)
    s = f"   {arrow} {word} {fmt(trig)} | SL {fmt(sl)}" + (f" ({cands[0][0]})" if cands else "")
    s += f" | T1 {fmt(t1)} | T2 {fmt(t2)}"
    if cands and len(cands) > 1: s += " | alt SL " + ", ".join(f"{fmt(v)} ({n})" for n, v in cands[1:])
    if nx: s += f" | next {nx[0]} {fmt(nx[1])}"
    return s + (f" [{tag}]" if tag else "")

def render(kind, nm, lvl, o, last, hi, lo, atr, lv, cur, sp=None, label="", short=None):
    """sp = stop inputs for breakouts: {"h4": latest 4h candle or None, "pt": 1 point, "buf": its text}."""
    side, sp = nm[1], sp or {}
    out = [f" {ICON[kind]} {kind} {NAMES[nm]} (so far) {fmt(lvl)} ({(last / lvl - 1) * 100:+.2f}%)"]
    if kind in ("BREAKOUT", "BREAKDOWN"):
        p, tag, cands = breakout_plan(side, lvl, last, atr, lv, **sp)
        out.append(plan_line("▲" if side == "H" else "▼", "Long @" if side == "H" else "Short @", p[0], p, tag, lv, atr, cands))
        if short is not None and p[0]:
            mark, against = sentiment_mark(side == "H", cur == "₹")
            short.append((abs(p[0] - p[1]) / p[0] * 100,
                          f"{mark}{label} {'Long' if side == 'H' else 'Short'} {cur}{fmt(p[0])} SL {fmt(p[1])}"
                          + (f" ({cands[0][0]})" if cands else "") + (f" [{tag}]" if tag else ""), against))
    elif kind == "REJECTION":
        p, tag = reject_plan(side, lvl, last, hi, lo, atr)
        out.append(plan_line("▼" if side == "H" else "▲", "Short @" if side == "H" else "Long @", p[0], p, tag, lv, atr))
    else:                                            # NEAR / TOUCH: conditional triggers both ways
        d = 1 if side == "H" else -1
        trig = lvl + d * 0.1 * atr
        bp, btag, bc = breakout_plan(side, lvl, trig, atr, lv, **sp)
        out.append(plan_line("▲" if side == "H" else "▼", "If > " if side == "H" else "If < ", trig, bp, btag, lv, atr, bc))
        rp, rtag = reject_plan(side, lvl, lvl, hi, lo, atr)
        out.append(plan_line("▼" if side == "H" else "▲", "If rejects @", lvl, rp, rtag, lv, atr))
    return "\n".join(out)

def sentiment_mark(long, indian=True):
    """(prefix, against) for a trade vs today's pre-open sentiment (Indian markets only)."""
    s = PREOPEN.get("sentiment")
    if not indian or not s:
        return "", False
    against = (s == "bullish") != long
    return ("⚠️ " if against else "✅ "), against

def preopen(st, cache, q, now):
    """Today's pre-open sentiment from the Nifty 50 / Sensex open (set in the 09:00-09:08 pre-open)
    vs the previous close: bullish if their average is up. Kept in the state for the day."""
    if (st.get("preopen") or {}).get("sentiment") or now.weekday() > 4 or (now.hour, now.minute) < (9, 15):
        return st.get("preopen") or {}
    gaps = {}
    for k, name in PREOPEN_KEYS.items():
        v, pc = q.get(k) or {}, (cache["levels"].get(k) or {}).get("pc")
        o = (v.get("ohlc") or {}).get("open")
        if o and not pc:                             # levels built before "pc" was kept
            pc = next((r[4] for r in sorted(up_daily(k, now.date()), reverse=True) if r[0] < now.date()), None)
        if o and pc:
            gaps[name] = (o / pc - 1) * 100
    if not gaps:
        return {}
    avg = sum(gaps.values()) / len(gaps)
    return {"sentiment": "bullish" if avg > 0 else "bearish", **{k: round(v, 2) for k, v in gaps.items()}}

def preopen_line(p):
    if not p.get("sentiment"):
        return ""
    moves = ", ".join(f"{n} {p[n]:+.2f}%" for n in PREOPEN_KEYS.values() if n in p)
    return f"Pre-open: {'🟢 Bullish' if p['sentiment'] == 'bullish' else '🔴 Bearish'} ({moves})"

def should_send(sent, sig, kind):
    done = sent.get(sig, [])
    if not isinstance(done, list): done = []
    if kind in done: return False
    return RANK[kind] >= max((RANK[k] for k in done), default=0)

def paper_trade(key, label, kind, nm, lvl, last, hi, lo, atr, lv=None, sp=None):
    """Hand the firm trade of an alert (the plan render() shows) to the paper trader."""
    side = nm[1]
    if kind in ("BREAKOUT", "BREAKDOWN"):
        p, tag, _ = breakout_plan(side, lvl, last, atr, lv, **(sp or {}))
        order, d = ("limit" if tag else "market"), (1 if side == "H" else -1)
    elif kind == "REJECTION":
        p, _ = reject_plan(side, lvl, last, hi, lo, atr)
        order, d = "market", (-1 if side == "H" else 1)
    else:
        return                                       # NEAR / TOUCH: conditional, not traded
    inval = lvl if kind != "REJECTION" else (hi if side == "H" else lo)   # structural invalidation
    paper.signal("cur", key, label, "long" if d == 1 else "short", *p, kind, order, hi, lo, lvl, inval)

QUIET_UNTIL = os.getenv("QUIET_UNTIL", "09:30")     # NEAR/TOUCH of cash stocks: recorded, not sent, before this

def quiet(kind, cur, label, now):
    """The open brings thousands of alerts at once: until QUIET_UNTIL, NEAR / TOUCH alerts of cash
    stocks are recorded as sent without a message (they still fire later if they become a break or
    rejection). F&O stocks, indices, MCX and crypto alert as usual."""
    return (kind in ("NEAR", "TOUCH") and cur == "₹" and label.endswith(("[NSE]", "[BSE]"))
            and now is not None and now.strftime("%H:%M") < QUIET_UNTIL)

def evaluate(label, cur, o, last, hi, lo, info, sent, lines, key=None, h4=None, short=None, vol=None, now=None):
    """h4(fetch) -> the latest 4h candle for this instrument (fetch=False: only if already known)."""
    lv, atr = info.get("lv", {}), info.get("atr", 0)
    if not lv or atr <= 0: return
    out, merged, kinds = [], {}, []
    pt = stops.point(key or label, last)
    buf = "0.05%" if str(key or label).startswith(CRYPTO_PREFIXES) else "1"
    for nm in ("WH", "WL", "MH", "ML"):
        lvl = lv.get(nm)
        if lvl is None: continue
        if (nm == "MH" and lv.get("WH") == lvl) or (nm == "ML" and lv.get("WL") == lvl): continue
        kind = classify(nm[1], lvl, o, last, hi, lo, atr)
        sig = f"{label}|{nm}|{lvl:g}"
        if kind and should_send(sent, sig, kind):
            sent.setdefault(sig, []).append(kind)
            if quiet(kind, cur, label, now): continue
            if kind == "REJECTION" and (kind, nm[1]) in merged:      # same wick through 2 levels = same trade
                i = merged[(kind, nm[1])]
                out[i] = out[i].replace("\n", f"\n   (also rejected {NAMES[nm]} {fmt(lvl)})\n", 1)
                continue
            if kind == "REJECTION": merged[(kind, nm[1])] = len(out)
            sp = None
            if kind != "REJECTION":
                try: h = h4(kind in ("BREAKOUT", "BREAKDOWN")) if h4 else None
                except Exception as e: print("4h candle failed:", label, repr(e)[:100]); h = None
                sp = {"h4": h, "pt": pt, "buf": buf}
            out.append(render(kind, nm, lvl, o, last, hi, lo, atr, lv, cur, sp, label, short))
            # direction the alert points: breaks and touches toward the level, rejections away from it
            kinds.append((kind, (-1 if nm[1] == "H" else 1) if kind == "REJECTION" else (1 if nm[1] == "H" else -1)))
            try: paper_trade(key or label, label, kind, nm, lvl, last, hi, lo, atr, lv, sp)
            except Exception as e: print("paper trade not recorded:", repr(e))   # never stops alerts
    if out:
        crypto = str(key or label).startswith(CRYPTO_PREFIXES)
        kind, d = min(kinds, key=lambda x: PRIORITY.get(x[0], 9))
        f = {"id": len(FLOWS), "key": key or label, "label": label, "d": d, "pri": PRIORITY.get(kind, 9),
             "cur": cur, "last": last, "vol": vol, "crypto": crypto,
             "rvol": flow.rvol(key or label, vol, info.get("av"), now, crypto) if now else None}
        FLOWS.append(f)                              # volume / delta line filled in by add_flow()
        if kind in ("BREAKOUT", "BREAKDOWN"): BREAKS.append(f)
        lines.append(f"{label} {cur}{fmt(last)}\n" + "\n".join(out) + f"\n   §FLOW{f['id']}§")

OUTBOX_MAX_AGE = int(os.getenv("OUTBOX_MAX_AGE_MIN", "60")) * 60   # undelivered alerts older than this are dropped

def chunks(text, limit=3800):
    """Split on blank lines (between instruments) so an alert is never cut in two."""
    out, cur = [], ""
    for block in text.split("\n\n"):
        while len(block) > limit:
            out.append(block[:limit]); block = block[limit:]
        if cur and len(cur) + 2 + len(block) > limit:
            out.append(cur); cur = block
        else:
            cur = f"{cur}\n\n{block}" if cur else block
    return out + ([cur] if cur else [])

def post(text):
    """One Telegram message. True only if Telegram accepted it; retries 429s and network errors."""
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("telegram secrets missing"); return False
    for attempt in range(3):
        tgpace.wait_turn()                           # shared with the other scanners: ~1 message/s
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                              data={"chat_id": chat, "text": text}, timeout=30)
        except requests.RequestException as e:
            print("telegram error:", type(e).__name__); time.sleep(3 * (attempt + 1)); continue
        if r.status_code == 200:
            return True
        if r.status_code == 429:
            try: wait = float((r.json().get("parameters") or {}).get("retry_after", 5))
            except ValueError: wait = 5
            tgpace.blocked_until(wait)
            if wait > 60 or wait + 5 > time_left():      # blocked for long: keep it for the next run
                print(f"telegram 429, blocked {wait:.0f}s"); return False
            continue
        print("telegram", r.status_code, r.text[:200])
        if 400 <= r.status_code < 500: return False   # bad request/token: retrying now won't help
        time.sleep(3 * (attempt + 1))
    return False

def send(text, outbox):
    """Send text, then anything still in outbox. Undelivered chunks stay in outbox (a list of
    [epoch, text]) for the next run, so a Telegram failure delays alerts instead of losing them."""
    if DRY: print(text); return
    queue = [list(x) for x in outbox] + [[time.time(), c] for c in (chunks(text) if text else [])]
    i = 0
    try:
        while i < len(queue):
            t, c = queue[i]
            age = time.time() - t
            if age > OUTBOX_MAX_AGE:
                print(f"dropping undelivered alert from {age / 60:.0f} min ago"); i += 1; continue
            msg = c if age < 60 else f"(delayed {age / 60:.0f} min - check price before acting)\n" + c
            if time_left() < 15:                     # the cycle is ending: the rest goes next run
                print(f"cycle deadline, {len(queue) - i} message(s) kept for the next run"); break
            if not post(msg):
                print(f"telegram send failed, {len(queue) - i} message(s) kept for the next run"); break
            i += 1
    finally:                                         # whatever was not confirmed delivered stays queued
        outbox[:] = [q for q in queue[i:] if time.time() - q[0] <= OUTBOX_MAX_AGE]

# ---------------- Upstox: universe, levels, quotes ----------------
def uget(url, **kw):
    h = {"Authorization": f"Bearer {os.environ['UPSTOX_TOKEN']}", "Accept": "application/json"}
    for attempt in range(3):
        upstox_rl.acquire()                          # shared budget with hl_scanner.py / other jobs
        r = requests.get(url, headers=h, timeout=30, **kw)
        if r.status_code != 429:
            break
        upstox_rl.cooldown(8 * (attempt + 1))
    r.raise_for_status()
    return r.json()

def load(ex):
    r = requests.get(INST.format(ex), timeout=90); r.raise_for_status()
    return json.loads(gzip.decompress(r.content))

def universe_upstox():
    labels, order = {}, []
    def add(k, l):
        if k not in labels: labels[k] = l; order.append(k)
    nse, bse = load("NSE"), load("BSE")
    names = {i["instrument_key"]: i.get("trading_symbol") or i.get("name") for i in nse + bse}
    isin = {i["instrument_key"]: i.get("isin") for i in nse + bse}
    for data, ex in ((nse, "NSE"), (bse, "BSE")):                      # 1 F&O underlyings
        for i in data:
            if i.get("segment") == f"{ex}_FO" and i.get("instrument_type") == "FUT" and i.get("underlying_key"):
                k = i["underlying_key"]; add(k, names.get(k) or i.get("underlying_symbol"))
    best, now = {}, time.time() * 1000                                  # 2 MCX
    for i in load("MCX"):
        if i.get("segment") == "MCX_FO" and i.get("instrument_type") == "FUT" and i.get("expiry", 0) >= now:
            s = i["underlying_symbol"]
            if s not in best or i["expiry"] < best[s]["expiry"]: best[s] = i
    for s, i in best.items(): add(i["instrument_key"], f"{s} (MCX)")
    cash = []                                                           # 3 cash (NSE first, BSE-only after)
    if CASH:
        seen = {isin.get(k) for k in order if isin.get(k)}
        for data, ex in ((nse, "NSE"), (bse, "BSE")):
            for i in data:
                if i.get("segment") == f"{ex}_EQ" and i.get("instrument_type") == "EQ":
                    k, n = i["instrument_key"], i.get("isin")
                    if k in labels or (n and n in seen): continue
                    if n: seen.add(n)
                    cash.append((k, f"{i.get('trading_symbol')} [{ex}]"))
    return labels, order, cash

def quotes(keys):
    out = {}
    for n in range(0, len(keys), 100):
        d = uget(f"{UP}/market-quote/quotes", params={"instrument_key": ",".join(keys[n:n + 100])})   # has volume
        for v in d.get("data", {}).values(): out[v["instrument_token"]] = v
    return out

def filter_price(cash):
    q = quotes([k for k, _ in cash]); ok = []
    for k, l in cash:
        v = q.get(k) or {}
        p = v.get("last_price") or (v.get("ohlc") or {}).get("close")
        if p and p >= MIN_PRICE: ok.append((k, l))
    return ok

def up_daily(key, today):
    frm = today - dt.timedelta(days=HIST_DAYS)
    c = uget(f"{UP}/historical-candle/{quote(key, safe='')}/day/{today}/{frm}")["data"]["candles"]
    return [(dt.date.fromisoformat(x[0][:10]), x[1], x[2], x[3], x[4], x[5]) for x in c]

LEVEL_TRIES = int(os.getenv("LEVEL_TRIES", "3"))     # tries per instrument per day on transient errors
FAIL_STREAK = 10                                     # this many failures in a row = outage: stop this run

def build_levels(st, today):
    """Fetch daily candles and build levels for instruments not built yet today.
    Transient errors (network, 5xx, bad JSON) are retried in later runs, up to LEVEL_TRIES per day;
    only a definite client error (4xx other than 429) or running out of tries drops an instrument
    for the day. Previously any single error dropped it for the whole day."""
    t0, built, streak, retrying = time.time(), 0, 0, 0
    fails = st.setdefault("fails", {})
    for k in st["order"]:
        if k in st["levels"]: continue
        if time.time() - t0 > BUILD_SECONDS or time_left() < SCAN_RESERVE: break
        try:
            st["levels"][k] = analyze(up_daily(k, today), today)
            fails.pop(k, None); streak = 0
            try: st["levels"][k]["h4"] = stops.prev_day_h4(k, today, uget, UP)   # for alert stops
            except Exception as e: print(f"levels: {k} 4h candle failed ({repr(e)[:60]}), fetched at alert time")
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else None
            if code == 429: print("rate limited, will resume"); break
            if code is not None and 400 <= code < 500:    # bad instrument / request: retrying won't help
                print(f"levels: {k} rejected ({code}), skipped today")
                st["levels"][k] = {}
            else:
                streak += 1; retrying += _level_fail(st, k, f"HTTP {code}")
        except Exception as e:                          # network error, timeout, unexpected response
            streak += 1; retrying += _level_fail(st, k, repr(e)[:80])
        built += 1; time.sleep(CALL_GAP)
        if streak >= FAIL_STREAK:
            print(f"levels: {streak} failures in a row, stopping until the next run"); break
    left = sum(1 for k in st["order"] if k not in st["levels"])
    print(f"levels built {built}, remaining {left} of {len(st['order'])}" + (f", {retrying} to retry" if retrying else ""))

def _level_fail(st, k, why):
    """Count a transient failure. Returns 1 if the instrument will be retried in a later run."""
    n = st["fails"][k] = st["fails"].get(k, 0) + 1
    if n >= LEVEL_TRIES:
        print(f"levels: {k} failed {n} times ({why}), skipped today")
        st["levels"][k] = {}
        st["fails"].pop(k)
        return 0
    print(f"levels: {k} failed ({why}), will retry ({n}/{LEVEL_TRIES})")
    return 1

def is_open(key, now):
    if now.weekday() > 4: return False
    m = now.hour * 60 + now.minute
    return 540 <= m < 1410 if "MCX" in key else 555 <= m <= 930

# ---------------- crypto: Delta + CoinDCX ----------------
def delta_universe():
    d = requests.get(f"{DELTA}/v2/tickers", params={"contract_types": "perpetual_futures"}, timeout=30).json().get("result", [])
    d.sort(key=lambda x: float(x.get("turnover_usd") or x.get("volume") or 0), reverse=True)
    return [x["symbol"] for x in d[:DELTA_TOP]]

def coindcx_universe():
    if os.getenv("COINDCX_PAIRS"): return [p.strip() for p in os.environ["COINDCX_PAIRS"].split(",") if p.strip()]
    r = requests.get(f"{CDCX_API}/exchange/v1/derivatives/futures/data/active_instruments",
                     params={"margin_currency_short_name[]": "USDT"}, timeout=30).json()
    return list(r)[:COINDCX_TOP]

def delta_candles(sym):
    end = int(time.time())
    r = requests.get(f"{DELTA}/v2/history/candles", params={"symbol": sym, "resolution": "1d",
                     "start": end - HIST_DAYS * 86400, "end": end}, timeout=30).json()["result"]
    return sorted((dt.datetime.fromtimestamp(x["time"], UTC).date(), float(x["open"]), float(x["high"]), float(x["low"]), float(x["close"]),
                   float(x.get("volume") or 0)) for x in r)

def cdcx_candles(pair):
    r = requests.get(f"{CDCX_PUB}/market_data/candles", params={"pair": pair, "interval": "1d", "limit": HIST_DAYS}, timeout=30).json()
    return sorted((dt.datetime.fromtimestamp(x["time"] / 1000, UTC).date(), float(x["open"]), float(x["high"]), float(x["low"]), float(x["close"]),
                   float(x.get("volume") or 0)) for x in r)

def crypto_h4(label, sym, now_utc):
    """Latest completed 4h candle (UTC-aligned) {"H", "L", "at"} from Delta / CoinDCX."""
    end = int(now_utc.timestamp())
    if label.startswith("DELTA:"):
        r = requests.get(f"{DELTA}/v2/history/candles", params={"symbol": sym, "resolution": "4h",
                         "start": end - 3 * 86400, "end": end}, timeout=30).json()["result"]
        c = [(int(x["time"]), float(x["high"]), float(x["low"])) for x in r]
    else:
        r = requests.get(f"{CDCX_PUB}/market_data/candles", params={"pair": sym, "interval": "4h", "limit": 6},
                         timeout=30).json()
        c = [(int(x["time"]) // 1000, float(x["high"]), float(x["low"])) for x in r]
    c = [x for x in c if x[0] + 4 * 3600 <= end]       # completed candles only
    if not c: return None
    t, h, lo = max(c)
    return {"H": h, "L": lo, "at": f"{dt.datetime.fromtimestamp(t, UTC):%H:%M} UTC"}

def scan_crypto(now_utc, sent, lines, resume=None, h4cache=None, short=None):
    """Returns the label to start from next run if the cycle deadline cut this one short, so coins
    near the end of the list are not skipped run after run."""
    today = now_utc.date()
    jobs = []
    try: jobs += [(f"DELTA:{s}", s, delta_candles) for s in delta_universe()]
    except Exception as e: print("delta universe fail", e)
    try: jobs += [(f"CDCX:{p}", p, cdcx_candles) for p in coindcx_universe()]
    except Exception as e: print("coindcx universe fail", e)
    labels = [j[0] for j in jobs]
    if resume in labels:                             # start where the last, cut-short run stopped
        i = labels.index(resume); jobs = jobs[i:] + jobs[:i]
    done = 0
    for n, (label, sym, fn) in enumerate(jobs):
        if time_left() < 5:
            print(f"crypto: cycle deadline, {len(jobs) - n} left for the next run")
            return label
        try:
            c = fn(sym)
            t = next((x for x in c if x[0] == today), None)
            if not t: continue
            evaluate(label, "", t[1], t[4], t[2], t[3], analyze(c, today), sent, lines,
                     h4=_crypto_h4_getter(label, sym, now_utc, h4cache if h4cache is not None else {}),
                     short=short, vol=t[5] if len(t) > 5 else None, now=now_utc); done += 1
        except Exception as e: print("crypto fail", label, e)
        time.sleep(0.15)
    print(f"crypto scanned {done}/{len(jobs)}")
    return None

_h4_left = [H4_FETCH_MAX]                            # 4h downloads left this run

def _crypto_h4_getter(label, sym, now_utc, cache):
    slot = int(now_utc.timestamp()) // 14400
    def get(fetch):
        c = cache.get(label)
        if c and c.get("slot") == slot: return c["v"]
        if not fetch or _h4_left[0] <= 0: return c["v"] if c else None
        _h4_left[0] -= 1
        v = crypto_h4(label, sym, now_utc)
        cache[label] = {"slot": slot, "v": v}
        return v
    return get

def add_flow(text, now, today):
    """Fill each alerted instrument's volume line (from the quote, free) and, for up to FLOW_FETCH_MAX
    Upstox instruments, delta and CVD (one 1-minute candle call each): breakouts / breakdowns first,
    then rejections, touches and near alerts, highest volume pace first in each.
    Returns (text, 🔥 shortlist lines from the breaks)."""
    left = FLOW_FETCH_MAX
    for b in sorted(FLOWS, key=lambda b: (b["pri"], -(b["rvol"] or 0))):
        f = {"vol": b["vol"], "rvol": b["rvol"]}
        if not b["crypto"] and left > 0 and b["vol"] and time_left() > 30:
            left -= 1
            try: f["delta"], f["cvd"] = flow.delta_cvd(flow.upstox_candles(b["key"], uget, UP, today), now)
            except Exception as e: print("1m candles failed:", b["label"], repr(e)[:80])
        b["flow"] = f
        ln = flow.line(f)
        text = text.replace(f"\n   §FLOW{b['id']}§", f"\n   {ln}" if ln else "")
    items = [(b["rvol"], f"{b['label']} {'Long' if b['d'] == 1 else 'Short'} {b['cur']}{fmt(b['last'])}"
              + (f" Δ{flow.RECENT_MIN}m {flow.signed(b['flow']['delta'])} CVD {flow.signed(b['flow']['cvd'])}"
                 if b["flow"].get("cvd") is not None else ""),
              flow.confirms(b["flow"], b["d"])) for b in BREAKS]
    return text, flow.shortlist(items)

# ---------------- main ----------------
CRYPTO_PREFIXES = ("DELTA:", "CDCX:")


def crypto_state(st, now):
    """Crypto alert dedupe, reset on the UTC date (crypto daily candles and levels roll at 00:00 UTC
    = 05:30 IST). Sharing the IST-dated "sent" made every crypto alert re-fire after midnight IST."""
    utc_day = str(now.astimezone(UTC).date())
    c = st.get("crypto")
    if isinstance(c, dict) and c.get("date") == utc_day and isinstance(c.get("sent"), dict):
        return c
    if c is None and st.get("date") == str(now.date()) == utc_day:
        # first run after this change: carry over today's crypto entries from the old shared "sent"
        # (only when the IST and UTC dates agree, i.e. they all belong to this UTC day)
        return {"date": utc_day, "sent": {k: v for k, v in (st.get("sent") or {}).items()
                                          if k.startswith(CRYPTO_PREFIXES)}}
    return {"date": utc_day, "sent": {}}

def main(now=None):
    now = now or dt.datetime.now(IST); today = now.date()
    try: st = json.load(open(STATE))
    except Exception: st = {}
    try: cache = json.load(open(LEVELS_CACHE))
    except Exception: cache = {}
    if cache.get("date") != str(today):
        if st.get("date") == str(today) and st.get("order"):   # older format kept the cache in STATE
            cache = {k: st.get(k) or {} for k in ("labels", "levels", "fails")}
            cache.update(date=str(today), order=st["order"])
        else:
            cache = {"date": str(today), "labels": {}, "order": [], "levels": {}, "fails": {}}
    crypto = crypto_state(st, now)                   # kept across the IST reset below
    outbox = st.get("outbox") or []                  # undelivered Telegram messages, also kept
    if st.get("date") != str(today):
        st = {"date": str(today), "sent": {}}
    st = {"date": st["date"], "sent": st.get("sent") or {}, "crypto": crypto, "outbox": outbox,
          "h4": st.get("h4") or {}, "preopen": st.get("preopen") or {}}
    lines, short = [], []
    if now.weekday() <= 4:
        try:
            if not cache["labels"]:
                labels, order, cash = universe_upstox()
                cash = filter_price(cash) if cash else []
                for k, l in cash: labels[k] = l; order.append(k)
                cache["labels"], cache["order"] = labels, order
                print(f"universe: {len(order)} instruments ({len(cash)} cash after price filter)")
            build_levels(cache, today)
            keys = [k for k in cache["order"] if is_open(k, now) and (cache["levels"].get(k) or {}).get("lv")]
            if keys:                                  # exchange holidays: see market_day.py
                seg = lambda k: "MCX" if "MCX" in k else "EQ"
                mcx = [(k, cache["labels"].get(k)) for k in keys if seg(k) == "MCX"]
                traded = {"EQ": any(seg(k) == "EQ" for k in keys) and market_day.traded_today("EQ", now),
                          "MCX": bool(mcx) and market_day.traded_today("MCX", now, market_day.mcx_refs(mcx))}
                keys = [k for k in keys if traded[seg(k)]]
            eq_open = any("MCX" not in k for k in keys)    # holidays: keys has no traded NSE/BSE
            idx = [k for k in PREOPEN_KEYS if k not in keys] if eq_open else []
            q = quotes(keys + idx) if keys else {}
            try:
                if eq_open: st["preopen"] = preopen(st, cache, q, now)
                PREOPEN.clear(); PREOPEN.update(st["preopen"])
            except Exception as e:
                print("pre-open sentiment failed:", repr(e))
            for k in keys:
                v = q.get(k) or {}
                last, o = v.get("last_price"), v.get("ohlc") or {}
                if not last or not o.get("high"): continue
                evaluate(cache["labels"][k], "₹", o.get("open") or last, last, o["high"], o["low"], cache["levels"][k],
                         st["sent"], lines, k, stops.upstox_h4(k, cache["levels"][k], now, st["h4"], uget, UP, _h4_left), short,
                         v.get("volume"), now)
        except Exception as e:
            print("upstox part failed:", repr(e))
    if CRYPTO:
        crypto["resume"] = scan_crypto(now.astimezone(UTC), crypto["sent"], lines, crypto.get("resume"),
                                       crypto.setdefault("h4", {}), short)
    print(f"alerts={len(lines)}")
    body, hot = add_flow("\n\n".join(lines), now, today) if lines else ("", [])
    top = "\n".join(x for x in [preopen_line(PREOPEN) if short else ""] + stops.shortlist(short) if x)
    top = "\n\n".join(x for x in (top, "\n".join(hot)) if x)
    text = (f"Current Wk/Mo HL {now:%d-%b %H:%M}\n\n" + (top + "\n\n" if top else "") + body) if lines else ""
    if text or outbox:
        try: send(text, outbox)                      # updates outbox itself, even if it raises
        except Exception as e:                       # never lose the state (and the outbox) to a send bug
            print("send failed:", repr(e))
    for path, data in ((LEVELS_CACHE, cache), (STATE, st)):   # saved after sending, atomically
        with open(path + ".tmp", "w") as f: json.dump(data, f)
        os.replace(path + ".tmp", path)

if __name__ == "__main__":
    main()
