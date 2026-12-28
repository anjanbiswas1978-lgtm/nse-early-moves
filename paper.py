"""Paper trader for the HL scanners (hl_current.py, hl_scanner.py), run by hl_loop.py after each cycle.

Which alerts become trades (firm ones only; NEAR / TOUCH "If >" alerts are not traded):
  hl_current  BREAKOUT / BREAKDOWN  market entry at the alert price, or, when the alert says
                                    "extended - wait retest", a limit order at the level
              REJECTION             market entry at the alert price
  hl_scanner  BREAK, REJECTION      market entry at the price when the alert is made (a REJECTION
                                    alert's "Entry" is the close of a finished candle, already past)
  SL / T1 / T2 are the alert's own. One position per instrument at a time (the first alert wins),
  at most PAPER_MAX_OPEN positions and orders.

Management (checked every cycle, ~5 min, against the highs and lows since the last check):
  - T1: half the position is closed and the stop moves to the entry (break-even)
  - T2: the rest is closed;  SL: whatever is left is closed (after T1 this exit is "T1+BE")
  - if the stop and a target are both reached between two checks, the stop is assumed first
  - end of session: NSE/BSE positions close at 15:20 IST, MCX at 23:25 IST, crypto at 05:25 IST
    (the end of the crypto day the levels belong to); unfilled orders expire then
  - results are in R (1R = entry-to-stop distance), net of PAPER_COST_PCT round-trip costs

Risk-approved book: every signal is also reviewed by risk.py (strict rules: limits, liquidity, volume,
order flow, structure, option chain, events, net R:R >= 2.2, 1% risk sizing). An APPROVE opens a
second, separate position with the reviewer's own stop, target and quantity, closed in full at the
target or the stop (or the session end). Its results are shown next to the main book's.

Swing book: the same signals reviewed by risk.py's swing profile (net R:R >= 3.0, BSE stocks allowed,
daily volume, 24 h event window, wider structural stop). Approved trades are held for up to
SWING_DAYS (10) days, then closed at that day's session end; a retest order still expires the same
day. Indian positions are priced in market hours only (the first check of a day uses that day's
high/low, so an overnight gap through the stop fills at the gap, not at the stop).

Files: paper_signals.jsonl (written by the scanners, emptied here), paper.json (open positions,
orders, Telegram outbox), paper_trades.csv (every closed trade). Telegram: one message per cycle
with fills and exits (PAPER_NOTIFY=0 mutes it), and a daily summary after 23:40 IST.
Set PAPER=0 to switch the paper trader off."""
import csv, fcntl, json, os, time, datetime as dt
from zoneinfo import ZoneInfo

import upstox_rl

IST, UTC = ZoneInfo("Asia/Kolkata"), dt.timezone.utc
SIGNALS, BOOK, LOG = "paper_signals.jsonl", "paper.json", "paper_trades.csv"
ENABLED = os.getenv("PAPER", "1") == "1"
MAX_OPEN = int(os.getenv("PAPER_MAX_OPEN", "40"))
COST_PCT = float(os.getenv("PAPER_COST_PCT", "0.05"))      # round trip, % of the entry price
NOTIFY = os.getenv("PAPER_NOTIFY", "1") == "1"
SUMMARY_AT = (23, 40)
CLOSE = {"EQ": (15, 20), "MCX": (23, 25), "CRYPTO": (5, 25)}
LATE_MIN = 10                     # no new trades in the last 10 minutes before the session close
# Risk reviews feed the paper books only, so they stop fetching market data once this share of the
# 30-minute Upstox budget is used, leaving the rest for the alerts' quotes, 4h candles and delta/CVD.
# On 28 Dec ~1,000 reviews from 09:30 used up the budget and the 09:30-09:40 scans overran.
RISK_BUDGET_MAX = float(os.getenv("RISK_BUDGET_MAX", "0.6"))
CYCLE_DEADLINE = float(os.getenv("CYCLE_DEADLINE") or 0)
FIELDS = ["book", "id", "source", "name", "key", "side", "kind", "signal_ist", "fill_ist", "exit_ist",
          "entry", "sl", "t1", "t2", "exit_price", "result", "r", "pct", "qty", "pnl_inr"]
RISK = os.getenv("PAPER_RISK", "1") == "1"          # the risk-approved book (risk.py)
SWING = os.getenv("PAPER_SWING", "1") == "1"        # the swing book (risk.py, swing profile)
SWING_DAYS = int(os.getenv("SWING_DAYS", "10"))
BOOKS = {"risk": {"icon": "🛡", "title": "Risk-approved book (intraday, R:R >= 2.2)", "profile": "intraday", "on": RISK},
         "swing": {"icon": "🧭", "title": "Swing book (R:R >= 3, held up to %d days)" % SWING_DAYS, "profile": "swing", "on": SWING}}
SRC = {"cur": "HL current", "prev": "HL prev"}


def fmt(x):
    return f"{x:,.6g}"


# ---------------- called by the scanners ----------------
def signal(src, key, name, side, entry, sl, t1, t2, kind, order="market", dh=None, dl=None, lvl=None, inval=None):
    """Record a trade the scanner just alerted. Never raises: a paper-trading problem must not stop alerts."""
    try:
        if not ENABLED or os.getenv("DRY_RUN") == "1":
            return
        d = 1 if side == "long" else -1
        vals = [float(x) for x in (entry, sl, t1, t2)]
        if not (d * (vals[0] - vals[1]) > 0 and d * (vals[3] - vals[2]) > 0 and d * (vals[2] - vals[0]) > 0):
            return                                     # stop or targets on the wrong side: not a trade
        rec = {"t": time.time(), "src": src, "key": key, "name": name, "side": side, "kind": kind,
               "order": order, "entry": vals[0], "sl": vals[1], "t1": vals[2], "t2": vals[3],
               "dh": dh, "dl": dl, "lvl": lvl, "inval": inval}
        with open(SIGNALS, "a") as f:                  # both scanners append at the same time
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(rec) + "\n"); f.flush()
            fcntl.flock(f, fcntl.LOCK_UN)
    except Exception as e:
        print("paper signal not recorded:", repr(e))


# ---------------- helpers ----------------
def venue(key):
    if key.startswith(("DELTA:", "CDCX:")):
        return "CRYPTO"
    return "MCX" if key.startswith("MCX") else "EQ"


def close_by(key, t):
    """Epoch at which a trade signalled at epoch t is closed (or its order expires)."""
    v, now = venue(key), dt.datetime.fromtimestamp(t, IST)
    h, m = CLOSE[v]
    c = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if v == "CRYPTO" and c <= now:
        c += dt.timedelta(days=1)
    return c.timestamp()


def ist(t):
    return dt.datetime.fromtimestamp(t, IST).strftime("%Y-%m-%d %H:%M") if t else ""


def load_book():
    try:
        b = json.load(open(BOOK))
    except Exception:
        b = {}
    b.setdefault("open", []); b.setdefault("seq", 0); b.setdefault("outbox", [])
    b.setdefault("summary_date", ""); b.setdefault("skipped", {})
    for name in BOOKS:
        b.setdefault(f"{name}_day", {"date": "", "taken": 0, "consec_losses": 0, "pnl_inr": 0.0})
    return b


def is_risk(p):
    """A position of one of the reviewed books (risk / swing), sized and valued in rupees."""
    return p.get("book") in BOOKS


def tag(p):
    return BOOKS[p["book"]]["icon"] + " " if is_risk(p) else ""


def in_session(key, now):
    """Indian positions are priced only while their market is open (crypto always)."""
    v, t = venue(key), dt.datetime.fromtimestamp(now, IST)
    if v == "CRYPTO":
        return True
    if t.weekday() > 4:
        return False
    m = t.hour * 60 + t.minute
    return 540 <= m <= 1410 if v == "MCX" else 555 <= m <= 930


def take_signals():
    if not os.path.exists(SIGNALS):
        return []
    with open(SIGNALS, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        lines = f.read().splitlines()
        f.seek(0); f.truncate()
        fcntl.flock(f, fcntl.LOCK_UN)
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            print("paper: bad signal line skipped")
    return out


def log_rows(rows):
    new = not os.path.exists(LOG) or os.path.getsize(LOG) == 0
    if not new:                                       # older file without the newer columns: rewrite it
        with open(LOG, newline="") as f:
            old = list(csv.DictReader(f))
            head = old and list(old[0].keys())
        if head and head != FIELDS:
            with open(LOG, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                w.writeheader()
                for r in old:
                    w.writerow({k: r.get(k, "") or ("all" if k == "book" else "") for k in FIELDS})
    with open(LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow(r)


# ---------------- the book ----------------
def admit(book, s, events, now):
    day = dt.datetime.fromtimestamp(s["t"], IST).date().isoformat()
    def skip(why):                                     # per day: instruments not taken, by reason
        n = book["skipped"].setdefault(day, {}).setdefault(why, [])
        if s["name"] not in n:
            n.append(s["name"])
    main = [p for p in book["open"] if not is_risk(p)]
    if any(p["key"] == s["key"] for p in main):
        return skip("already in a trade")
    if len(main) >= MAX_OPEN:
        return skip("max open reached")
    cb = close_by(s["key"], s["t"])
    if cb - s["t"] < LATE_MIN * 60 or now >= cb:
        return skip("too close to the session end")
    book["seq"] += 1
    p = {"id": book["seq"], "src": s["src"], "key": s["key"], "name": s["name"], "side": s["side"],
         "d": 1 if s["side"] == "long" else -1, "kind": s["kind"], "order": s["order"],
         "entry": s["entry"], "sl0": s["sl"], "sl": s["sl"], "t1": s["t1"], "t2": s["t2"],
         "t_sig": s["t"], "t_fill": None, "close_by": cb, "left": 1.0, "booked": [],
         "lp": s["entry"], "dh": s.get("dh"), "dl": s.get("dl"), "ct": s["t"]}
    word = "Long" if p["d"] == 1 else "Short"
    if s["order"] == "market":
        p["status"], p["t_fill"] = "open", s["t"]
        events.append(f"▶ {word} {p['name']} @ {fmt(p['entry'])} · SL {fmt(p['sl'])} · T1 {fmt(p['t1'])} · T2 {fmt(p['t2'])}"
                      f"  ({SRC[p['src']]} {p['kind']})")
    else:
        p["status"] = "pending"
        events.append(f"⏳ {word} {p['name']} limit @ {fmt(p['entry'])} (retest) · SL {fmt(p['sl'])}"
                      f"  ({SRC[p['src']]} {p['kind']})")
    book["open"].append(p)


def result_r(p):
    risk = abs(p["entry"] - p["sl0"])
    gross = sum(q * p["d"] * (px - p["entry"]) for q, px in p["booked"]) / risk
    return gross - p["entry"] * p.get("cost_pct", COST_PCT) / 100 / risk


def pnl_inr(p):
    """Risk book only: money result of the position, costs included."""
    per_unit = sum(q * p["d"] * (px - p["entry"]) for q, px in p["booked"]) - p["entry"] * p["cost_pct"] / 100
    return per_unit * p["qty"] * p["unit"] * p["fx"]


def risk_admit(book, signals, events, now):
    """Review each signal (once per instrument per cycle) for every reviewed book and open the approved
    ones. Market data is fetched once per signal and shared by the books' reviews."""
    import risk
    today = dt.datetime.fromtimestamp(now, IST).date()
    books = [n for n, b in BOOKS.items() if b["on"]]
    for n in books:
        day = book[f"{n}_day"]
        if day.get("date") != str(today):
            day.update(date=str(today), taken=0, consec_losses=0, pnl_inr=0.0)
    ref, evs, seen = risk.ref_data(today), risk.load_events(), set()
    # liquid instruments first, so the opening rush's time budget goes to signals that can pass
    signals = sorted(signals, key=lambda s: risk.priority(s["key"], ref))
    try:                                             # spreads for all stock signals in a few calls
        stock_keys = [s["key"] for s in signals if risk.segment(s["key"]) in ("EQ", "BSE")]
        if stock_keys and in_session(stock_keys[0], now):
            risk.prefetch_quotes(stock_keys + [risk.VIX_KEY])
    except Exception as e:
        print("risk: quote prefetch failed", repr(e))
    for s in signals:
        if s["key"] in seen:
            continue
        seen.add(s["key"])
        cache = {}

        def gather(*a):                              # one fetch per signal, shared by the books
            if "md" not in cache and CYCLE_DEADLINE and CYCLE_DEADLINE - time.time() < 8:
                raise TimeoutError("no time left in this cycle")
            if "md" not in cache and upstox_rl.used() > RISK_BUDGET_MAX:
                raise TimeoutError("Upstox calls kept for the alerts")   # reviews are paper-only
            if "md" not in cache:
                try:
                    cache["md"] = risk.market_data(*a)
                except Exception as e:
                    cache["md"] = e
            if isinstance(cache["md"], Exception):
                raise cache["md"]
            return cache["md"]
        for n in books:
            prof, day = BOOKS[n]["profile"], book[f"{n}_day"]
            cb = close_by(s["key"], s["t"])          # today's session end
            if prof == "intraday" and (cb - s["t"] < LATE_MIN * 60 or now >= cb):
                out, plan = risk.decide(s, ["R2 too close to the session end"], None, {}, "")
            else:
                state = dict(day, open=[p for p in book["open"] if p.get("book") == n])
                try:
                    out, plan = risk.review(s, state, ref, evs, now, gather=gather, profile=prof)
                except Exception as e:
                    out, plan = risk.decide(s, [f"R0 review error ({type(e).__name__}: {str(e)[:80]})"], None, {}, "")
            risk.log_decision(s, out, now, prof)
            print(f"risk {prof}: {s['name']} {s['side']} -> {out['decision']} {out['failed_rules'][:3]}")
            if out["decision"] != "APPROVE":
                continue
            book["seq"] += 1; day["taken"] += 1
            d = 1 if s["side"] == "long" else -1
            hold = cb + (SWING_DAYS * 86400 if prof == "swing" else 0)
            p = {"book": n, "id": book["seq"], "src": s["src"], "key": s["key"], "name": s["name"],
                 "side": s["side"], "d": d, "kind": s["kind"], "order": s["order"], "entry": plan["entry"],
                 "sl0": plan["sl"], "sl": plan["sl"], "t1": plan["target"], "t2": plan["target"],
                 "t_sig": s["t"], "t_fill": None, "close_by": hold, "expire_by": cb, "left": 1.0, "booked": [],
                 "lp": s["entry"], "dh": s.get("dh"), "dl": s.get("dl"), "ct": s["t"], "qty": plan["qty"],
                 "unit": plan["unit"], "fx": plan["fx"], "cost_pct": plan["cost_pct"], "qday": str(today)}
            p["status"] = "open" if s["order"] == "market" else "pending"
            if p["status"] == "open":
                p["t_fill"] = s["t"]
            events.append(f"{tag(p)}APPROVED {prof} {'Long' if d == 1 else 'Short'} {p['name']} "
                          f"{'@' if p['status'] == 'open' else 'limit @'} {fmt(p['entry'])} · SL {fmt(p['sl'])} · "
                          f"target {fmt(p['t2'])} ({plan['target_name']}) · qty {fmt(p['qty'])} · "
                          f"risk ₹{plan['risk_inr']:,.0f} · net R:R {plan['rr']:.2f}")
            book["open"].append(p)


def close(p, px, why, now, events, rows):
    if p["left"] > 0:
        p["booked"].append((p["left"], px)); p["left"] = 0.0
    r = result_r(p)
    avg = sum(q * x for q, x in p["booked"])
    icon = {"T2": "✅", "T1+BE": "☑️", "SL": "❌", "time": "⏱"}.get(why, "•")
    money = pnl_inr(p) if is_risk(p) else None
    if is_risk(p) and why == "T2":
        why = "target"
    events.append(f"{tag(p)}{icon} {p['name']} {p['side']} closed ({why}) @ {fmt(px)} → {r:+.2f}R"
                  + (f" (₹{money:+,.0f})" if money is not None else ""))
    rows.append({"book": p.get("book", "all"), "qty": p.get("qty", ""),
                 "pnl_inr": round(money, 2) if money is not None else "", "id": p["id"], "source": SRC[p["src"]], "name": p["name"], "key": p["key"], "side": p["side"],
                 "kind": p["kind"], "signal_ist": ist(p["t_sig"]), "fill_ist": ist(p["t_fill"]),
                 "exit_ist": ist(now), "entry": round(p["entry"], 6), "sl": round(p["sl0"], 6),
                 "t1": round(p["t1"], 6), "t2": round(p["t2"], 6), "exit_price": round(avg, 6), "result": why, "r": round(r, 3),
                 "pct": round(r * abs(p["entry"] - p["sl0"]) / p["entry"] * 100, 3)})
    p["status"] = "closed"


def step(p, hi, lo, last, now, events, rows):
    """Apply one check: hi/lo = highest/lowest price since the previous check, last = latest price."""
    d = p["d"]
    reach = lambda lvl: (hi >= lvl) if d == 1 else (lo <= lvl)         # favourable side
    hit_stop = lambda lvl: (lo <= lvl) if d == 1 else (hi >= lvl)      # adverse side
    if p["status"] == "pending":
        if hit_stop(p["entry"]):                                         # limit at the level filled
            p["status"], p["t_fill"] = "open", now
            events.append(f"{tag(p)}▶ {p['name']} {p['side']} retest filled @ {fmt(p['entry'])}")
            if hit_stop(p["sl"]):                                        # and the stop, same interval
                close(p, p["sl"], "SL", now, events, rows)
            return
        if now >= p.get("expire_by", p["close_by"]):
            events.append(f"{tag(p)}⌛ {p['name']} {p['side']} retest order expired unfilled")
            rows.append({"book": p.get("book", "all"), "qty": p.get("qty", ""), "pnl_inr": "",
                         "id": p["id"], "source": SRC[p["src"]], "name": p["name"], "key": p["key"],
                         "side": p["side"], "kind": p["kind"], "signal_ist": ist(p["t_sig"]), "fill_ist": "",
                         "exit_ist": ist(now), "entry": p["entry"], "sl": p["sl0"], "t1": p["t1"], "t2": p["t2"],
                         "exit_price": "", "result": "expired", "r": "", "pct": ""})
            p["status"] = "closed"
        return
    if hit_stop(p["sl"]):
        # a gap through the stop fills at the first price beyond it, not at the stop
        px = min(p["sl"], hi) if d == 1 else max(p["sl"], lo)
        close(p, px, "T1+BE" if p["left"] < 1.0 else "SL", now, events, rows)
        return
    if p["t1"] == p["t2"] and reach(p["t2"]):                          # single target (risk book)
        close(p, p["t2"], "T2", now, events, rows)
        return
    if p["left"] == 1.0 and reach(p["t1"]):
        p["booked"].append((0.5, p["t1"])); p["left"] = 0.5; p["sl"] = p["entry"]
        events.append(f"🎯 {p['name']} {p['side']} T1 {fmt(p['t1'])}: half closed, stop to entry")
    if reach(p["t2"]):
        close(p, p["t2"], "T2", now, events, rows)
        return
    if now >= p["close_by"]:
        close(p, last, "time", now, events, rows)


# ---------------- prices ----------------
def upstox_moves(ps):
    """hi/lo since the last check: the price moved from the previous check's price to the latest one,
    and a new day high/low means it was there too. A move through a level between two checks then
    fills at the level; only a jump past it with nothing in between (a gap) fills worse."""
    import hl_current
    q = hl_current.quotes(sorted({p["key"] for p in ps}))
    out = {}
    for p in ps:
        v = q.get(p["key"]) or {}
        last, o = v.get("last_price"), v.get("ohlc") or {}
        if not last:
            continue
        dh, dl = o.get("high") or last, o.get("low") or last
        today = str(dt.datetime.now(IST).date())
        if p.get("qday", today) != today:            # first check of a new day (swing): the whole day so
            hi, lo = max(last, dh), min(last, dl)    # far; yesterday's price is not a path into it (gap)
        else:
            prev = p["lp"] if p.get("t_fill") and p["status"] == "open" else last
            hi = max(last, prev, dh if p.get("dh") is not None and dh > p["dh"] else last)
            lo = min(last, prev, dl if p.get("dl") is not None and dl < p["dl"] else last)
        p["dh"], p["dl"], p["qday"] = dh, dl, today
        out[p["id"]] = (hi, lo, last)
    return out


def crypto_moves(p):
    """Exact hi/lo from 1-minute candles that started at or after the last check."""
    import requests, hl_current
    since = int(p["ct"]) // 60 * 60
    now = int(time.time())
    if p["key"].startswith("DELTA:"):
        r = requests.get(f"{hl_current.DELTA}/v2/history/candles", timeout=20, params={
            "symbol": p["key"][6:], "resolution": "1m", "start": since, "end": now}).json()["result"]
        c = [(int(x["time"]), float(x["high"]), float(x["low"]), float(x["close"])) for x in r]
    else:
        n = min(1000, (now - since) // 60 + 2)
        r = requests.get(f"{hl_current.CDCX_PUB}/market_data/candles", timeout=20,
                         params={"pair": p["key"][5:], "interval": "1m", "limit": n}).json()
        c = [(int(x["time"]) // 1000, float(x["high"]), float(x["low"]), float(x["close"])) for x in r]
    c = sorted(x for x in c if x[0] >= since)
    if not c:
        return None
    p["ct"] = c[-1][0]                     # the last candle is still forming: read it again next time
    return max(x[1] for x in c), min(x[2] for x in c), c[-1][3]


# ---------------- summary ----------------
def summary(book, day):
    rows = []
    if os.path.exists(LOG):
        rows = [r for r in csv.DictReader(open(LOG)) if r["result"] != "expired"]
    brows = {n: [r for r in rows if r.get("book") == n] for n in BOOKS}
    rows = [r for r in rows if r.get("book") not in BOOKS]
    today = [r for r in rows if r["exit_ist"].startswith(day)]
    tot = lambda rs: sum(float(r["r"]) for r in rs)
    lines = [f"📒 Paper trading summary {day}"]
    if today:
        w = sum(float(r["r"]) > 0.05 for r in today); l = sum(float(r["r"]) < -0.05 for r in today)
        lines.append(f"Closed {len(today)}: {w} won, {l} lost, {len(today) - w - l} flat · net {tot(today):+.2f}R")
        for s in SRC.values():
            rs = [r for r in today if r["source"] == s]
            if rs:
                lines.append(f"  {s}: {len(rs)} trades, {tot(rs):+.2f}R")
        best = max(today, key=lambda r: float(r["r"])); worst = min(today, key=lambda r: float(r["r"]))
        lines.append(f"  best {best['name']} {float(best['r']):+.2f}R · worst {worst['name']} {float(worst['r']):+.2f}R")
    else:
        lines.append("No trades closed today.")
    sk = book["skipped"].get(day) or {}
    if sk:
        lines.append("Not taken: " + ", ".join(f"{len(n)} {why}" for why, n in sk.items()))
    op = [p for p in book["open"] if p["status"] != "closed" and not is_risk(p)]
    if op:
        lines.append(f"Still open: {len(op)} (" + ", ".join(p["name"] for p in op[:8]) + (" …" if len(op) > 8 else "") + ")")
    if rows:
        w = sum(float(r["r"]) > 0.05 for r in rows)
        lines.append(f"Since start: {len(rows)} trades, win rate {w / len(rows) * 100:.0f}%, net {tot(rows):+.2f}R")
    try:
        opening = opening_summary(rows, day)
    except Exception as e:                           # never let this section stop the summary
        opening = [f"⏱ First 30 min: unavailable ({type(e).__name__})"]
    if opening:
        lines += [""] + opening
    for n, b in BOOKS.items():
        if b["on"]:
            lines += [""] + risk_summary(book, day, brows[n], n)
    return "\n".join(lines)


OPEN_FROM, OPEN_TO = "09:15", "09:45"


def opening_summary(rows, day):
    """Main-book NSE/BSE trades signalled in the first 30 minutes after the open, by kind of setup:
    today and since the start, to show whether the opening setups have an edge."""
    first = [r for r in rows if r["key"].startswith(("NSE_", "BSE_"))
             and OPEN_FROM <= r["signal_ist"][11:16] < OPEN_TO]
    if not first:
        return []
    def setup(r):
        kind = "Rejection" if "REJECTION" in r["kind"] else "Breakout" if r["side"] == "long" else "Breakdown"
        return f"{kind} {'longs' if r['side'] == 'long' else 'shorts'}"
    def stats(rs):
        w = sum(float(r["r"]) > 0.05 for r in rs)
        return f"{len(rs)} trades, {w} won ({w / len(rs) * 100:.0f}%), net {sum(float(r['r']) for r in rs):+.2f}R"
    order = ["Rejection shorts", "Rejection longs", "Breakdown shorts", "Breakout longs"]
    lines = [f"⏱ First 30 min ({OPEN_FROM}-{OPEN_TO}, NSE/BSE, main book)"]
    today = [r for r in first if r["signal_ist"].startswith(day)]
    lines.append("Today: " + (stats(today) if today else "no trades"))
    for k in order:
        rs = [r for r in today if setup(r) == k]
        if rs:
            lines.append(f"  {k}: {stats(rs)}")
    days = len({r["signal_ist"][:10] for r in first})
    lines.append(f"Since start ({days} day{'s' if days != 1 else ''}): {stats(first)}")
    for k in order:
        rs = [r for r in first if setup(r) == k]
        if rs:
            lines.append(f"  {k}: {stats(rs)}")
    return lines


def risk_summary(book, day, rows, name="risk"):
    import collections
    money = lambda rs: sum(float(r["pnl_inr"] or 0) for r in rs)
    today = [r for r in rows if r["exit_ist"].startswith(day)]
    lines = [f"{BOOKS[name]['icon']} {BOOKS[name]['title']}"]
    dec = []
    try:
        dec = [json.loads(l) for l in open("risk_decisions.jsonl")]
    except FileNotFoundError:
        pass
    dec = [x for x in dec if x["time_ist"].startswith(day)
           and x.get("profile", "intraday") == BOOKS[name]["profile"]]
    ok = sum(x["review"]["decision"] == "APPROVE" for x in dec)
    lines.append(f"Reviewed {len(dec)} signals: {ok} approved, {len(dec) - ok} rejected")
    def rule(f):                                     # the rule's name: words up to the first number
        words = []
        for w in f.split(" "):
            if words and any(ch.isdigit() for ch in w) or w.startswith("("):
                break
            words.append(w)
        return " ".join(words)
    why = collections.Counter(rule(f) for x in dec for f in x["review"]["failed_rules"])
    if why:
        lines.append("Most failed: " + "; ".join(f"{k} ({n})" for k, n in why.most_common(3)))
    if today:
        w = sum(float(r["r"]) > 0.05 for r in today)
        lines.append(f"Closed {len(today)}: {w} won · net {sum(float(r['r']) for r in today):+.2f}R · ₹{money(today):+,.0f}")
    op = [p for p in book["open"] if p.get("book") == name and p["status"] != "closed"]
    if op:
        lines.append(f"Still open: {len(op)} (" + ", ".join(p["name"] for p in op) + ")")
    if rows:
        w = sum(float(r["r"]) > 0.05 for r in rows)
        lines.append(f"Since start: {len(rows)} trades, win rate {w / len(rows) * 100:.0f}%, "
                     f"net {sum(float(r['r']) for r in rows):+.2f}R · ₹{money(rows):+,.0f}")
    return lines


# ---------------- main ----------------
def main():
    if not ENABLED:
        return
    import hl_current
    now = time.time()
    book, events, rows = load_book(), [], []
    signals = sorted(take_signals(), key=lambda s: s["t"])
    for s in signals:
        admit(book, s, events, now)
    if (RISK or SWING) and signals:
        try:
            risk_admit(book, signals, events, now)
        except Exception as e:                       # the main book carries on regardless
            print("paper: risk review failed:", repr(e))
    live = [p for p in book["open"] if p["status"] != "closed"]
    eq = [p for p in live if venue(p["key"]) != "CRYPTO" and in_session(p["key"], now)]
    moves = {}
    if eq:
        try:
            moves.update(upstox_moves(eq))
        except Exception as e:
            print("paper: Upstox prices failed:", repr(e))
    for p in live:
        if venue(p["key"]) != "CRYPTO":
            continue
        if CYCLE_DEADLINE and CYCLE_DEADLINE - time.time() < 5:
            print("paper: cycle deadline, crypto prices left for the next run"); break
        try:
            m = crypto_moves(p)
            if m:
                moves[p["id"]] = m
        except Exception as e:
            print("paper: price failed", p["key"], repr(e))
    now = time.time()
    for p in live:
        if p["id"] in moves:
            hi, lo, last = moves[p["id"]]
            p["lp"] = last
            step(p, hi, lo, last, now, events, rows)
        elif now >= (p.get("expire_by", p["close_by"]) if p["status"] == "pending" else p["close_by"]) + 1800:
            # no price 30 min after the close / order expiry (market shut, data down): use the last known
            step(p, p["lp"], p["lp"], p["lp"], now, events, rows)
    book["open"] = [p for p in book["open"] if p["status"] != "closed"]
    for r in rows:                                   # reviewed books' circuit breakers: today's results
        if r["book"] in BOOKS and r["result"] != "expired":
            day = book[f"{r['book']}_day"]
            if day.get("date") != str(dt.datetime.now(IST).date()):
                day.update(date=str(dt.datetime.now(IST).date()), taken=0, consec_losses=0, pnl_inr=0.0)
            day["pnl_inr"] += float(r["pnl_inr"] or 0)
            day["consec_losses"] = day["consec_losses"] + 1 if float(r["r"]) < 0 else 0
    if rows:
        log_rows(rows)
    texts = []
    if events and NOTIFY:
        texts.append(f"📒 Paper trades {dt.datetime.now(IST):%d-%b %H:%M}\n\n" + "\n".join(events))
    n = dt.datetime.now(IST)
    if (n.hour, n.minute) >= SUMMARY_AT and book["summary_date"] != str(n.date()):
        texts.append(summary(book, str(n.date())))
        book["summary_date"] = str(n.date())
        try:
            import risk
            risk.prune_decisions()
        except Exception as e:
            print("paper: decisions prune failed:", repr(e))
        book["skipped"] = {k: v for k, v in book["skipped"].items() if k >= str(n.date() - dt.timedelta(days=7))}
    print(f"paper: {len(events)} events, {len(rows)} closed, {len(book['open'])} open/pending")
    if texts or book["outbox"]:
        try:
            hl_current.send("\n\n".join(texts), book["outbox"])
        except Exception as e:
            print("paper: send failed:", repr(e))
    with open(BOOK + ".tmp", "w") as f:
        json.dump(book, f)
    os.replace(BOOK + ".tmp", BOOK)


if __name__ == "__main__":
    main()
