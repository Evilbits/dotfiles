"""Notifications for Cockpit Bar to post. macOS drops terminal-notifier's and osascript's notifications
under Focus, and on recent versions altogether, while they still exit 0; Cockpit Bar is a registered app
that a Focus can allow. The wake appends one line per notification, each with its own id, and the app
posts every id it has not posted yet. Lines older than KEEP are dropped on the next write."""
import fcntl
import json
import os
import subprocess
import time
import uuid

from .config import STATE_DIR

EVENTS = os.path.join(STATE_DIR, "events.jsonl")
KEEP = 7 * 86400
BAR_PROCESS = "CockpitBar"

def _read(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("id"):
                    out.append(e)
    except OSError:
        pass
    return out

def post(title, body, session_id):
    """Append a notification for Cockpit Bar; returns its id."""
    os.makedirs(os.path.dirname(EVENTS), exist_ok=True)
    now = time.time()
    event = {"id": uuid.uuid4().hex, "ts": now, "title": title, "body": body, "session": session_id}
    with open(EVENTS + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        kept = _read(EVENTS)
        if any(now - e.get("ts", 0) > KEEP for e in kept):
            kept = [e for e in kept if now - e.get("ts", 0) <= KEEP]
            tmp = "%s.%d.tmp" % (EVENTS, os.getpid())
            with open(tmp, "w") as f:
                f.writelines(json.dumps(e) + "\n" for e in kept)
            os.replace(tmp, EVENTS)
        with open(EVENTS, "a") as f:
            f.write(json.dumps(event) + "\n")
    return event["id"]

def ensure():
    """Create the events file if it is missing. Cockpit Bar takes its existence to mean this cockpit
    writes events, and stops posting due snoozes from its rows, so it must exist before the first one."""
    os.makedirs(os.path.dirname(EVENTS), exist_ok=True)
    open(EVENTS, "a").close()

def load(since=0):
    """The notifications written at or after `since`, oldest first."""
    return [e for e in _read(EVENTS) if e.get("ts", 0) >= since]

def bar_running():
    """Whether Cockpit Bar is running to post the events; without it the wake falls back to
    terminal-notifier, as for anyone who never installed the app."""
    try:
        return subprocess.run(["pgrep", "-x", BAR_PROCESS], capture_output=True).returncode == 0
    except OSError:
        return False
