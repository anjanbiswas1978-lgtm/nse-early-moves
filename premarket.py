"""Pre-market movers: once each trading day, just before the 09:15 open, one Telegram message
listing the stocks, indices and MCX contracts already trading away from the previous close.

  NSE / BSE stocks  pre-open auction price (09:00-09:08) vs previous close, pre-open volume against
                    a normal day's, and the order book left after the auction: delta = pending buy
                    minus pending sell quantity. Real CVD needs trades, which start at 09:15.
  Indices           pre-open value vs previous close (no volume).
  Index futures     the nearest NSE and BSE index futures: pre-open price vs previous close, volume
                    against a normal day, order-book delta, and delta / CVD from 1-minute candles
                    once they trade (the "at the open" fallback).
  MCX               overnight move: price vs the previous session's close (23:30), with volume,
                    its pace (RVOL) and delta / CVD estimated from 1-minute candles since 09:00.

Run by hl_loop.py in every cycle from 09:08 to 09:25 IST; sends once a day (premarket.json).
If Upstox shows no pre-open prices by 09:15, it sends the same list with the opening prices
instead ("at the open"). Nothing is sent on a day nothing traded (exchange holiday)."""
import datetime as dt, json, os, sys
from zoneinfo import ZoneInfo

import flow
import hl_current as hc

IST = ZoneInfo("Asia/Kolkata")
DONE = "premarket.json"
GAP_MIN = float(os.getenv("PREMARKET_GAP_MIN", "0.3"))       # % move from the previous close to list a stock
TURNOVER_MIN = float(os.getenv("PREMARKET_TURNOVER_MIN", "500000"))   # pre-open ₹ traded, to skip illiquid names
TOP = int(os.getenv("PREMARKET_TOP", "10"))                  # stocks per side
MCX_FLOW_MAX = 40                                            # 1-minute candle calls for MCX delta/CVD
PREOPEN_FROM, OPEN_AT, LAST_TRY = "09:08", "09:15", "09:25"


def traded_on(v, day):
    """True if the quote's last trade is from `day` (the auction counts). Upstox gives
    last_trade_time in epoch milliseconds (sometimes as a string)."""
    t = v.get("last_trade_time")
    try:
        t = float(t)
        return dt.datetime.fromtimestamp(t / 1000 if t > 1e11 else t, IST).date() == day
    except (TypeError, ValueError):
        return False


def pct(a, b):
    return (a - b) / b * 100 if b else 0.0


def level_note(last, lv, d):
    """Where the price sits against this week's / month's range: tomorrow's 09:15 breaks."""
    for name, lo_k, hi_k in (("Wk", "WL", "WH"), ("Mo", "ML", "MH")):
        lvl = lv.get(lo_k if d < 0 else hi_k)
        if not lvl:
            continue
        if (last - lvl) * d > 0:
            return f"{'below' if d < 0 else 'above'} {name} {'Low' if d < 0 else 'High'} {lvl:,.2f}"
    lvl = lv.get("WL" if d < 0 else "WH")
    if lvl and abs(pct(last, lvl)) <= 0.5:
        return f"near Wk {'Low' if d < 0 else 'High'} {lvl:,.2f} ({pct(last, lvl):+.2f}%)"
    return ""


def stock_rows(L, q, day):
    rows = []
    for k, x in L["levels"].items():
        if not k.startswith(("NSE_EQ", "BSE_EQ")):
            continue
        v, pc = q.get(k) or {}, x.get("pc")
        last = v.get("last_price")
        if not (pc and last and traded_on(v, day)):
            continue
        g, vol = pct(last, pc), float(v.get("volume") or 0)
        if abs(g) < GAP_MIN or vol * last < TURNOVER_MIN:
            continue
        d = -1 if g < 0 else 1
        buy, sell = float(v.get("total_buy_quantity") or 0), float(v.get("total_sell_quantity") or 0)
        delta = buy - sell
        share = vol / x["av"] if x.get("av") else None
        ok = delta * d > 0
        txt = (f"{'✔' if ok else '✖'} {L['labels'].get(k, k)} ₹{last:,.2f} ({g:+.2f}%)"
               f" · vol {flow.num(vol)}" + (f" ({share * 100:.1f}% of avg day)" if share else "") +
               (f" · book Δ {flow.signed(delta)} ({'sell' if d < 0 else 'buy'} "
                f"{(sell if d < 0 else buy) / (buy + sell) * 100:.0f}%)" if buy + sell else ""))
        note = level_note(last, x.get("lv") or {}, d)
        rows.append((d, ok, share or 0.0, txt + (f" · {note}" if note else "")))
    out = {}
    for d in (-1, 1):
        side = sorted((r for r in rows if r[0] == d), key=lambda r: (not r[1], -r[2]))
        out[d] = [r[3] for r in side[:TOP]], len(side)
    return out


def index_lines(L, q, day):
    out = []
    for k, x in L["levels"].items():
        v = q.get(k) or {}
        if "INDEX" in k and x.get("pc") and v.get("last_price") and traded_on(v, day):
            out.append((L["labels"].get(k, k), v["last_price"], pct(v["last_price"], x["pc"])))
    out.sort(key=lambda r: r[2])
    return [f"{'🔻' if g < 0 else '🔺'} {n} {p:,.2f} ({g:+.2f}%)" for n, p, g in out]


def mcx_lines(L, q, day, now):
    rows, calls = [], 0
    keys = [k for k in L["levels"] if k.startswith("MCX")]
    for k in sorted(keys, key=lambda k: -float((q.get(k) or {}).get("volume") or 0)):
        x, v = L["levels"][k], q.get(k) or {}
        pc, last = x.get("pc"), v.get("last_price")
        if not (pc and last and traded_on(v, day)):
            continue
        g, vol = pct(last, pc), float(v.get("volume") or 0)
        d = -1 if g < 0 else 1
        f = {"vol": vol, "rvol": flow.rvol(k, vol, x.get("av"), now)}
        if calls < MCX_FLOW_MAX and hc.time_left() > 20:
            calls += 1
            try:
                f["delta"], f["cvd"] = flow.delta_cvd(flow.upstox_candles(k, hc.uget, hc.UP, day), now)
            except Exception as e:
                print("1m candles failed:", k, repr(e)[:120])
        ok = f.get("cvd") is not None and f["cvd"] * d > 0 and f["delta"] * d > 0
        mark = "✔" if ok else ("✖" if f.get("cvd") is not None else "·")
        rows.append((not ok, -(f.get("rvol") or 0), f"{mark} {L['labels'].get(k, k)} {last:,.2f} ({g:+.2f}%) · "
                     + flow.line(f).replace("📊 ", "")))
    rows.sort()
    return [r[2] for r in rows]


def index_futures():
    """Nearest-expiry future of every NSE / BSE index: [(key, label)]."""
    best, now_ms = {}, dt.datetime.now(IST).timestamp() * 1000
    for ex in ("NSE", "BSE"):
        for i in hc.load(ex):
            u = i.get("underlying_key") or ""
            if (i.get("segment") == f"{ex}_FO" and i.get("instrument_type") == "FUT" and "_INDEX|" in u
                    and i.get("expiry", 0) >= now_ms and (u not in best or i["expiry"] < best[u]["expiry"])):
                best[u] = i
    return [(i["instrument_key"], f"{i.get('underlying_symbol') or i['underlying_key'].split('|')[1]} FUT "
             f"{dt.datetime.fromtimestamp(i['expiry'] / 1000, IST):%d-%b}") for i in best.values()]


def future_lines(futs, q, day, now):
    rows = []
    for k, label in futs:
        v = q.get(k) or {}
        last, chg = v.get("last_price"), v.get("net_change")
        if not (last and chg is not None and traded_on(v, day)):
            continue
        pc = last - chg
        g, vol = pct(last, pc), float(v.get("volume") or 0)
        d = -1 if g < 0 else 1
        buy, sell = float(v.get("total_buy_quantity") or 0), float(v.get("total_sell_quantity") or 0)
        f, av = {"vol": vol}, None
        if hc.time_left() > 20:
            try:
                av = flow.avg_volume(sorted(r for r in hc.up_daily(k, day) if r[0] < day))
                c = flow.upstox_candles(k, hc.uget, hc.UP, day)
                if c:                                    # trading has started: delta / CVD from candles
                    f["delta"], f["cvd"] = flow.delta_cvd(c, now)
            except Exception as e:
                print("future data failed:", k, repr(e)[:120])
        txt = f"{label} {last:,.2f} ({g:+.2f}%) · vol {flow.num(vol)}"
        if av:
            txt += f" ({vol / av * 100:.1f}% of avg day)"
        if f.get("cvd") is not None:
            ok = f["delta"] * d > 0 and f["cvd"] * d > 0
            txt += f" · Δ{flow.RECENT_MIN}m {flow.signed(f['delta'])} · CVD {flow.signed(f['cvd'])} (est.)"
        else:
            ok = (buy - sell) * d > 0
            if buy + sell:
                txt += (f" · book Δ {flow.signed(buy - sell)} ({'sell' if d < 0 else 'buy'} "
                        f"{(sell if d < 0 else buy) / (buy + sell) * 100:.0f}%)")
        if v.get("oi"):
            txt += f" · OI {flow.num(float(v['oi']))}"
        rows.append((g, f"{'✔' if ok else '✖'} {txt}"))
    rows.sort()
    return [r[1] for r in rows]


def message(L, q, now, at_open, futs=()):
    day = now.date()
    s = stock_rows(L, q, day)
    idx, mcx = index_lines(L, q, day), mcx_lines(L, q, day, now)
    fut = future_lines(futs, q, day, now)
    if not (s[-1][1] or s[1][1] or idx or mcx or fut):
        return None
    when = "at the open (no pre-open prices from Upstox)" if at_open else "after the pre-open auction"
    lines = [f"🌅 Pre-market movers {now:%d-%b %H:%M} IST", f"Price vs previous close, {when}."]
    if idx:
        lines += ["", "Indices:"] + ["  " + x for x in idx]
    if fut:
        lines += ["", "Index futures (✔ delta agrees with the move):"] + ["  " + x for x in fut]
    if mcx:
        lines += ["", "MCX overnight (since the 23:30 close; ✔ delta and CVD agree with the move):"] + ["  " + x for x in mcx]
    for d, head in ((-1, "🔻 Gap down"), (1, "🔺 Gap up")):
        top, n = s[d]
        if top:
            lines += ["", f"{head} ({n} stocks ≥ {GAP_MIN}%; top {len(top)}, ✔ order book agrees, by pre-open volume):"]
            lines += [f"  {i}. {t}" for i, t in enumerate(top, 1)]
    lines += ["", "Book Δ = pending buy minus sell orders" + (" after the auction" if not at_open else "")
              + "; CVD needs trades, which start at 09:15. Candle Δ/CVD estimated from 1-minute candles."]
    return "\n".join(lines)


def main(now=None):
    now = now or dt.datetime.now(IST)
    hm = now.strftime("%H:%M")
    if now.weekday() > 4 or not (PREOPEN_FROM <= hm < LAST_TRY):
        return
    try:
        with open(DONE) as f:
            done = json.load(f)
    except (OSError, ValueError):
        done = {}
    if done.get("date") == str(now.date()):
        if done.get("outbox"):                       # finish delivering an earlier cycle's message
            hc.send("", done["outbox"]); json.dump(done, open(DONE, "w"))
        return
    try:
        with open("levels_cur.json") as f:
            L = json.load(f)
    except (OSError, ValueError) as e:
        print("premarket: no levels:", e); return
    if L.get("date") != str(now.date()):
        print("premarket: levels are from", L.get("date"), "- skipped"); return
    try:
        futs = index_futures()
    except Exception as e:                           # the rest of the message still goes out
        print("index futures unavailable:", repr(e)[:120]); futs = []
    q = hc.quotes(list(L["levels"]) + [k for k, _ in futs])
    eq = [k for k in L["levels"] if k.startswith(("NSE_EQ", "BSE_EQ"))]
    live = sum(traded_on(q.get(k) or {}, now.date()) for k in eq)
    at_open = hm >= OPEN_AT
    print(f"premarket: {live}/{len(eq)} stocks with a price today")
    if live < 0.3 * len(eq) and not at_open:
        print("premarket: pre-open prices not in yet, trying again next cycle"); return
    text = message(L, q, now, at_open, futs)
    if text is None:
        if at_open:                                  # nothing traded by 09:15+: a holiday
            json.dump({"date": str(now.date()), "sent": None}, open(DONE, "w"))
        print("premarket: nothing to send"); return
    box = done.get("outbox") if isinstance(done.get("outbox"), list) else []
    hc.send(text, box)
    json.dump({"date": str(now.date()), "sent": hm, "outbox": box}, open(DONE, "w"))


if __name__ == "__main__":
    main()
    sys.exit(0)
