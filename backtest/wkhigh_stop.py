"""One-off: week-low breakdowns that broke before 09:30 IST, short at the break with the stop 1 point
above the week high. Reports how often the stop is hit and the result if the short is closed 30 min,
60 min after entry or at 15:20. Usage: python backtest/wkhigh_stop.py YYYY-MM-DD"""
import importlib.util, os, sys, datetime as dt
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("daily", os.path.join(HERE, "daily.py"))
daily = importlib.util.module_from_spec(spec); spec.loader.exec_module(daily)
CUT = "09:30"


def trade(e, c):
    i = next((j for j, x in enumerate(c) if x[3] <= e["WL"] - 0.1 * e["atr"]), None)
    if i is None or c[i][0].strftime("%H:%M") >= CUT:
        return None
    t0, entry, stop = c[i][0], c[i][3], e["WH"] + 1
    risk = stop - entry
    out = {"key": e["key"], "time": t0.strftime("%H:%M"), "risk_pct": risk / entry * 100,
           "gap": e["WL"] - entry > e["atr"]}
    for label, until in (("30m", t0 + dt.timedelta(minutes=30)), ("60m", t0 + dt.timedelta(minutes=60)),
                         ("1520", t0.replace(hour=15, minute=20))):
        w = [x for x in c[i + 1:] if x[0] <= until]
        hit = next((x for x in w if x[1] >= stop), None)
        exit_ = stop if hit else (w[-1][3] if w else entry)
        out[label] = {"stopped": hit is not None, "pct": (entry - exit_) / entry * 100,
                      "r": (entry - exit_) / risk,
                      "best_pct": max([(entry - x[2]) / entry * 100 for x in w] or [0])}
    return out


def report(rows, title):
    n = len(rows)
    if not n:
        print(f"{title}: none"); return
    avg = lambda f: sum(f(r) for r in rows) / n
    print(f"\n{title}: {n} shorts · stop (week high + 1) on average {avg(lambda r: r['risk_pct']):.2f}% above entry")
    for label, name in (("30m", "close after 30 min"), ("60m", "close after 60 min"), ("1520", "close at 15:20")):
        s = [r[label] for r in rows]
        print(f"  {name}: stopped {sum(x['stopped'] for x in s) / n * 100:.1f}% · in profit "
              f"{sum(x['pct'] > 0 for x in s) / n * 100:.0f}% · avg {sum(x['pct'] for x in s) / n:+.2f}% "
              f"({sum(x['r'] for x in s) / n:+.2f}R) · avg best move {sum(x['best_pct'] for x in s) / n:.2f}%")


def main():
    day = sys.argv[1]
    ev = [e for e in daily.events(day) if e["side"] == "short"]
    print(f"{day}: {len(ev)} week-low breakdown alerts")
    rows, err = [], 0
    for n, e in enumerate(ev):
        if n % 200 == 0:
            print(f"{n}/{len(ev)}", flush=True)
        try:
            r = trade(e, daily.candles(e["key"], day))
        except Exception as ex:
            err += 1; print("fetch failed", e["name"], repr(ex)[:100]); continue
        if r:
            rows.append(r)
    print(f"{len(rows)} broke before {CUT}, {err} fetch errors")
    report(rows, f"All breakdowns before {CUT}")
    report([r for r in rows if r["time"] < "09:20"], "First 5 min (to 09:20)")
    report([r for r in rows if "09:20" <= r["time"] < CUT], "09:20-09:30")
    report([r for r in rows if not r["key"].startswith("NSE_EQ")], "Indices + MCX")
    report([r for r in rows if not r["gap"]], "Not gapped (within 1 ATR of the week low)")


if __name__ == "__main__":
    main()
