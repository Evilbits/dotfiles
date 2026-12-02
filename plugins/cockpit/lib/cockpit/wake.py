"""The minute job: fire snoozes whose time has come or whose MR changed, notify, reopen; and tell
sessions about activity on the MRs they watch."""
import os
import shutil
import subprocess
import sys
import time

from . import events as bar_events
from . import gitlab, snooze, watch
from .config import LAUNCHD_LABEL, PLIST, WAKE_LOG, cfg
from .index import find, index_sessions, primary_ticket, title_of
from .registry import live_sessions
from .tmux import available, open_session, pane_ready, tmux, type_prompt

def log(msg):
    try:
        os.makedirs(os.path.dirname(WAKE_LOG), exist_ok=True)
        with open(WAKE_LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass

def notify(title, body, session_id, entry_script):
    """Tell the user, through Cockpit Bar when it runs (a click there opens the session), else through
    terminal-notifier or osascript; and on the tmux status line either way."""
    if bar_events.bar_running():
        log("cockpit bar event %s" % bar_events.post(title, body, session_id))
        tmux("display-message", "-d", "8000", "%s: %s" % (title, body))
        return
    tn = shutil.which("terminal-notifier") or "/opt/homebrew/bin/terminal-notifier"
    if os.path.exists(tn):
        args = [tn, "-title", title, "-message", body, "-sound", "default", "-group", "cockpit",
                "-execute", "'%s' --open %s" % (entry_script, session_id)]
        r = subprocess.run(args, capture_output=True, text=True)
        log("terminal-notifier exit %s %s" % (r.returncode, r.stderr.strip()))
    else:
        r = subprocess.run(["osascript", "-e", 'display notification "%s" with title "%s"' % (body.replace('"', "'"), title.replace('"', "'"))], capture_output=True, text=True)
        log("osascript exit %s %s" % (r.returncode, r.stderr.strip()))
    tmux("display-message", "-d", "8000", "%s: %s" % (title, body))

def wake(entry_script):
    from . import mrs
    from .tmux import mark_windows
    mrs.refresh_wanted(log)
    bar_events.ensure()
    data = snooze.load()
    states, _ = index_sessions()
    live = live_sessions()
    mark_windows(states, data, live)
    watched = watch.load()
    user = gitlab.me() if watched or any(e.get("mr") for e in data.values()) else ""
    if watched:
        check_watches(entry_script, states, live, user)
    if not data:
        return
    now = time.time()
    for sid, entry in data.items():
        if entry.get("due"):
            continue
        events = []
        if entry.get("mr") and not entry.get("mr_base"):
            # The snooze was created while GitLab was unreachable: take the baseline now.
            try:
                snap = gitlab.snapshot(entry["mr"], user)
                snooze.update(sid, mr_title=snap["title"], mr_base=gitlab.base(snap))
                log("baseline taken for !%d" % entry["mr"]["iid"])
            except Exception as e:
                log("baseline for !%s still pending: %s" % (entry["mr"]["iid"], e))
            continue
        if entry.get("mr"):
            try:
                snap = gitlab.snapshot(entry["mr"], user)
                events = gitlab.events(entry, snap)
                moved = None if events else gitlab.settled(entry["mr_base"], snap)
                if moved:
                    snooze.update(sid, mr_base=moved)
            except Exception as e:
                log("mr check failed for !%s: %s" % (entry["mr"]["iid"], e))
        timed_out = entry.get("until") is not None and entry["until"] <= now
        if not events and not timed_out:
            continue
        event = "; ".join(events) if events else "time"
        st = find(states, sid)
        label = ((primary_ticket(st) + " · ") if st and primary_ticket(st) else "") + (title_of(st) if st else sid[:8])
        detail = ("!%d %s" % (entry["mr"]["iid"], event)) if entry.get("mr") and events else ""
        log("due: %s %s" % (label, detail))
        snooze.mark_due(sid, event)
        notify("Claude session due", label + ((" — " + detail) if detail else "") + ((" — " + entry["reason"]) if entry.get("reason") else ""), sid, entry_script)
        if st and cfg()["reopen_on_wake"] and sid not in live and available():
            log(open_session(st))   # without tmux the notification click reopens it instead

def _label(st, sid):
    return ((primary_ticket(st) + " · ") if st and primary_ticket(st) else "") + (title_of(st) if st else sid[:8])

def _blocked(st, live):
    """Why a prompt cannot be given to the session now, or None when it can. A session mid-turn
    in tmux gets it too, as long as nobody is using its pane: Claude Code queues what is typed during
    a turn and answers it after, so waiting for an idle session could hold the prompt for good."""
    if not st:
        return "session not in the picker"
    if not live:
        return None
    if live.get("prompted"):
        return "prompted this minute"
    if not live.get("tmux") or not available():
        if live.get("status") == "busy":
            return "mid-turn"
        return "running in the background" if live.get("kind") == "bg" else "running outside tmux"
    return pane_ready(live["tmux"], cfg()["auto_continue_idle"])

def _deliver(st, live, text):
    """Give the prompt to the session: typed into its pane when it runs, else by reopening it with
    the prompt as its first message. Returns (delivered, how)."""
    if live:
        ok = type_prompt(live["tmux"], text)
        return ok, ("typed into " + live["tmux"]) if ok else "tmux send-keys failed"
    result = open_session(st, prompt=text)
    return result.startswith("resumed"), result

def check_watches(entry_script, states, live, user):
    """Every watched MR: take a baseline on the first look, and when something happened since,
    notify once and, with auto_continue, give the session a prompt about it as soon as it is free.
    The baseline moves only once the events are delivered, so a busy session gets them later and
    nothing is delivered twice. A merged or closed MR ends its watch once that is delivered. Ready
    to merge on its own only notifies: merging is the user's call."""
    live = dict(live)
    for sid, ws in watch.load().items():
        st = find(states, sid)
        for k, w in ws.items():
            mr = w["mr"]
            try:
                snap = gitlab.snapshot(mr, user, keep=cfg()["watch_bots"])
            except Exception as e:
                log("watch check failed for !%s: %s" % (mr["iid"], e))
                continue
            if not w.get("mr_base"):
                if snap["state"] != "opened":
                    watch.remove(sid, k)
                    log("watch on !%d dropped: already %s" % (mr["iid"], snap["state"]))
                else:
                    watch.update(sid, k, mr_title=snap["title"], mr_base=gitlab.base(snap))
                    log("watch baseline taken for !%d" % mr["iid"])
                continue
            events = gitlab.events({"mr_base": w["mr_base"]}, snap)
            if not events:
                moved = gitlab.settled(w["mr_base"], snap)
                if moved:
                    watch.rearm(sid, k, w["mr_base"], moved, False)
                continue
            ended = snap["state"] in ("merged", "closed")
            summary = "; ".join(events)
            if w.get("notified") != summary:
                watch.update(sid, k, notified=summary)
                log("watch: !%d %s for %s" % (mr["iid"], summary, _label(st, sid)))
                notify("MR activity", "%s — !%d %s" % (_label(st, sid), mr["iid"], summary), sid, entry_script)
            if not cfg()["auto_continue"] or events == [gitlab.READY]:
                watch.rearm(sid, k, w["mr_base"], gitlab.base(snap), ended)
                continue
            why = _blocked(st, live.get(sid))
            if why:
                if w.get("waiting") != why:
                    watch.update(sid, k, waiting=why)
                    log("watch: %s waits for !%d: %s" % (sid[:8], mr["iid"], why))
                continue
            text = watch.prompt(mr, events, snap["state"])
            if not watch.rearm(sid, k, w["mr_base"], gitlab.base(snap), ended):
                continue
            ok, how = _deliver(st, live.get(sid), text)
            if ok:
                log("continued %s, %s: %s" % (sid[:8], how, text))
                # Its other watches wait for the next minute, so one prompt is not typed over another.
                live[sid] = dict(live.get(sid) or {}, status="busy", prompted=True)
            else:
                watch.restore(sid, k, w)
                log("could not continue %s for !%d: %s" % (sid[:8], mr["iid"], how))

PLIST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>%(label)s</string>
  <key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>%(script)s</string><string>--wake</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
</dict></plist>
"""

def install(entry_script):
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    subprocess.run(["launchctl", "bootout", "gui/%d" % os.getuid(), PLIST], capture_output=True)
    with open(PLIST, "w") as f:
        f.write(PLIST_XML % {"label": LAUNCHD_LABEL, "script": entry_script})
    domain = "gui/%d" % os.getuid()
    # launchd refuses to bootstrap a label it booted out a moment ago (error 5), so retry, then
    # fall back to the older load command, which tolerates it.
    for attempt in range(4):
        r = subprocess.run(["launchctl", "bootstrap", domain, PLIST], capture_output=True, text=True)
        if r.returncode == 0:
            break
        time.sleep(1.5)
    else:
        r = subprocess.run(["launchctl", "load", "-w", PLIST], capture_output=True, text=True)
    loaded = subprocess.run(["launchctl", "print", "%s/%s" % (domain, LAUNCHD_LABEL)], capture_output=True).returncode == 0
    return "wake job installed, every minute" if loaded else "wake job could not be loaded: " + (r.stderr.strip() or "unknown launchd error")

def uninstall():
    subprocess.run(["launchctl", "bootout", "gui/%d" % os.getuid(), PLIST], capture_output=True)
    if os.path.exists(PLIST):
        os.remove(PLIST)
    return "wake job removed"
