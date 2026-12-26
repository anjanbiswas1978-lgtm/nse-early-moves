"""Telegram commands for the early-moves bot, answered within seconds while HL live runs.

  /flow LICHSGFIN      price, day range, volume (+ pace vs a normal day), delta of the last 1 / 5 /
                       15 minutes, CVD since the open, the order book's buy/sell balance, and where
                       the price sits against the week / month high and low
  /flow GOLD           MCX: the front-month future; indices too (/flow NIFTY, /flow BANKNIFTY)
  /help                this list

Started by hl_loop.py next to the scans; long-polls Telegram (getUpdates) and answers only messages
from TELEGRAM_CHAT_ID, ignoring anything older than STALE_S (a restart does not answer old commands).
Delta / CVD are estimated from 1-minute candles (close near the high = buying); Upstox publishes a
minute's candle a few seconds after it ends."""
import datetime as dt, json, os, sys, time
from zoneinfo import ZoneInfo

import requests

import flow
import hl_current as hc

IST = ZoneInfo("Asia/Kolkata")
STALE_S = 120
ALIASES = {"NIFTY": "NSE_INDEX|Nifty 50", "NIFTY50": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank",
           "FINNIFTY": "NSE_INDEX|Nifty Fin Service", "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
           "SENSEX": "BSE_INDEX|SENSEX", "BANKEX": "BSE_INDEX|BANKEX"}
HELP = ("Commands:\n/flow SYMBOL - price, volume, delta (1/5/15 min), CVD and order book now\n"
        "  e.g. /flow LICHSGFIN, /flow NIFTY, /flow GOLD")
_inst = {}


def levels():
    try:
        with open("levels_cur.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"labels": {}, "levels": {}}


def resolve(sym, L):
    """SYMBOL -> (instrument key, label) or None: aliases, the scanners' universe, then the
    NSE / BSE instrument lists (downloaded once)."""
    s = sym.upper().strip()
    if s in ALIASES:
        return ALIASES[s], s
    for k, label in L.get("labels", {}).items():
        base = label.upper().replace(" (MCX)", "").replace(" [NSE]", "").replace(" [BSE]", "")
        if base == s:
            return k, label
    if not _inst:
        for ex in ("NSE", "BSE"):
            try:
                for i in hc.load(ex):
                    if i.get("segment") == f"{ex}_EQ" and i.get("instrument_type") == "EQ":
                        _inst.setdefault((i.get("trading_symbol") or "").upper(), (i["instrument_key"], f"{i['trading_symbol']} [{ex}]"))
            except Exception as e:
                print("instrument list failed:", ex, repr(e)[:120], flush=True)
    return _inst.get(s)


def report(sym, now=None):
    now = now or dt.datetime.now(IST)
    L = levels()
    got = resolve(sym, L)
    if not got:
        return f"{sym}: not found. Use the NSE symbol, e.g. /flow LICHSGFIN"
    key, label = got
    x = L.get("levels", {}).get(key) or {}
    v = hc.quotes([key]).get(key) or {}
    last = v.get("last_price")
    if not last:
        return f"{label}: no quote from Upstox right now."
    o = v.get("ohlc") or {}
    pc = x.get("pc") or (last - v["net_change"] if v.get("net_change") is not None else None)
    lines = [f"🔎 {label} {now:%H:%M:%S} IST",
             f"₹{last:,.2f}" + (f" ({(last - pc) / pc * 100:+.2f}% vs prev close)" if pc else "")
             + (f" · day {o.get('low', 0):,.2f}–{o.get('high', 0):,.2f}" if o.get("high") else "")]
    vol = float(v.get("volume") or 0)
    if vol:
        r = flow.rvol(key, vol, x.get("av"), now)
        lines.append(f"Vol {flow.num(vol)}" + (f" ({r:.1f}x a normal day's pace)" if r else ""))
    try:
        c = flow.upstox_candles(key, hc.uget, hc.UP, now.date())
    except Exception as e:
        c = []; print("1m candles failed:", key, repr(e)[:120], flush=True)
    if c:
        last_t = c[-1][0]
        ds = [flow.delta_cvd(c, last_t, m - 1)[0] for m in (1, 5, 15)]
        cvd = flow.delta_cvd(c, last_t)[1]
        lines.append(f"Δ1m {flow.signed(ds[0])} · Δ5m {flow.signed(ds[1])} · Δ15m {flow.signed(ds[2])}")
        lines.append(f"CVD {flow.signed(cvd)} since the open ({len(c)} candle{"s" if len(c) != 1 else ""}, last {last_t:%H:%M})")
    elif vol:
        lines.append("Δ / CVD: no 1-minute candle yet (the first one ends a minute after the open)")
    buy, sell = float(v.get("total_buy_quantity") or 0), float(v.get("total_sell_quantity") or 0)
    if buy + sell:
        lines.append(f"Book: buy {flow.num(buy)} / sell {flow.num(sell)} ({buy / (buy + sell) * 100:.0f}% buy)")
    lv = x.get("lv") or {}
    near = []
    for name, k in (("Wk High", "WH"), ("Wk Low", "WL"), ("Mo High", "MH"), ("Mo Low", "ML")):
        if lv.get(k):
            near.append((abs(last - lv[k]), f"{name} {lv[k]:,.2f} ({(last - lv[k]) / lv[k] * 100:+.2f}%)"))
    if near:
        lines.append("Levels: " + " · ".join(t for _, t in sorted(near)[:2]))
    lines.append("Δ/CVD estimated from 1-minute candles.")
    return "\n".join(lines)


def main():
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("tgcmd: telegram secrets missing"); return
    api, offset = f"https://api.telegram.org/bot{tok}", None
    print("tgcmd: listening for /flow", flush=True)
    while True:
        try:
            r = requests.get(f"{api}/getUpdates", params={"timeout": 25, "offset": offset,
                             "allowed_updates": json.dumps(["message"])}, timeout=35)
            ups = r.json().get("result", []) if r.status_code == 200 else []
            if r.status_code == 409:                 # another poller (e.g. the old run finishing)
                time.sleep(10)
        except (requests.RequestException, ValueError) as e:
            print("tgcmd: poll failed:", type(e).__name__, flush=True); time.sleep(5); continue
        for u in ups:
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            text = (m.get("text") or "").strip()
            if str((m.get("chat") or {}).get("id")) != str(chat) or time.time() - m.get("date", 0) > STALE_S:
                continue                             # only the owner's chat, only fresh commands
            cmd, _, arg = text.partition(" ")
            cmd = cmd.split("@")[0].lower()
            try:
                if cmd == "/flow" and arg.strip():
                    out = report(arg.split()[0])
                elif cmd in ("/flow", "/help", "/start"):
                    out = HELP
                else:
                    continue
            except Exception as e:
                out = f"{arg or cmd}: failed ({type(e).__name__}), try again"
                print("tgcmd:", repr(e)[:200], flush=True)
            hc.post(out)


if __name__ == "__main__":
    main()
    sys.exit(0)
