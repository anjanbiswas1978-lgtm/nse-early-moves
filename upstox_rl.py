"""Shared client-side rate limiter for Upstox API calls.

Upstox allows about 2000 requests / 30 min, 500 / min and 50 / s for these APIs, and the
scanners run as several workflows at once. Each workflow gets a share of that through env:
  UPSTOX_BUDGET_30M (default 1800), UPSTOX_BUDGET_1M (default 450), UPSTOX_BUDGET_1S (default 20)
Processes on the same runner (hl_loop runs hl_scanner.py and hl_current.py one after the other)
share one call log in a file, so they count against the same budget.

acquire() blocks until a call fits in every window; cooldown(s) makes every caller wait s seconds,
for use after an HTTP 429."""
import fcntl
import json
import os
import tempfile
import time

PATH = os.environ.get("UPSTOX_RL_FILE") or os.path.join(tempfile.gettempdir(), "upstox_rl.json")


def _windows():
    return [(1, int(os.environ.get("UPSTOX_BUDGET_1S") or 20)),
            (60, int(os.environ.get("UPSTOX_BUDGET_1M") or 450)),
            (1800, int(os.environ.get("UPSTOX_BUDGET_30M") or 1800))]


def _locked(update):
    """Run update(data, now) under an exclusive file lock; persist data; return update's result."""
    with open(PATH, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            try:
                data = json.loads(f.read() or "{}")
            except ValueError:
                data = {}
            now = time.time()
            data["t"] = [x for x in data.get("t", []) if x > now - 1800]
            data.setdefault("cool", 0)
            out = update(data, now)
            f.seek(0); f.truncate()
            f.write(json.dumps(data))
            f.flush()                               # must reach the file before the lock is released
            return out
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _try(data, now):
    wait = data["cool"] - now
    t = data["t"]                                   # ascending
    for win, lim in _windows():
        recent = [x for x in t if x > now - win]
        if len(recent) >= lim:                      # wait until enough old calls leave the window
            wait = max(wait, recent[len(recent) - lim] + win - now)
    if wait <= 0:
        t.append(now)
    return wait


_waited = 0.0


def acquire():
    global _waited
    while True:
        wait = _locked(_try)
        if wait <= 0:
            return
        _waited += min(wait, 5)
        time.sleep(min(wait, 5) + 0.01)


def cooldown(seconds):
    _locked(lambda data, now: data.__setitem__("cool", max(data["cool"], now + seconds)))


def used():
    """Share (0-1) of the 30-minute budget already spent by every process on this runner."""
    lim = _windows()[2][1]
    return _locked(lambda data, now: len(data["t"]) / lim if lim else 0.0)


def waited():
    """Seconds this process has spent waiting for the limiter (for logs)."""
    return round(_waited)
