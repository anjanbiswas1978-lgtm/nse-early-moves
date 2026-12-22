"""Backtest: after each current-week-low BREAKDOWN alert of one day, did the price breach the
current WEEK HIGH within 30 / 60 minutes? Also: did it climb back above the broken week low
(a failed breakdown), and how far did it follow through?

Input: backtest/events_<day>.json, the day's week-low breakdown alerts (from state_cur.json) with
the levels the scanner used (levels_cur.json): key, name, WL, WH, atr.
The breakdown time is the first 1-minute close at or below WL - 0.1 ATR (the alert's own threshold)."""
import json, os, sys, time, datetime as dt
from urllib.parse import quote
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # repo root
import hl_current

IST = ZoneInfo("Asia/Kolkata")
day = sys.argv[1]
events = json.load(open(f"backtest/events_{day}.json"))
today = dt.datetime.now(IST).date().isoformat()


def candles(key):
    k = quote(key, safe="")
    url = (f"{hl_current.UP}/historical-candle/intraday/{k}/1minute" if day == today
           else f"{hl_current.UP}/historical-candle/{k}/1minute/{day}/{day}")
    c = hl_current.uget(url)["data"]["candles"]
    return sorted((dt.datetime.fromisoformat(x[0]), x[2], x[3], x[4]) for x in c if x[0][:10] == day)


rows, errors = [], 0
t0 = time.time()
for n, e in enumerate(events):
    try:
        c = candles(e["key"])
    except Exception as ex:
        errors += 1
        print("fetch failed", e["name"], repr(ex)[:120])
        continue
    thr = e["WL"] - 0.1 * e["atr"]
    i = next((j for j, x in enumerate(c) if x[3] <= thr), None)
    if i is None:
        continue
    t, entry = c[i][0], c[i][3]
    out = {"name": e["name"], "key": e["key"], "time": t.strftime("%H:%M"), "entry": entry,
           "WL": e["WL"], "WH": e["WH"], "atr": e["atr"]}
    for m in (30, 60):
        w = [x for x in c[i + 1:] if x[0] <= t + dt.timedelta(minutes=m)]
        hi = max((x[1] for x in w), default=entry); lo = min((x[2] for x in w), default=entry)
        out[f"wh_{m}"] = hi >= e["WH"]
        out[f"reclaim_{m}"] = hi >= e["WL"]
        out[f"down_{m}"] = (entry - lo) / e["atr"]          # follow-through, in ATR
        out[f"up_{m}"] = (hi - entry) / e["atr"]             # adverse move, in ATR
    out["close_atr"] = (entry - c[-1][3]) / e["atr"]         # day close vs entry, + = in favour of a short
    rows.append(out)
    if n % 200 == 0:
        print(f"{n}/{len(events)} done, {time.time() - t0:.0f}s")

print(f"\n=== {day}: {len(events)} week-low breakdown alerts, {len(rows)} confirmed in 1-minute data, "
      f"{errors} fetch errors ===")


def report(rs, label):
    if not rs:
        return
    n = len(rs)
    pct = lambda f: f"{sum(1 for r in rs if f(r)) / n * 100:.0f}%"
    avg = lambda k: sum(r[k] for r in rs) / n
    print(f"\n{label}: {n} breakdowns")
    for m in (30, 60):
        print(f"  within {m} min: week high breached {pct(lambda r: r[f'wh_{m}'])}, "
              f"back above the week low {pct(lambda r: r[f'reclaim_{m}'])}, "
              f"avg further fall {avg(f'down_{m}'):.2f} ATR, avg bounce {avg(f'up_{m}'):.2f} ATR")
    print(f"  day close below the entry: {pct(lambda r: r['close_atr'] > 0)}, avg {avg('close_atr'):+.2f} ATR")


report(rows, "All")
report([r for r in rows if r["time"] < "09:45"], "Breakdown 09:15-09:45")
report([r for r in rows if "09:45" <= r["time"] < "10:15"], "Breakdown 09:45-10:15")
report([r for r in rows if r["time"] >= "10:15"], "Breakdown after 10:15")
for seg in ("NSE_EQ", "NSE_INDEX", "BSE_INDEX", "MCX_FO"):
    report([r for r in rows if r["key"].startswith(seg)], f"Segment {seg}")
hit = [r for r in rows if r["wh_60"]]
print(f"\nWeek high breached within 60 min ({len(hit)}):")
for r in sorted(hit, key=lambda r: r["time"])[:60]:
    print(f"  {r['time']} {r['name']}: entry {r['entry']} WL {r['WL']} WH {r['WH']}")
json.dump(rows, open(f"backtest/results_{day}.json", "w"))
