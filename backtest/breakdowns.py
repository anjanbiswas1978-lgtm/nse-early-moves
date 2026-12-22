"""Backtest: current-week-high BREAKOUT and week-low BREAKDOWN alerts in the first hour after the
open (09:15-10:15 IST). For each: did the scanner's own trade plan win (T1 / T2 before the stop),
and did the price breach the opposite week level within 30 / 60 minutes?

Input: backtest/events_<day>.json, the day's week-level breakout/breakdown alerts (from
state_cur.json) with the levels the scanner used (levels_cur.json): key, name, side, WL, WH, atr.
Breakout time: the first 1-minute close at least 0.1 ATR beyond the level (the alert's threshold).
Plan as in hl_current.breakout_plan: stop 0.25 ATR behind the level but at least 0.5 ATR (at most
1.5 ATR) from the entry; T1 = 1R, T2 = 2R. A minute that reaches both the stop and a target counts
as the stop. Trades still open at 15:20 close there."""
import json, os, sys, time, datetime as dt
from urllib.parse import quote
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # repo root
import hl_current

IST = ZoneInfo("Asia/Kolkata")
day = sys.argv[1]
FIRST_TO = "10:15"               # only breakouts in the first hour
events = json.load(open(f"backtest/events_{day}.json"))
today = dt.datetime.now(IST).date().isoformat()


def candles(key):
    k = quote(key, safe="")
    url = (f"{hl_current.UP}/historical-candle/intraday/{k}/1minute" if day == today
           else f"{hl_current.UP}/historical-candle/{k}/1minute/{day}/{day}")
    c = hl_current.uget(url)["data"]["candles"]
    return sorted((dt.datetime.fromisoformat(x[0]), x[2], x[3], x[4]) for x in c if x[0][:10] == day)


def plan(d, lvl, last, atr):
    sl = lvl - d * 0.25 * atr
    sl = min(sl, last - 0.5 * atr) if d == 1 else max(sl, last + 0.5 * atr)
    sl = max(sl, last - 1.5 * atr) if d == 1 else min(sl, last + 1.5 * atr)
    r = abs(last - sl)
    return sl, last + d * r, last + d * 2 * r, r


rows, errors, extended, later = [], 0, 0, 0
t0 = time.time()
for n, e in enumerate(events):
    if n % 200 == 0:
        print(f"{n}/{len(events)} fetched, {time.time() - t0:.0f}s", flush=True)
    try:
        c = candles(e["key"])
    except Exception as ex:
        errors += 1
        print("fetch failed", e["name"], repr(ex)[:120])
        continue
    d = 1 if e["side"] == "long" else -1
    lvl, opp = (e["WH"], e["WL"]) if d == 1 else (e["WL"], e["WH"])
    i = next((j for j, x in enumerate(c) if d * (x[3] - lvl) >= 0.1 * e["atr"]), None)
    if i is None:
        continue
    t, entry = c[i][0], c[i][3]
    if t.strftime("%H:%M") >= FIRST_TO:
        later += 1
        continue
    if abs(entry - lvl) > e["atr"]:              # the scanner plans a retest here, not a chase
        extended += 1
        continue
    sl, t1, t2, r = plan(d, lvl, entry, e["atr"])
    out = {"name": e["name"], "key": e["key"], "side": e["side"], "time": t.strftime("%H:%M"),
           "entry": entry, "sl": sl, "t1": t1, "t2": t2}
    res, hit1 = None, False
    for x in c[i + 1:]:
        if x[0].strftime("%H:%M") > "15:20":
            break
        hi, lo = x[1], x[2]
        if (d == 1 and lo <= sl) or (d == -1 and hi >= sl):
            res = "T1 then SL" if hit1 else "SL"         # after T1 the paper trader moves SL to entry;
            break                                        # here: counted as a T1 win either way
        if (d == 1 and hi >= t2) or (d == -1 and lo <= t2):
            res = "T2"; break
        if (d == 1 and hi >= t1) or (d == -1 and lo <= t1):
            hit1 = True
    last = [x for x in c if x[0].strftime("%H:%M") <= "15:20"][-1][3]
    out["result"] = res or ("T1, open at 15:20" if hit1 else "open at 15:20")
    out["win"] = hit1 or res == "T2" or (res is None and d * (last - entry) > 0)
    out["t1"] = hit1 or res == "T2"
    out["t2"] = res == "T2"
    out["close_r"] = d * (last - entry) / r
    for m in (30, 60):
        w = [x for x in c[i + 1:] if x[0] <= t + dt.timedelta(minutes=m)]
        out[f"opp_{m}"] = any((x[2] <= opp) if d == 1 else (x[1] >= opp) for x in w)
        out[f"back_{m}"] = any((x[2] <= lvl) if d == 1 else (x[1] >= lvl) for x in w)
    rows.append(out)

print(f"\n=== {day}: {len(events)} week-level breakout/breakdown alerts; first-hour breaks in 1-minute "
      f"data: {len(rows)} (+{extended} gapped > 1 ATR past the level, skipped); {later} broke after "
      f"{FIRST_TO}; {errors} fetch errors ===")


def report(rs, label):
    if not rs:
        print(f"\n{label}: none")
        return
    n = len(rs)
    pct = lambda f: f"{sum(1 for r in rs if f(r)) / n * 100:.0f}%"
    opp = "week low" if rs[0]["side"] == "long" else "week high"
    print(f"\n{label}: {n} trades")
    print(f"  T1 reached before the stop: {pct(lambda r: r['t1'])} · T2 reached: {pct(lambda r: r['t2'])} · "
          f"stopped before T1: {pct(lambda r: r['result'] == 'SL')}")
    print(f"  winners (T1, or in profit at 15:20): {pct(lambda r: r['win'])} · "
          f"avg 15:20 result if held all day {sum(r['close_r'] for r in rs) / n:+.2f}R")
    for m in (30, 60):
        print(f"  within {m} min: back through the broken level {pct(lambda r: r[f'back_{m}'])}, "
              f"{opp} breached {pct(lambda r: r[f'opp_{m}'])}")


for side, word in (("short", "Breakdowns (week low)"), ("long", "Breakouts (week high)")):
    s = [r for r in rows if r["side"] == side]
    report(s, f"{word}, 09:15-{FIRST_TO}")
    report([r for r in s if r["time"] < "09:30"], f"{word}, 09:15-09:30")
    report([r for r in s if "09:30" <= r["time"] < "10:00"], f"{word}, 09:30-10:00")
    report([r for r in s if "10:00" <= r["time"] < FIRST_TO], f"{word}, 10:00-{FIRST_TO}")
    report([r for r in s if not r["key"].startswith("NSE_EQ")], f"{word}, indices and MCX only")
json.dump(rows, open(f"backtest/results_{day}.json", "w"))
