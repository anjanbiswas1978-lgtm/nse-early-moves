"""Daily first-hour backtest of the current-week high/low breakouts and breakdowns.

For one trading day (default: today, IST): every current-week-high BREAKOUT and week-low BREAKDOWN
alert of that day (state_cur.json "sent") is replayed on Upstox 1-minute candles with the levels the
scanner used (levels_cur.json). Only breaks in the first hour (09:15-10:15 IST) count.
  break time  the first 1-minute close at least 0.1 ATR beyond the level (the alert's threshold)
  plan        as hl_current.breakout_plan: stop 0.25 ATR behind the level but 0.5-1.5 ATR from the
              entry; T1 = 1R, T2 = 2R. A minute that reaches both the stop and a target counts as
              the stop. Breaks more than 1 ATR past the level (the scanner plans a retest) are skipped.
  win         T1 reached before the stop, or in profit at 15:20
The day's counts are added to backtest/daily_stats.json and a summary with the running totals
is sent to Telegram. Run by the "backtest" workflow, which HL live starts after the close.
Usage: python backtest/daily.py [YYYY-MM-DD]   (past days read the state from git history)."""
import json, os, subprocess, sys, time, datetime as dt
from urllib.parse import quote
from zoneinfo import ZoneInfo
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import hl_current

IST = ZoneInfo("Asia/Kolkata")
STATS = os.path.join(ROOT, "backtest", "daily_stats.json")
FIRST_TO = "10:15"
SLOTS = [("09:15-09:30", "00:00", "09:30"), ("09:30-10:00", "09:30", "10:00"), ("10:00-10:15", "10:00", FIRST_TO)]
FIELDS = ["n", "win", "t1", "t2", "sl", "close_r", "back30", "back60", "opp30", "opp60"]


def file_on(day, name):
    """name as committed at the end of day (IST), or the working copy for today."""
    if day == dt.datetime.now(IST).date().isoformat():
        return json.load(open(os.path.join(ROOT, name)))
    end = (dt.datetime.fromisoformat(day) + dt.timedelta(days=1)).replace(tzinfo=IST).isoformat()
    sha = subprocess.check_output(["git", "rev-list", "-1", f"--before={end}", "HEAD", "--", name],
                                  cwd=ROOT, text=True).strip()
    return json.loads(subprocess.check_output(["git", "show", f"{sha}:{name}"], cwd=ROOT, text=True))


def events(day):
    st, lv = file_on(day, "state_cur.json"), file_on(day, "levels_cur.json")
    if st.get("date") != day or lv.get("date") != day:
        print(f"no state/levels for {day} (state {st.get('date')}, levels {lv.get('date')})")
        return []
    key_of = {v: k for k, v in lv["labels"].items()}
    out = []
    for k, kinds in st.get("sent", {}).items():
        name, lvname, _ = k.rsplit("|", 2)
        side = {"WL": ("BREAKDOWN", "short"), "WH": ("BREAKOUT", "long")}.get(lvname)
        key = key_of.get(name)
        if not side or side[0] not in kinds or key not in lv["levels"]:
            continue
        x = lv["levels"][key]
        out.append({"key": key, "name": name, "side": side[1], "WL": x["lv"]["WL"], "WH": x["lv"]["WH"],
                    "atr": x["atr"]})
    return out


def candles(key, day):
    k = quote(key, safe="")
    url = (f"{hl_current.UP}/historical-candle/intraday/{k}/1minute"
           if day == dt.datetime.now(IST).date().isoformat()
           else f"{hl_current.UP}/historical-candle/{k}/1minute/{day}/{day}")
    c = hl_current.uget(url)["data"]["candles"]
    return sorted((dt.datetime.fromisoformat(x[0]), x[2], x[3], x[4]) for x in c if x[0][:10] == day)


def replay(e, c):
    """The trade a first-hour break would have given, or None."""
    d = 1 if e["side"] == "long" else -1
    lvl, opp, atr = (e["WH"], e["WL"], e["atr"]) if d == 1 else (e["WL"], e["WH"], e["atr"])
    i = next((j for j, x in enumerate(c) if d * (x[3] - lvl) >= 0.1 * atr), None)
    if i is None or c[i][0].strftime("%H:%M") >= FIRST_TO or abs(c[i][3] - lvl) > atr:
        return None
    t, entry = c[i][0], c[i][3]
    sl = lvl - d * 0.25 * atr
    sl = min(sl, entry - 0.5 * atr) if d == 1 else max(sl, entry + 0.5 * atr)
    sl = max(sl, entry - 1.5 * atr) if d == 1 else min(sl, entry + 1.5 * atr)
    r = abs(entry - sl); t1, t2 = entry + d * r, entry + d * 2 * r
    res, hit1 = None, False
    day_c = [x for x in c if x[0].strftime("%H:%M") <= "15:20"]
    for x in c[i + 1:]:
        if x[0].strftime("%H:%M") > "15:20":
            break
        if (d == 1 and x[2] <= sl) or (d == -1 and x[1] >= sl):
            res = "SL"; break
        if (d == 1 and x[1] >= t2) or (d == -1 and x[2] <= t2):
            res = "T2"; break
        if (d == 1 and x[1] >= t1) or (d == -1 and x[2] <= t1):
            hit1 = True
    close_r = d * (day_c[-1][3] - entry) / r
    out = {"side": e["side"], "time": t.strftime("%H:%M"), "key": e["key"],
           "t1": hit1 or res == "T2", "t2": res == "T2", "sl": res == "SL" and not hit1,
           "close_r": close_r}
    out["win"] = out["t1"] or (res is None and close_r > 0)
    for m in (30, 60):
        w = [x for x in c[i + 1:] if x[0] <= t + dt.timedelta(minutes=m)]
        out[f"back{m}"] = any((x[2] <= lvl) if d == 1 else (x[1] >= lvl) for x in w)
        out[f"opp{m}"] = any((x[2] <= opp) if d == 1 else (x[1] >= opp) for x in w)
    return out


def aggregate(rows):
    """{side: {bucket: {field: count or sum}}}"""
    agg = {}
    for r in rows:
        buckets = ["all"] + [s for s, a, b in SLOTS if a <= r["time"] < b]
        if not r["key"].startswith("NSE_EQ"):
            buckets.append("indices+MCX")
        for b in buckets:
            a = agg.setdefault(r["side"], {}).setdefault(b, dict.fromkeys(FIELDS, 0))
            a["n"] += 1
            for f in FIELDS[1:]:
                a[f] += r[f] if f == "close_r" else int(r[f])
    return agg


def line(a, label, full=False):
    n = a["n"]
    p = lambda f: f"{a[f] / n * 100:.0f}%"
    s = f"{label}: {n} · win {p('win')} · stopped {p('sl')} · held to 15:20 {a['close_r'] / n:+.2f}R"
    if full:
        s += f" · T1 {p('t1')} · T2 {p('t2')}"
    return s


def message(day, agg, stats):
    names = {"short": ("Breakdowns (week low)", "week high"), "long": ("Breakouts (week high)", "week low")}
    lines = [f"📊 First-hour backtest {day} (week high/low breaks, 09:15-{FIRST_TO})"]
    for side in ("short", "long"):
        title, opp = names[side]
        a = agg.get(side, {})
        if not a:
            lines.append(f"{title}: none")
            continue
        lines.append(line(a["all"], title, full=True))
        for b in [s for s, _, _ in SLOTS] + ["indices+MCX"]:
            if b in a:
                lines.append("  " + line(a[b], b))
        al = a["all"]
        lines.append(f"  within 60 min: back through the level {al['back60'] / al['n'] * 100:.0f}%, "
                     f"{opp} hit {al['opp60'] / al['n'] * 100:.0f}%")
    days = sorted(stats)
    lines.append(f"\nSince {days[0]} ({len(days)} day{'s' if len(days) != 1 else ''}):")
    for side in ("short", "long"):
        for b in ["all"] + [s for s, _, _ in SLOTS]:
            tot = dict.fromkeys(FIELDS, 0)
            for dday in days:
                for f in FIELDS:
                    tot[f] += stats[dday].get(side, {}).get(b, {}).get(f, 0)
            if tot["n"]:
                label = names[side][0].split(" (")[0] + ("" if b == "all" else f" {b}")
                lines.append(("" if b == "all" else "  ") + line(tot, label))
    lines.append("Win = T1 before the stop, or in profit at 15:20. No costs included.")
    return "\n".join(lines)


def main():
    day = sys.argv[1] if len(sys.argv) > 1 else dt.datetime.now(IST).date().isoformat()
    ev = events(day)
    print(f"{day}: {len(ev)} week-level breakout/breakdown alerts")
    if not ev:
        return
    rows, errors = [], 0
    for n, e in enumerate(ev):
        if n % 200 == 0:
            print(f"{n}/{len(ev)} fetched", flush=True)
        try:
            r = replay(e, candles(e["key"], day))
        except Exception as ex:
            errors += 1
            print("fetch failed", e["name"], repr(ex)[:120])
            continue
        if r:
            rows.append(r)
    print(f"{len(rows)} first-hour breaks, {errors} fetch errors")
    if not rows or errors > len(ev) // 2:
        print("too little data, nothing recorded")
        sys.exit(1 if errors else 0)
    stats = json.load(open(STATS)) if os.path.exists(STATS) else {}
    stats[day] = aggregate(rows)
    with open(STATS, "w") as f:
        json.dump(dict(sorted(stats.items())), f, indent=1)
    text = message(day, stats[day], stats)
    print(text)
    for attempt in range(3):
        if hl_current.post(text):
            break
        time.sleep(10)
    else:
        print("telegram send failed")


if __name__ == "__main__":
    main()
