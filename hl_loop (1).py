"""Runs the scanners every 5 minutes until END_IST (HH:MM, IST):
hl_scanner.py scan (previous week/month) and hl_current.py (current week/month)."""
import os, subprocess, sys, time, datetime as dt
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
INTERVAL = 300
hh, mm = map(int, os.environ.get("END_IST", "14:00").split(":"))
now = dt.datetime.now(IST)
end = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
if end <= now: end += dt.timedelta(days=1)          # overnight sessions end on the next calendar day

def run(*args):
    return subprocess.run([sys.executable, *args]).returncode

PREV = os.environ.get("PREV_SCAN", "1") == "1"   # set PREV_SCAN=0 to mute the previous-candle scanner

n = 0
while dt.datetime.now(IST) < end:
    t0 = time.time(); n += 1
    print(f"--- scan #{n} at {dt.datetime.now(IST):%H:%M:%S} IST", flush=True)
    if PREV and dt.datetime.now(IST).weekday() <= 4:   # weekends: only crypto runs (inside hl_current.py)
        print("prev scan rc =", run("hl_scanner.py", "scan"), flush=True)
    print("current scan rc =", run("hl_current.py"), flush=True)
    time.sleep(max(5, INTERVAL - (time.time() - t0)))
print("session finished after", n, "scans")
