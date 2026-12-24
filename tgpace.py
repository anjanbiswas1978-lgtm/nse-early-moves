"""Pace Telegram messages across the processes HL live runs side by side (hl_current, hl_scanner,
the paper trader all send to the same chat). Telegram allows about one message a second per chat;
a burst of ~70 at the open got the bot blocked for minutes ("429 Too Many Requests")."""
import fcntl, os, tempfile, time

GAP = float(os.getenv("TG_GAP_S", "1.2"))            # seconds between any two messages
_PATH = os.path.join(tempfile.gettempdir(), "hl_telegram_pace")


def wait_turn():
    """Block until GAP seconds have passed since the last message any process sent, then claim now."""
    with open(_PATH, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            try: last = float(f.read() or 0)
            except ValueError: last = 0.0
            wait = last + GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            f.seek(0); f.truncate(); f.write(f"{time.time():.3f}"); f.flush()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def blocked_until(seconds=None):
    """After a 429: push everyone's next turn back by retry_after seconds."""
    with open(_PATH, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0); f.truncate(); f.write(f"{time.time() + float(seconds or 5) - GAP:.3f}"); f.flush()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
