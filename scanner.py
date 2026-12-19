"""
Early Moves Scanner: NSE / BSE cash, F&O stocks, indices, MCX futures.
Data: Upstox (analytics token, read-only). Alerts: Telegram.
Two-stage design to respect Upstox rate limits:
  1) one batched quote sweep of the whole universe -> shortlist
  2) 5-min candles only for the shortlist -> 7-clue score
Clues (each 0..2, signed): vol, coil, flow, rs, orb, level, pos
"""
import os, sys, gzip, json, time, html, re, datetime as dt
from urllib.parse import quote as urlq
from zoneinfo import ZoneInfo
import requests

import upstox_rl

IST = ZoneInfo("Asia/Kolkata")
BASE = "https://api.upstox.com"
TOKEN = os.environ["UPSTOX_TOKEN"]
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT_ID", "")

SESSION = os.getenv("SESSION", "EQ").upper()          # EQ or MCX
MIN_SCORE = int(os.getenv("MIN_SCORE", "7"))          # alert threshold
EARLY_SCORE = int(os.getenv("EARLY_SCORE", "10"))     # "EARLY" label
MAX_OPPOSITE = int(os.getenv("MAX_OPPOSITE", "1"))    # other side must be <= this
TOP_N = int(os.getenv("TOP_N", "60"))                 # shortlist size (cash/F&O)
MIN_TURNOVER_CR = float(os.getenv("MIN_TURNOVER_CR", "2"))
SCAN_EVERY_MIN = int(os.getenv("SCAN_EVERY_MIN", "5"))
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"            # print instead of Telegram
SL_ATR_MIN = float(os.getenv("SL_ATR_MIN", "1.5"))    # stop distance floor, x 5-min ATR
SL_ATR_MAX = float(os.getenv("SL_ATR_MAX", "4"))      # stop distance cap, x 5-min ATR
TARGET_R = [float(x) for x in os.getenv("TARGET_R", "1,2,3").split(",")]  # targets in R multiples

START = (9, 20) if SESSION == "EQ" else (9, 5)
END = tuple(int(x) for x in os.getenv("END_HHMM", "10:30").split(":"))
REF_INDEX = "NSE_INDEX|Nifty 50"

H = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}
DIAG = {}        # first errors seen, reported in the Telegram status messages
SUMMARY = ""


def log(*a):
    print(dt.datetime.now(IST).strftime("%H:%M:%S"), *a, flush=True)


def get(path, params=None, tries=4):
    for i in range(tries):
        upstox_rl.acquire()                        # this workflow's share of the Upstox limit
        try:
            r = requests.get(BASE + path, headers=H, params=params, timeout=25)
        except requests.RequestException as e:
            log("net error", e); time.sleep(1); continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429:
            upstox_rl.cooldown(5 * (i + 1)); continue
        if r.status_code in (401, 403):
            status(f"⚠️ Upstox token rejected ({r.status_code}). It may have expired: generate a new analytics token and update the UPSTOX_TOKEN secret.")
            raise SystemExit(f"Upstox auth failed ({r.status_code}): {r.text[:200]}")
        DIAG.setdefault("http", f"{r.status_code} {path[:70]} {r.text[:150]}")
        log("HTTP", r.status_code, path[:80], r.text[:120])
        time.sleep(0.5)
    return None


def status(text):
    """Diagnostic messages: sent to Telegram even in dry-run, so no log reading is needed."""
    print(text, flush=True)
    if TG_TOKEN and TG_CHAT:
        try:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": TG_CHAT, "text": text[:3900]}, timeout=20)
        except requests.RequestException:
            pass


def plain(text):
    """HTML message -> plain text (tags removed, &amp; etc. turned back into characters)."""
    return html.unescape(re.sub(r"</?[a-z]+>", "", text))


def chunks(text, limit=3900):
    """Split on blank lines (between alerts) so no chunk ends inside an HTML tag."""
    out, cur = [], ""
    for block in text.split("\n\n"):
        while len(block) > limit:                  # a single huge block: fall back to a hard cut
            out.append(block[:limit]); block = block[limit:]
        if cur and len(cur) + 2 + len(block) > limit:
            out.append(cur); cur = block
        else:
            cur = f"{cur}\n\n{block}" if cur else block
    if cur:
        out.append(cur)
    return out


def tg_post(data):
    for attempt in range(3):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data, timeout=20)
        except requests.RequestException as e:
            log("telegram error", e); time.sleep(2); continue
        if r.status_code == 429:
            try:
                wait = float((r.json().get("parameters") or {}).get("retry_after", 5))
            except ValueError:
                wait = 5
            time.sleep(min(wait + 1, 60)); continue
        return r
    return None


def tg(text):
    """Alerts in Telegram HTML. Every chunk's reply is checked; if Telegram rejects the HTML,
    the chunk is re-sent as plain text so the alert is not lost."""
    if DRY_RUN or not (TG_TOKEN and TG_CHAT):
        print(plain(text)); return
    for chunk in chunks(text):
        r = tg_post({"chat_id": TG_CHAT, "text": chunk, "parse_mode": "HTML",
                     "disable_web_page_preview": True})
        if r is not None and r.status_code == 200:
            continue
        err = "no response" if r is None else f"{r.status_code} {r.text[:200]}"
        log("telegram HTML send failed:", err, "- re-sending as plain text")
        DIAG.setdefault("telegram", err)
        r = tg_post({"chat_id": TG_CHAT, "text": plain(chunk), "disable_web_page_preview": True})
        if r is None or r.status_code != 200:
            log("telegram plain send failed too:", "no response" if r is None else f"{r.status_code} {r.text[:200]}")


# ---------------------------------------------------------------- universe
def fetch_instr(name):
    r = requests.get(f"https://assets.upstox.com/market-quote/instruments/exchange/{name}.json.gz", timeout=90)
    r.raise_for_status()
    return json.loads(gzip.decompress(r.content))


NSE_IDX = {"nifty 50", "nifty bank", "nifty fin service", "nifty midcap select", "nifty next 50"}
BSE_IDX = {"sensex", "bankex"}


def build_universe():
    uni = {}  # instrument_key -> meta
    today_ms = int(time.time() * 1000)
    if SESSION == "MCX":
        best = {}
        for i in fetch_instr("MCX"):
            if i.get("segment") == "MCX_FO" and i.get("instrument_type") == "FUT" and i.get("expiry", 0) >= today_ms:
                u = i.get("underlying_symbol") or i["trading_symbol"]
                if u not in best or i["expiry"] < best[u]["expiry"]:
                    best[u] = i
        for u, i in best.items():
            uni[i["instrument_key"]] = {"sym": u, "tag": "MCX", "vol": True, "always": True}
        return uni
    nse, bse = fetch_instr("NSE"), fetch_instr("BSE")
    fno = {i["underlying_symbol"] for i in nse
           if i.get("segment") == "NSE_FO" and i.get("instrument_type") == "FUT"}
    nse_isin = set()
    for i in nse:
        seg, t = i.get("segment"), i.get("instrument_type")
        if seg == "NSE_EQ" and t == "EQ":
            nse_isin.add(i.get("isin"))
            s = i["trading_symbol"]
            uni[i["instrument_key"]] = {"sym": s, "tag": "F&O" if s in fno else "NSE", "vol": True}
        elif seg == "NSE_INDEX" and i["name"].lower() in NSE_IDX:
            uni[i["instrument_key"]] = {"sym": i["name"], "tag": "IDX", "vol": False, "always": True}
    for i in bse:
        seg = i.get("segment")
        if seg == "BSE_EQ" and i.get("isin") not in nse_isin:      # BSE-only names
            uni[i["instrument_key"]] = {"sym": i["trading_symbol"], "tag": "BSE", "vol": True}
        elif seg == "BSE_INDEX" and i["name"].lower() in BSE_IDX:
            uni[i["instrument_key"]] = {"sym": i["name"], "tag": "IDX", "vol": False, "always": True}
    uni.setdefault(REF_INDEX, {"sym": "Nifty 50", "tag": "IDX", "vol": False, "always": True})
    return uni


# ------------------------------------------------------------------ data
def quotes(keys):
    out = {}
    for i in range(0, len(keys), 500):
        j = get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys[i:i + 500])})
        if not (j or {}).get("data") and "quotes" not in DIAG:
            DIAG["quotes"] = str(j)[:220]
        for v in ((j or {}).get("data") or {}).values():
            out[v.get("instrument_token")] = v
        time.sleep(0.2)
    return out


def parse(candles):
    out = []
    for x in reversed(candles or []):
        out.append({"t": dt.datetime.fromisoformat(x[0]).astimezone(IST),
                    "o": x[1], "h": x[2], "l": x[3], "c": x[4], "v": x[5] or 0})
    return out


def intraday(key):
    j = get(f"/v3/historical-candle/intraday/{urlq(key, safe='')}/minutes/5")
    c = parse(((j or {}).get("data") or {}).get("candles"))
    if not c and "intraday" not in DIAG:
        DIAG["intraday"] = f"{key} -> {str(j)[:220]}"
    return c


def hist(key, unit, interval, frm, to):
    j = get(f"/v3/historical-candle/{urlq(key, safe='')}/{unit}/{interval}/{to}/{frm}")
    return parse(((j or {}).get("data") or {}).get("candles"))


def levels_from_months(ms, today):
    full = [m for m in ms if (m["t"].year, m["t"].month) != (today.year, today.month)]
    if not full:
        return []
    L = [("PM-H", full[-1]["h"]), ("PM-L", full[-1]["l"])]
    qs = dt.date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
    pq = [m for m in full if m["t"].date() < qs][-3:]
    if len(pq) == 3:
        L += [("PQ-H", max(m["h"] for m in pq)), ("PQ-L", min(m["l"] for m in pq))]
    y = full[-12:]
    L += [("Y-H", max(m["h"] for m in y)), ("Y-L", min(m["l"] for m in y))]
    return L


BASE_CACHE = {}


def baseline(key, today):
    """10 prior sessions of 5-min bars + monthly/quarterly/yearly levels; cached per day."""
    if key in BASE_CACHE:
        return BASE_CACHE[key]
    h = hist(key, "minutes", 5, today - dt.timedelta(days=21), today - dt.timedelta(days=1))
    days = sorted({b["t"].date() for b in h})[-10:]
    h = [b for b in h if b["t"].date() in days]
    ms = hist(key, "months", 1, today - dt.timedelta(days=400), today)
    BASE_CACHE[key] = {"hist": h, "levels": levels_from_months(ms, today)}
    return BASE_CACHE[key]


# --------------------------------------------------------------- scoring
def sgn(x):
    return (x > 0) - (x < 0)


def score(meta, today_bars, base, ref_chg):
    n = len(today_bars)
    if n < 2:
        return None
    hist_bars = base["hist"]
    p, last_t = today_bars[-1]["c"], today_bars[-1]["t"]
    day_open = today_bars[0]["o"]
    prev = [b for b in hist_bars if b["t"].date() < last_t.date()]
    pc = prev[-1]["c"] if prev else day_open
    chg = (p / pc - 1) * 100
    clues = {}

    # vol: today's cumulative volume vs same time-of-day average of prior sessions
    s = 0
    if meta["vol"] and hist_bars:
        tod = last_t.time()
        per_day = {}
        for b in hist_bars:
            if b["t"].time() <= tod:
                per_day[b["t"].date()] = per_day.get(b["t"].date(), 0) + b["v"]
        avg = sum(per_day.values()) / len(per_day) if per_day else 0
        cum = sum(b["v"] for b in today_bars)
        rv = cum / avg if avg else 0
        mag = 2 if rv >= 3 else 1 if rv >= 2 else 0
        s = mag * sgn(p - day_open)
    clues["vol"] = s

    # coil: break of prior 3h range (excluding last 15 min); 2 if the range was tight
    allb = hist_bars + today_bars
    win = allb[:-3][-36:]  # ~3 hours of 5-min bars before the last 15 min (spans yesterday early on)
    s = 0
    if len(win) >= 6:
        hi, lo = max(b["h"] for b in win), min(b["l"] for b in win)
        tight = (hi - lo) / lo * 100 <= (0.6 if meta["tag"] in ("IDX",) else 1.0)
        if p > hi:
            s = 2 if tight else 1
        elif p < lo:
            s = -2 if tight else -1
    clues["coil"] = s

    # flow: bar delta (close-location x volume) agrees with 30-min CVD
    s = 0
    if meta["vol"]:
        def delta(b):
            r = b["h"] - b["l"]
            return b["v"] * ((b["c"] - b["l"]) - (b["h"] - b["c"])) / r if r else 0
        last6 = today_bars[-6:]
        cvd, tv = sum(delta(b) for b in last6), sum(b["v"] for b in last6)
        d1 = delta(today_bars[-1])
        if cvd and d1 and sgn(cvd) == sgn(d1) and tv:
            s = sgn(cvd) * (2 if abs(cvd) / tv >= 0.25 else 1)
    clues["flow"] = s

    # rs: day move vs NIFTY (cash/F&O only)
    s = 0
    if ref_chg is not None and meta["tag"] != "IDX":
        rel = chg - ref_chg
        s = sgn(rel) * (2 if abs(rel) >= 2 else 1 if abs(rel) >= 1 else 0)
    clues["rs"] = s

    # orb: beyond first 15-minute range (2 = fresh break inside last 3 bars)
    s = 0
    if n >= 4:
        orb = today_bars[:3]
        oh, ol = max(b["h"] for b in orb), min(b["l"] for b in orb)
        if p > oh:
            idx = next((i for i in range(3, n) if today_bars[i]["c"] > oh), n - 1)
            s = 2 if idx >= n - 3 else 1
        elif p < ol:
            idx = next((i for i in range(3, n) if today_bars[i]["c"] < ol), n - 1)
            s = -2 if idx >= n - 3 else -1
    clues["orb"] = s

    # level: near / just crossed monthly, quarterly, yearly levels
    best = 0
    for _, L in base["levels"]:
        d = (p / L - 1) * 100
        if pc < L <= p and d <= 1.0:
            v = 2
        elif pc > L >= p and d >= -1.0:
            v = -2
        elif -0.3 <= d < 0 and pc < L:
            v = 1
        elif 0 < d <= 0.3 and pc > L:
            v = -1
        else:
            v = 0
        if abs(v) > abs(best):
            best = v
    clues["level"] = best

    clues["pos"] = 0  # plug-in slot for option-chain / gamma logic

    up = sum(v for v in clues.values() if v > 0)
    dn = -sum(v for v in clues.values() if v < 0)
    return {"clues": clues, "up": up, "dn": dn, "ltp": p, "chg": chg,
            "rel": None if ref_chg is None else chg - ref_chg}


# ------------------------------------------------------------ trade plan
def trade_plan(meta, up, allb, today_bars):
    """ATR/structure stop and R-multiple targets. R = distance to the 30-min swing,
    clamped between SL_ATR_MIN and SL_ATR_MAX x 5-min ATR(14)."""
    bars = allb[-15:]
    trs = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"]))
           for a, b in zip(bars, bars[1:])]
    atr = sum(trs) / len(trs) if trs else 0
    p = today_bars[-1]["c"]
    last6 = today_bars[-6:]
    swing = min(b["l"] for b in last6) if up else max(b["h"] for b in last6)
    risk = min(max(abs(p - swing), SL_ATR_MIN * atr), SL_ATR_MAX * atr)
    if risk <= 0:
        return None
    tick = 0.05 if meta["tag"] != "MCX" else 0.01
    rd = lambda x: round(round(x / tick) * tick, 2)
    d = 1 if up else -1
    return {"entry": rd(p), "sl": rd(p - d * risk), "risk_pct": risk / p * 100,
            "targets": [rd(p + d * risk * m) for m in TARGET_R]}


# ------------------------------------------------------------------ scan
SENT = set()   # underlyings already alerted today: never alert the same one twice


def esc(x):
    """Escape &, < and > for Telegram HTML (e.g. M&M, the F&O tag)."""
    return html.escape(str(x), quote=False)


def fmt(meta, r):
    side_up = r["up"] >= r["dn"]
    sc, opp = (r["up"], r["dn"]) if side_up else (r["dn"], r["up"])
    early = sc >= EARLY_SCORE and opp == 0
    icon = "🟢" if side_up else "🔴"
    label = ("EARLY " if early else "") + ("UP" if side_up else "DOWN")
    c = r["clues"]
    cl = " · ".join(f"{k} {v:+d}" if v else f"{k} ·" for k, v in c.items())
    rs = f" · rs {r['rel']:+.1f}" if r["rel"] is not None else ""
    pl = r.get("plan")
    plan = ""
    if pl:
        tg_ = " · ".join(f"T{i + 1} {t:.2f}" for i, t in enumerate(pl["targets"]))
        plan = (f"\nEntry ~{pl['entry']:.2f} · SL {pl['sl']:.2f} ({pl['risk_pct']:.2f}%)\n{tg_}")
    return (f"{icon} <b>{label}</b> · {esc(meta['sym'])} [{esc(meta['tag'])}]\n"
            f"Score {sc} ({r['up']}↑ {r['dn']}↓) · LTP {r['ltp']:.2f} · {r['chg']:+.2f}%{rs}\n{cl}{plan}")


def scan(uni, today):
    keys = list(uni)
    qs = quotes(keys)
    ref = qs.get(REF_INDEX)
    ref_chg = None
    if ref and ref.get("last_price") and ref.get("net_change") is not None:
        ref_chg = ref["net_change"] / (ref["last_price"] - ref["net_change"]) * 100
    cands = []
    for k, q in qs.items():
        m = uni.get(k)
        if not m or not q.get("last_price"):
            continue
        ltp, nc = q["last_price"], q.get("net_change") or 0
        prev = ltp - nc
        chg = nc / prev * 100 if prev else 0
        if m.get("always"):
            cands.append((1e9, k)); continue
        turn = (q.get("volume") or 0) * ltp / 1e7
        if turn < MIN_TURNOVER_CR:
            continue
        cands.append((abs(chg - (ref_chg or 0)), k))
    cands.sort(reverse=True)
    always = [k for s, k in cands if s >= 1e9]
    movers = [k for s, k in cands if s < 1e9][:TOP_N]
    picks = always + movers
    global SUMMARY
    hits, got_bars = [], 0
    for k in picks:
        m = uni[k]
        if m["sym"] in SENT:
            continue
        bars = [b for b in intraday(k) if b["t"].date() == today]
        time.sleep(0.04)
        if not bars:
            continue
        got_bars += 1
        base = baseline(k, today)
        r = score(m, bars, base, ref_chg)
        if not r:
            continue
        up_side = r["up"] >= r["dn"]
        sc, opp = (r["up"], r["dn"]) if up_side else (r["dn"], r["up"])
        if sc < MIN_SCORE or opp > MAX_OPPOSITE:
            continue
        r["plan"] = trade_plan(m, up_side, base["hist"] + bars, bars)
        hits.append((sc, m["sym"], fmt(m, r)))
    hits.sort(key=lambda x: -x[0])
    hits = hits[:15]
    SUMMARY = (f"universe {len(keys)} quoted {len(qs)} shortlist {len(picks)} "
               f"with-candles {got_bars} alerts {len(hits)} rate-limit-wait {upstox_rl.waited()}s")
    log(SUMMARY)
    if hits:
        stamp = dt.datetime.now(IST).strftime("%H:%M")
        tg(f"📡 <b>Early moves {SESSION}</b> · {stamp} IST\n\n" + "\n\n".join(h for _, _, h in hits)
           + "\n\n<i>Attention list, not advice. Stops/targets are ATR-based; size your own risk.</i>")
        SENT.update(sym for _, sym, _ in hits)
    return got_bars


def main():
    uni = build_universe()
    log(f"session {SESSION}, instruments {len(uni)}")
    now = dt.datetime.now(IST)
    today = now.date()
    if today.weekday() >= 5:
        status("Scanner: weekend, nothing to do"); return
    start = dt.datetime.combine(today, dt.time(*START), IST)
    end = dt.datetime.combine(today, dt.time(*END), IST)
    if now > end:
        log(f"started {now:%H:%M} IST, after stop time {end:%H:%M}; nothing to do"); return
    if now < start - dt.timedelta(minutes=45):        # don't sit on a runner for hours waiting
        log(f"started {now:%H:%M} IST, too early for {start:%H:%M}; nothing to do"); return
    status(f"▶️ Scanner started: {SESSION}, {len(uni)} instruments, stop {end:%H:%M} IST, dry_run={int(DRY_RUN)}")
    first = True
    while True:
        now = dt.datetime.now(IST)
        if now > end:
            status(f"⏹ Stop time {end:%H:%M} IST reached")
            break
        if now < start:
            time.sleep(min(30, (start - now).total_seconds())); continue
        got = scan(uni, today)
        if first:
            first = False
            status(f"First scan {now:%H:%M}: {SUMMARY}" + (f"\nDiag: {DIAG}" if DIAG else ""))
        if got == 0 and now > start + dt.timedelta(minutes=15):
            status(f"⏹ No candles today (holiday, closed, or API issue). {SUMMARY}\nDiag: {DIAG}")
            break
        nxt = (now.minute // SCAN_EVERY_MIN + 1) * SCAN_EVERY_MIN
        wake = now.replace(minute=0, second=15, microsecond=0) + dt.timedelta(minutes=nxt)
        time.sleep(max(5, (wake - dt.datetime.now(IST)).total_seconds()))
    log("done")


if __name__ == "__main__":
    main()
