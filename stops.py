"""Stops for breakout / breakdown alerts (hl_current.py and hl_scanner.py).

Breakdown (short): stop = the nearest, above the entry, of
    week high + 1 point          (current week so far; on a week's first day the latest completed week)
    month high + 1 point         (current month so far; on a month's first day the latest completed month)
    latest 4h candle high + 1 point
Breakout (long): the mirror, the nearest below the entry of week low, month low and latest 4h candle
low, each - 1 point. The alerts show the other candidates, nearest first, as "alt SL".
T1 = entry +/- 1R, T2 = entry +/- 2R, R = |entry - stop|.

4h candles start at the session open: NSE/BSE 09:15, 13:15; MCX 09:00, 13:00, 17:00, 21:00 (IST);
crypto at 00:00, 04:00, ... UTC. The latest 4h candle is the last COMPLETED one: before the first one
of the day completes, the previous trading day's last 4h candle. Those for the morning are fetched
when the levels are built (prev_day_h4, one call per instrument); later ones when an alert needs them.
"""
import datetime as dt
from urllib.parse import quote

BLOCK = 240                                          # minutes


def point(key, price):
    """'1 point': one rupee / index point on Indian markets; 0.05% of the price on crypto."""
    return price * 0.0005 if str(key).startswith(("DELTA:", "CDCX:")) else 1.0


def open_min(key):
    return 9 * 60 if "MCX" in key else 9 * 60 + 15


def blocks(candles, start_min):
    """candles [(datetime, o, h, l, c)] (any intraday size) -> {(date, n): [high, low]}, n = 4h block
    number counted from start_min."""
    out = {}
    for t, _o, h, lo, _c in candles:
        m = t.hour * 60 + t.minute
        if m < start_min:
            continue
        b = out.setdefault((t.date(), (m - start_min) // BLOCK), [h, lo])
        b[0], b[1] = max(b[0], h), min(b[1], lo)
    return out


def _parse(raw):
    return [(dt.datetime.fromisoformat(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4])) for c in raw]


def prev_day_h4(key, today, uget, up):
    """The last 4h candle of the trading day before today: {"H", "L", "at"} or None."""
    k = quote(key, safe="")
    raw = uget(f"{up}/historical-candle/{k}/30minute/{today - dt.timedelta(days=1)}/"
               f"{today - dt.timedelta(days=10)}")["data"]["candles"]
    b = blocks([c for c in _parse(raw) if c[0].date() < today], open_min(key))
    if not b:
        return None
    (day, n), (h, lo) = max(b.items())
    m = open_min(key) + n * BLOCK
    return {"H": h, "L": lo, "at": f"{day:%d-%b} {m // 60:02d}:{m % 60:02d}"}


def today_block(key, now):
    """Number of today's last completed 4h block, or None if none has completed yet."""
    n = (now.hour * 60 + now.minute - open_min(key)) // BLOCK
    return n - 1 if n >= 1 else None


def today_h4(key, now, uget, up):
    """Today's last completed 4h candle {"H", "L", "at"}, or None."""
    n = today_block(key, now)
    if n is None:
        return None
    raw = uget(f"{up}/historical-candle/intraday/{quote(key, safe='')}/30minute")["data"]["candles"]
    b = blocks([c for c in _parse(raw) if c[0].date() == now.date()], open_min(key)).get((now.date(), n))
    if not b:
        return None
    m = open_min(key) + n * BLOCK
    return {"H": b[0], "L": b[1], "at": f"{m // 60:02d}:{m % 60:02d}"}


def upstox_h4(key, info, now, cache, uget, up, left):
    """get(fetch) -> the latest completed 4h candle of an Upstox instrument: today's (downloaded when
    an alert needs it, kept in cache for the rest of that 4h) or, before today's first one completes,
    the previous day's last one (info["h4"], built with the levels). fetch=False never downloads;
    left = [downloads still allowed this run]."""
    def get(fetch):
        n = today_block(key, now)
        if n is None:
            if "h4" in info:
                return info["h4"]
            if not fetch or left[0] <= 0:
                return None
            left[0] -= 1
            info["h4"] = prev_day_h4(key, now.date(), uget, up)
            return info["h4"]
        c = cache.get(key)
        if c and c.get("n") == n:
            return c["v"]
        if not fetch or left[0] <= 0:
            return info.get("h4")                    # the previous day's, labelled with its date
        left[0] -= 1
        v = today_h4(key, now, uget, up)
        cache[key] = {"n": n, "v": v}
        return v or info.get("h4")
    return get


def plan(d, entry, levels, h4, pt, buf="1"):
    """d = 1 long, -1 short. levels = [(name, level)] (week, month); h4 = {"H", "L", "at"} or None.
    Returns (entry, sl, t1, t2), [(name, stop), ...] nearest first; or None if no candidate is on the
    stop side of the entry."""
    c, sign = [], "-" if d == 1 else "+"
    for name, lvl in levels or []:
        if lvl is not None:
            c.append((f"{name} {sign}{buf}", lvl - d * pt))
    if h4:
        c.append((f"4h {'Low' if d == 1 else 'High'} {h4['at']} {sign}{buf}", h4["L" if d == 1 else "H"] - d * pt))
    c = sorted((x for x in c if d * (entry - x[1]) > 0), key=lambda x: abs(entry - x[1]))
    if not c:
        return None
    r = abs(entry - c[0][1])
    return (entry, c[0][1], entry + d * r, entry + d * 2 * r), c


NAMES = {"W": "Week", "M": "Month", "PW": "Prev Wk", "PM": "Prev Mo"}


def stop_levels(lv, d, fallback=None):
    """[(name, level)] a stop goes beyond: d = -1 (short) week and month high, 1 (long) week and month
    low. Current week / month so far, else (their first day) the latest completed one; fallback =
    {"W": level, "M": level} used when lv has neither."""
    hl = "L" if d == 1 else "H"
    out = []
    for p in ("W", "M"):
        for k in (p, "P" + p):
            if lv.get(k + hl) is not None:
                out.append((f"{NAMES[k]} {'Low' if d == 1 else 'High'}", lv[k + hl])); break
        else:
            if fallback and fallback.get(p) is not None:
                out.append((f"{NAMES['P' + p]} {'Low' if d == 1 else 'High'}", fallback[p]))
    return out


def shortlist(items, n=5):
    """items [(risk_pct, text[, against_preopen])] -> lines for the 'nearest stops' list at the top of
    a message: trades with the pre-open sentiment first, then by risk."""
    items = sorted(items, key=lambda x: (len(x) > 2 and x[2], x[0]))[:n]
    if not items:
        return []
    return ["⭐ Nearest stops (risk to SL):"] + [f"  {i}. {x[1]} · {x[0]:.2f}%" for i, x in enumerate(items, 1)]
