"""Daily first-hour backtest of the current-week high/low breakouts and breakdowns.

For one trading day (default: today, IST): every current-week-high BREAKOUT and week-low BREAKDOWN
alert of that day (state_cur.json "sent") is replayed on Upstox 1-minute candles with the levels the
scanner used (levels_cur.json). Only breaks in the first hour (09:15-10:15 IST) count.
  break time  the first 1-minute close at least 0.1 ATR beyond the level (the alert's threshold)
  plan        as the alerts (stops.py): stop = the nearest of week high, month high and the previous
              day's last 4h candle high + 1 point (breakouts: lows - 1 point); the old ATR stop only
              if none is on the stop side. T1 = 1R, T2 = 2R. A minute that reaches both the stop and
              a target counts as the stop. Breaks more than 1 ATR past the level (the scanner plans a
              retest) are skipped.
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
import stops

IST = ZoneInfo("Asia/Kolkata")
STATS = os.path.join(ROOT, "backtest", "daily_stats.json")
FIRST_TO = "10:15"
SLOTS = [("09:15-09:30", "00:00", "09:30"), ("09:30-10:00", "09:30", "10:00"), ("10:00-10:15", "10:00", FIRST_TO)]
FIELDS = ["n", "win", "t1", "t2", "sl", "close_r", "back30", "back60", "opp30", "opp60", "risk"]
STOP_RULE = 2                 # 1 = ATR stops (before 24 Dec); 2 = week/month/4h high/low +/- 1 point
NIFTY = "NSE_INDEX|Nifty 50"
SENSEX = "BSE_INDEX|SENSEX"
GAP_PCT = 0.3                 # Nifty open vs previous close: beyond +/- this is a gap up / gap down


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
                    "atr": x["atr"], "lv": x["lv"], "h4": x.get("h4")})
    return out


def candles(key, day, with_h4=False):
    """The day's 1-minute candles [(time, high, low, close)]; with_h4 also the previous trading day's
    last 4h candle (past days: from the same call, which then covers the week before; today: one
    more call)."""
    k = quote(key, safe="")
    today = day == dt.datetime.now(IST).date().isoformat()
    frm = (dt.date.fromisoformat(day) - dt.timedelta(days=7)).isoformat() if with_h4 and not today else day
    url = (f"{hl_current.UP}/historical-candle/intraday/{k}/1minute" if today
           else f"{hl_current.UP}/historical-candle/{k}/1minute/{day}/{frm}")
    raw = sorted((dt.datetime.fromisoformat(x[0]), x[1], x[2], x[3], x[4]) for x in hl_current.uget(url)["data"]["candles"])
    c = [(t, h, lo, cl) for t, _o, h, lo, cl in raw if str(t.date()) == day]
    if not with_h4:
        return c
    if today:
        return c, stops.prev_day_h4(key, dt.date.fromisoformat(day), hl_current.uget, hl_current.UP)
    b = stops.blocks([x for x in raw if str(x[0].date()) < day], stops.open_min(key))
    if not b:
        return c, None
    (d0, n), (h, lo) = max(b.items())
    m = stops.open_min(key) + n * stops.BLOCK
    return c, {"H": h, "L": lo, "at": f"{d0:%d-%b} {m // 60:02d}:{m % 60:02d}"}


def index_day(key, day):
    """(previous close, open, close) of an index on day, or None."""
    k = quote(key, safe="")
    frm = (dt.date.fromisoformat(day) - dt.timedelta(days=12)).isoformat()
    daily = hl_current.uget(f"{hl_current.UP}/historical-candle/{k}/day/{day}/{frm}")["data"]["candles"]
    daily = sorted((x[0][:10], x[1], x[4]) for x in daily)
    prev = [x for x in daily if x[0] < day]
    row = next((x for x in daily if x[0] == day), None)
    if row:
        o, c = row[1], row[2]
    else:                                            # today: the daily candle may not be out yet
        m = sorted(x for x in hl_current.uget(f"{hl_current.UP}/historical-candle/intraday/{k}/1minute")
                   ["data"]["candles"] if x[0][:10] == day and x[0][11:16] < "15:30")
        o, c = (m[0][1], m[-1][4]) if m else (None, None)
    if not prev or not o or not c:
        return None
    return prev[-1][2], o, c


def market(day):
    """The day's pre-open sentiment and direction, saved with its counts so the totals can be split by
    kind of day. Pre-open: Nifty 50 and Sensex open (set by the 09:00-09:08 pre-open session) vs the
    previous close, bullish if their average is up, bearish if down. Day: Nifty close vs open."""
    n, x = index_day(NIFTY, day), None
    if not n:
        return None
    try:
        x = index_day(SENSEX, day)
    except Exception as ex:
        print("sensex data failed", repr(ex)[:100])
    pc, o, c = n
    gap = (o / pc - 1) * 100
    sgap = (x[1] / x[0] - 1) * 100 if x else None
    avg = (gap + sgap) / 2 if sgap is not None else gap
    return {"gap_pct": round(gap, 2), "sensex_gap_pct": None if sgap is None else round(sgap, 2),
            "change_pct": round((c / pc - 1) * 100, 2),
            "gap": "up" if gap >= GAP_PCT else "down" if gap <= -GAP_PCT else "flat",
            "preopen": "bullish" if avg > 0 else "bearish",
            "day": "up" if c > o else "down"}


def replay(e, c, h4=None):
    """The trade a first-hour break would have given, or None."""
    d = 1 if e["side"] == "long" else -1
    lvl, opp, atr = (e["WH"], e["WL"], e["atr"]) if d == 1 else (e["WL"], e["WH"], e["atr"])
    i = next((j for j, x in enumerate(c) if d * (x[3] - lvl) >= 0.1 * atr), None)
    if i is None or c[i][0].strftime("%H:%M") >= FIRST_TO or abs(c[i][3] - lvl) > atr:
        return None
    t, entry = c[i][0], c[i][3]
    got = stops.plan(d, entry, stops.stop_levels(e.get("lv") or {}, d), h4, stops.point(e["key"], entry))
    if got:
        sl, src = got[0][1], got[1][0][0].split(" ")[0]   # Week / Month / Prev / 4h
    else:
        sl = lvl - d * 0.25 * atr
        sl = min(sl, entry - 0.5 * atr) if d == 1 else max(sl, entry + 0.5 * atr)
        sl = max(sl, entry - 1.5 * atr) if d == 1 else min(sl, entry + 1.5 * atr)
        src = "ATR"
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
    out = {"side": e["side"], "time": t.strftime("%H:%M"), "key": e["key"], "risk": r / entry * 100, "src": src,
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
                a[f] += r[f] if f in ("close_r", "risk") else int(r[f])
    return agg


def line(a, label, full=False):
    n = a["n"]
    p = lambda f: f"{a[f] / n * 100:.0f}%"
    s = f"{label}: {n} · win {p('win')} · stopped {p('sl')} · held to 15:20 {a['close_r'] / n:+.2f}R"
    if a.get("risk"):
        s += f" · SL {a['risk'] / n:.2f}% away"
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
    if agg.get("_stop_src"):
        lines.append("Stops set by: " + ", ".join(f"{k} {v}" for k, v in sorted(agg["_stop_src"].items(), key=lambda x: -x[1])))
    mk = agg.get("_market")
    if mk:
        sx = f", Sensex {mk['sensex_gap_pct']:+.2f}%" if mk.get("sensex_gap_pct") is not None else ""
        lines.append(f"Pre-open: {mk.get('preopen', '?')} (Nifty opened {mk['gap_pct']:+.2f}%{sx}); "
                     f"Nifty closed {mk['change_pct']:+.2f}% ({mk['day']} day: close vs open)")
    old = [x for x in sorted(stats) if stats[x].get("_stop_rule") != STOP_RULE]
    days = [x for x in sorted(stats) if x not in old]       # totals only for days with today's stops

    def total(ds, side, b):
        tot = dict.fromkeys(FIELDS, 0)
        for dday in ds:
            for f in FIELDS:
                tot[f] += stats[dday].get(side, {}).get(b, {}).get(f, 0)
        return tot
    lines.append(f"\nSince {days[0]} ({len(days)} day{'s' if len(days) != 1 else ''}):")
    for side in ("short", "long"):
        for b in ["all"] + [s for s, _, _ in SLOTS]:
            tot = total(days, side, b)
            if tot["n"]:
                label = names[side][0].split(" (")[0] + ("" if b == "all" else f" {b}")
                lines.append(("" if b == "all" else "  ") + line(tot, label))
    for what, field, kinds in (("pre-open sentiment", "preopen", ("bearish", "bullish")),
                               ("opening gap", "gap", ("down", "flat", "up")), ("day", "day", ("down", "up"))):
        lines.append(f"\nBy {what} (Nifty{'/Sensex' if field == 'preopen' else ''}, since {days[0]}):")
        for kind in kinds:
            ds = [x for x in days if (stats[x].get("_market") or {}).get(field) == kind]
            if not ds:
                continue
            parts = []
            for side, word in (("short", "breakdowns"), ("long", "breakouts")):
                a, early = total(ds, side, "all"), total(ds, side, SLOTS[0][0])
                if a["n"]:
                    parts.append(f"{word} win {a['win'] / a['n'] * 100:.0f}% of {a['n']}"
                                 + (f" (09:15-09:30 {early['win'] / early['n'] * 100:.0f}% of {early['n']}, "
                                    f"{early['close_r'] / early['n']:+.2f}R)" if early["n"] else ""))
            label = {"gap": f"Gap {kind}", "preopen": f"{kind.capitalize()} pre-open"}.get(field, f"{kind.capitalize()} days")
            lines.append(f"  {label} ({len(ds)}d): " + "; ".join(parts))
    if old:
        lines.append(f"\n({len(old)} day(s) recorded with the old ATR stops left out of the totals: "
                     f"{', '.join(old)}; run the backtest again for them)")
    lost = [x for x in days if "preopen" not in (stats[x].get("_market") or {})]
    if lost:
        lines.append(f"  (Nifty data missing for {len(lost)} day(s), not split)")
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
            c, h4 = (candles(e["key"], day), e["h4"]) if e.get("h4") else candles(e["key"], day, with_h4=True)
            r = replay(e, c, h4)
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
    stats[day]["_stop_rule"] = STOP_RULE
    src = {}
    for r in rows:
        src[r["src"]] = src.get(r["src"], 0) + 1
    stats[day]["_stop_src"] = src                    # which level set the stop, for the message
    for dday in [day] + [x for x in stats if x != day and "preopen" not in (stats[x].get("_market") or {})]:
        try:                                         # also fills days saved before this split existed
            mk = market(dday)
            if mk:
                stats[dday]["_market"] = mk
        except Exception as ex:
            print("nifty data failed", dday, repr(ex)[:120])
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
