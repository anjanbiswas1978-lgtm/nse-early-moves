"""Runs `python hl_scanner.py scan` every 5 minutes until END_IST (HH:MM, IST).
Replaces GitHub's unreliable 5-minute cron: one long job, scanned in a loop."""
import os, subprocess, sys, time, datetime as dt
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
INTERVAL = 300
hh, mm = map(int, os.environ.get("END_IST", "14:00").split(":"))
now = dt.datetime.now(IST)
end = now.replace(hour=hh, minute=mm, second=0, microsecond=0)

def run(mode):
    return subprocess.run([sys.executable, "hl_scanner.py", mode]).returncode

if now.weekday() > 4:
    print("Weekend, nothing to do"); sys.exit(0)

if os.environ.get("REFRESH_LEVELS") == "0":
    print("levels rc =", run("levels"), flush=True)

n = 0
while dt.datetime.now(IST) < end:
    t0 = time.time(); n += 1
    print(f"--- scan #{n} at {dt.datetime.now(IST):%H:%M:%S} IST", flush=True)
    print("scan rc =", run("scan"), flush=True)
    time.sleep(max(5, INTERVAL - (time.time() - t0)))
print("session finished after", n, "scans")
