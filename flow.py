"""Volume, delta and CVD for breakout / breakdown alerts (hl_current.py and hl_scanner.py).

  Vol     today's volume so far (from the quote), and RVOL = that volume / the 20-day average daily
          volume scaled to the part of the session gone (1.0 = a normal day's pace).
  Delta   buying minus selling volume, ESTIMATED from 1-minute candles: each minute's volume is split
          by where it closed in its range (close at the high = all buying, at the low = all selling).
          Upstox gives no trade-by-trade aggressor data, so this is an estimate, not exchange delta.
          Shown for the last 15 minutes (the break) and cumulative since the open (CVD).
A break is CONFIRMED when the flow agrees with it: delta and CVD negative for a breakdown, positive for
a breakout. The 1-minute candles cost one Upstox call, so they are fetched for at most FETCH_MAX
breaks per run, the highest-RVOL ones first; the others show volume only.
"""
import datetime as dt
from urllib.parse import quote

SESSION = {"EQ": (9 * 60 + 15, 15 * 60 + 30), "MCX": (9 * 60, 23 * 60 + 30)}
RECENT_MIN = 15


def avg_volume(rows, n=20):
    """rows [(date, o, h, l, c, volume), ...] of completed days -> average volume of the last n, or None."""
    v = [r[5] for r in rows[-n:] if len(r) > 5 and r[5]]
    return sum(v) / len(v) if v else None


def rvol(key, vol, avg, now=None, crypto=False):
    """Volume pace vs a normal day: vol / (avg x share of the session gone)."""
    if not vol or not avg:
        return None
    if crypto:
        share = (now.hour * 60 + now.minute + 1) / 1440       # now in UTC: the crypto day
    else:
        a, b = SESSION["MCX" if "MCX" in key else "EQ"]
        share = min(max((now.hour * 60 + now.minute - a) / (b - a), 0.02), 1.0)
    return vol / (avg * share)


def delta_cvd(candles, now, recent=RECENT_MIN):
    """candles [(datetime, o, h, l, c, v)] of today -> (delta of the last `recent` minutes, CVD);
    (None, None) with no candle yet (the first seconds after the open), so no "+0" is shown."""
    if not candles:
        return None, None
    cvd = recent_d = 0.0
    cut = now - dt.timedelta(minutes=recent)
    for t, _o, h, lo, c, v in candles:
        d = v * ((c - lo) - (h - c)) / (h - lo) if h > lo else 0.0
        cvd += d
        if t >= cut:
            recent_d += d
    return recent_d, cvd


def upstox_candles(key, uget, up, today):
    raw = uget(f"{up}/historical-candle/intraday/{quote(key, safe='')}/1minute")["data"]["candles"]
    return sorted((dt.datetime.fromisoformat(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]),
                   float(c[5] or 0)) for c in raw if c[0][:10] == str(today))


def signed(x):
    return ("+" if x >= 0 else "-") + num(abs(x))


def num(x):
    a = abs(x)
    for div, s in ((1e7, "Cr"), (1e5, "L"), (1e3, "K")):
        if a >= div:
            return f"{x / div:.1f}{s}"
    return f"{x:.0f}"


def line(f):
    """'Vol 12.3L (2.4x) · Δ15m -1.2L · CVD -3.4L' for a flow dict, or ''."""
    if not f or not f.get("vol"):
        return ""
    s = f"📊 Vol {num(f['vol'])}" + (f" ({f['rvol']:.1f}x avg)" if f.get("rvol") else "")
    if f.get("cvd") is not None:
        s += f" · Δ{RECENT_MIN}m {signed(f['delta'])} · CVD {signed(f['cvd'])} (est.)"
    return s


def confirms(f, d):
    """True if delta and CVD both agree with direction d (1 breakout, -1 breakdown); None if unknown."""
    if not f or f.get("cvd") is None:
        return None
    return d * f["delta"] > 0 and d * f["cvd"] > 0


def shortlist(items, n=5):
    """items [(rvol, text, confirmed)] -> '🔥 Volume + delta' lines: confirmed breaks first, by RVOL."""
    items = sorted((x for x in items if x[0]), key=lambda x: (not x[2], -x[0]))[:n]
    if not items:
        return []
    return ["🔥 Volume + delta (RVOL; ✔ delta and CVD agree, ✖ they disagree):"] + [
        f"  {i}. {'✔ ' if c else '✖ ' if c is False else ''}{t} · {r:.1f}x" for i, (r, t, c) in enumerate(items, 1)]
