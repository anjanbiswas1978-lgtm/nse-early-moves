"""Runs the scanners every 5 minutes for RUN_MINUTES, then exits so the workflow can save state
and dispatch its own successor (see .github/workflows/hl-live.yml). The run no longer depends on
which cron fired or when: GitHub cron is often hours late, so every run simply scans for a fixed span.

Each cycle:
  - hl_scanner.py scan (previous week/month levels, weekdays only) and hl_current.py
    (current week/month levels + crypto), side by side, both told the cycle deadline
  - then paper.py: fills, manages and closes the paper trades the scanners just alerted
  - pulls the latest levels.json from origin, so a levels refresh is used mid-session
  - on weekdays, dispatches the time-critical workflows once per day (HL levels, early-moves),
    instead of relying on their own crons."""
import os, json, subprocess, sys, time, datetime as dt
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
INTERVAL = 300
CYCLE_RESERVE = 20      # each cycle's scripts must finish this many seconds before the next is due
# Cycles start on the clock: 5-minute marks + ALIGN_S seconds (09:00:20, 09:05:20, ... 09:15:20), so the
# first scan of MCX (09:00) and NSE/BSE (09:15) runs within seconds of the open, not up to 5 min later.
ALIGN_S = int(os.environ.get("ALIGN_S", "20"))
# The NSE/BSE open's scan waits for the first finished 1-minute candle, so its alerts carry delta / CVD:
# 09:15:20 becomes 09:16:20 (the next scan is 09:20:20 as usual).
OPEN_SHIFT = {(9, 15): int(os.environ.get("OPEN_SHIFT_S", "60"))}
PAPER_SECONDS = 45      # kept at the end of each cycle for paper.py (after the scanners)
# Capped here, not only in the workflow: a job-level env: value wins over one written to GITHUB_ENV,
# so the workflow's own cap did not apply. 330 min + a last cycle (up to ~10 min if a script hangs)
# + setup and the state save stays inside the job's 350-minute timeout.
MAX_RUN_MINUTES = 330
RUN_MINUTES = min(int(os.environ.get("RUN_MINUTES") or MAX_RUN_MINUTES), MAX_RUN_MINUTES)
PREV = os.environ.get("PREV_SCAN", "1") == "1"   # set PREV_SCAN=0 to mute the previous-candle scanner
DISPATCH = os.environ.get("DISPATCH", "1") == "1"  # set DISPATCH=0 to stop starting other workflows

# workflow file, inputs, IST window (start, end) in which it is started once per weekday
DAILY = [
    ("hl-levels.yml", {}, (6, 30), (7, 45)),     # ends (50-min cap) before the 09:00 open
    ("scan.yml", {"session": "MCX"}, (8, 40), (10, 0)),
    ("scan.yml", {"session": "EQ"}, (8, 40), (10, 15)),
    ("backtest.yml", {}, (15, 45), (17, 0)),     # first-hour breakout backtest, after the close
]


# Upstox budget for HL live (see upstox_rl.py); the shares add up to < 2000 calls / 30 min.
# Weekdays (IST):
#   06:25-09:00  pre-market: HL live barely calls Upstox; HL levels (dispatched 06:30) gets 1600
#   09:00-10:35  market + early-moves EQ (550) and MCX (250)
#   10:35-15:45  market
#   15:45-17:30  MCX evening + the first-hour backtest (dispatched 15:45, gets 1300)
#   otherwise    HL live alone (MCX evening, nights, weekends)
BUDGETS = [
    (((6, 25), (9, 0)), {"UPSTOX_BUDGET_30M": "300", "UPSTOX_BUDGET_1M": "100"}),
    (((9, 0), (10, 35)), {"UPSTOX_BUDGET_30M": "1100", "UPSTOX_BUDGET_1M": "220"}),
    (((10, 35), (15, 45)), {"UPSTOX_BUDGET_30M": "1700", "UPSTOX_BUDGET_1M": "400"}),
    (((15, 45), (17, 30)), {"UPSTOX_BUDGET_30M": "500", "UPSTOX_BUDGET_1M": "150"}),   # + backtest 1300
]
BUDGET_FREE = {"UPSTOX_BUDGET_30M": "1800", "UPSTOX_BUDGET_1M": "450"}


def budget(now):
    if now.weekday() <= 4:
        for (start, end), b in BUDGETS:
            if start <= (now.hour, now.minute) < end:
                return b
    return BUDGET_FREE


def run_parallel(jobs, deadline):
    """Run the scanners side by side (they write different state files and share the Upstox
    limiter), each told the cycle deadline via CYCLE_DEADLINE so its optional work stops in time.
    A script still running INTERVAL seconds past the deadline (a hung call) is stopped."""
    procs = []
    for name, args, env in jobs:
        e = {**os.environ, **env, "CYCLE_DEADLINE": f"{deadline:.0f}", "PYTHONUNBUFFERED": "1"}
        procs.append((name, subprocess.Popen([sys.executable, *args], env=e)))
    hard = deadline + INTERVAL
    for name, p in procs:
        try:
            rc = p.wait(timeout=max(1, hard - time.time()))
        except subprocess.TimeoutExpired:
            p.terminate()
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill(); p.wait()
            rc = "stopped: still running long after the cycle deadline"
        print(f"{name} rc = {rc}", flush=True)


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {r.stderr.strip()[:200]}")
    return r.stdout


def already_started(wf, inputs, today):
    """True if this workflow (for this session input) already has a run created today (IST)."""
    runs = json.loads(gh("run", "list", "--workflow", wf, "--limit", "20",
                         "--json", "createdAt,displayTitle,event,databaseId"))
    for r in runs:
        created = dt.datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")).astimezone(IST)
        if created.date() != today:
            continue
        if not inputs:
            return True
        # the run title carries the session (see run-name in scan.yml)
        if all(str(v) in r.get("displayTitle", "") for v in inputs.values()):
            return True
    return False


done_today = set()


CHECKPOINT_MIN = int(os.environ.get("CHECKPOINT_MIN") or "30")
STATE_FILES = ["state.json", "state_cur.json",      # small: alerts sent, crypto state, outbox
               "paper.json", "paper_trades.csv",     # paper trader: open positions, closed trades
               "risk_decisions.jsonl", "risk_ref.json",
               "premarket.json"]                     # pre-market movers: sent today?  # risk reviews, its reference data
LEVELS_CACHE = "levels_cur.json"                     # ~1 MB on weekdays, rebuildable


def checkpoint_state(with_levels=False):
    """Commit and push the state files now, so a runner that dies mid-run (not only one that ends)
    loses at most CHECKPOINT_MIN minutes of alert history. with_levels also pushes hl_current's level
    cache, for HL levels (another runner) to reuse; it is otherwise pushed only at the end of a run,
    to keep the repository small."""
    try:
        git = lambda *a: subprocess.run(["git", *a], check=True, timeout=120, capture_output=True)
        git("config", "user.name", "HL-bot"); git("config", "user.email", "hl-bot@users.noreply.github.com")
        files = [f for f in STATE_FILES + ([LEVELS_CACHE] if with_levels else []) if os.path.exists(f)]
        if not files:
            return
        git("add", *files)
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
            return
        git("commit", "-q", "-m", "state checkpoint [skip ci]")
        branch = os.environ.get("GITHUB_REF_NAME", "main")
        git("pull", "-q", "--rebase", "-X", "theirs", "--autostash", "origin", branch)
        git("push", "-q", "origin", f"HEAD:{branch}")
        print("state checkpoint pushed", flush=True)
    except Exception as e:                              # HL levels then downloads more itself
        print("state checkpoint failed:", e, flush=True)


def dispatch_daily(now):
    if not DISPATCH or now.weekday() > 4:
        return
    t = (now.hour, now.minute)
    for wf, inputs, start, end in DAILY:
        key = (now.date(), wf, tuple(sorted(inputs.items())))
        if key in done_today or not (start <= t < end):
            continue
        try:
            if not already_started(wf, inputs, now.date()):
                if wf == "hl-levels.yml" and os.environ.get("GITHUB_ACTIONS") == "true":
                    checkpoint_state(with_levels=True)  # share today's levels before it starts
                args = ["workflow", "run", wf, "--ref", os.environ.get("GITHUB_REF_NAME", "main")]
                for k, v in inputs.items():
                    args += ["-f", f"{k}={v}"]
                gh(*args)
                print(f"dispatched {wf} {inputs}", flush=True)
            done_today.add(key)
        except Exception as e:                          # retried next cycle
            print("dispatch failed:", wf, inputs, e, flush=True)


def refresh_levels():
    """Bring in levels.json committed by HL levels while this run is going (working tree only,
    so the state commit at the end never includes it)."""
    try:
        subprocess.run(["git", "fetch", "-q", "--depth=1", "origin", os.environ.get("GITHUB_REF_NAME", "main")],
                       check=True, timeout=60)
        blob = subprocess.run(["git", "show", "FETCH_HEAD:levels.json"], check=True,
                              capture_output=True, timeout=60).stdout
        json.loads(blob)                                # never replace with a broken file
        with open("levels.json", "rb") as f:
            if f.read() == blob:
                return
        with open("levels.json", "wb") as f:
            f.write(blob)
        print("levels.json updated from origin", flush=True)
    except Exception as e:
        print("levels refresh skipped:", e, flush=True)


CMD = None                                           # tgcmd.py: /flow answers in Telegram


def commands():
    """Keep the Telegram command listener running for the whole run (restarted if it died)."""
    global CMD
    if os.environ.get("TG_COMMANDS", "1") != "1" or (CMD and CMD.poll() is None):
        return
    try:
        CMD = subprocess.Popen([sys.executable, "tgcmd.py"], env={**os.environ, "PYTHONUNBUFFERED": "1"})
        print("telegram command listener started", flush=True)
    except Exception as e:
        print("telegram command listener failed:", e, flush=True)


def main():
    end = dt.datetime.now(IST) + dt.timedelta(minutes=RUN_MINUTES)
    print(f"scanning until {end:%d-%b %H:%M} IST", flush=True)
    n, last_checkpoint = 0, time.time()
    while dt.datetime.now(IST) < end:
        t0 = time.time(); n += 1
        now = dt.datetime.now(IST)
        print(f"--- scan #{n} at {now:%H:%M:%S} IST", flush=True)
        if os.environ.get("GITHUB_ACTIONS") == "true" and t0 - last_checkpoint >= CHECKPOINT_MIN * 60:
            checkpoint_state()                          # scripts are not running now: files are complete
            last_checkpoint = t0
        dispatch_daily(now)
        commands()
        if os.environ.get("GITHUB_ACTIONS") == "true":
            refresh_levels()
        env = budget(now)
        jobs = [("current scan", ["hl_current.py"], env)]
        if PREV and now.weekday() <= 4:              # weekends: only crypto runs (inside hl_current.py)
            jobs.insert(0, ("prev scan", ["hl_scanner.py", "scan"], env))
        if now.weekday() <= 4 and "09:08" <= now.strftime("%H:%M") < "09:25":
            jobs.append(("pre-market movers", ["premarket.py"], env))   # sends once, before 09:15
        run_parallel(jobs, t0 + INTERVAL - CYCLE_RESERVE - PAPER_SECONDS)
        if os.environ.get("PAPER", "1") == "1":     # after the scanners: trades from this cycle's alerts
            run_parallel([("paper trader", ["paper.py"], env)], t0 + INTERVAL - CYCLE_RESERVE)
        took = time.time() - t0
        print(f"cycle took {took:.0f}s" + (" - OVER the interval" if took > INTERVAL else ""), flush=True)
        left = (end - dt.datetime.now(IST)).total_seconds()
        if left <= 0:
            break
        nxt = (int((time.time() - ALIGN_S) // INTERVAL) + 1) * INTERVAL + ALIGN_S   # next 5-minute mark
        at = dt.datetime.fromtimestamp(nxt, IST)
        nxt += OPEN_SHIFT.get((at.hour, at.minute), 0) if at.weekday() <= 4 else 0
        time.sleep(min(left, max(5, nxt - time.time())))
    if CMD and CMD.poll() is None:
        CMD.terminate()
    print("session finished after", n, "scans")


if __name__ == "__main__":
    main()
