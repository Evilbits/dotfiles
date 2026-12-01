"""Getting the user to a session: a jump to a running tmux pane, a resume in a new tmux window, or,
without tmux, a resume in this terminal or in a new Terminal/iTerm window."""
import os
import pwd
import re
import shlex
import subprocess
import tempfile
import time

from .config import CLAUDE_BIN, HOME, OPENED, STATE_DIR, cfg, load_json, save_json
import sys
from .index import primary_ticket, subject_of
from .registry import live_sessions, user_names

WINDOW_NAME_MAX = 28

def window_name(st, live_name=""):
    """What a tmux window hosting the session is called: the session's subject, clipped so the
    status bar keeps room for the other windows."""
    name = subject_of(st, live_name) if st else ""
    if len(name) > WINDOW_NAME_MAX:
        name = name[:WINDOW_NAME_MAX - 1].rstrip() + "…"
    return name or (st["id"][:8] if st else "")

def tmux(*args):
    """Run a tmux command; on a machine without tmux behave like a failed command."""
    try:
        return subprocess.run(["tmux", *args], capture_output=True, text=True)
    except FileNotFoundError:
        return subprocess.CompletedProcess(["tmux", *args], 1, "", "tmux not installed")

def available():
    return tmux("list-sessions").returncode == 0

def session_for(cwd):
    """The tmux session named after a folder in the path, else the current one, else the first."""
    names = [n for n in tmux("list-sessions", "-F", "#S").stdout.split("\n") if n]
    for part in reversed([p for p in (cwd or "").split("/") if p]):
        if part in names:
            return part
    if os.environ.get("TMUX_PANE"):
        return tmux("display-message", "-p", "#S").stdout.strip()
    return names[0] if names else None

def jump(target):
    """target is tmux's session:@window.%pane form, as the registry records it. The client is
    named explicitly: from a notification click there is no current client, and tmux would
    otherwise change the session's window without any attached terminal following it."""
    sess = target.split(":")[0]
    clients = sorted(l.split(" ", 1) for l in tmux("list-clients", "-F", "#{client_activity} #{client_tty}").stdout.split("\n") if l)
    for _, tty in clients:
        tmux("switch-client", "-c", tty, "-t", sess)
    tmux("select-window", "-t", target.split(".")[0])
    tmux("select-pane", "-t", target.split(".")[-1])
    for _, tty in clients:
        tmux("refresh-client", "-t", tty)

def terminal_launch_file(cmd, cwd):
    """A one-shot script that removes itself, then runs cmd in cwd. The terminal app runs this file,
    so cmd's own quoting never passes through AppleScript and the app's command parsing."""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="launch-", suffix=".sh", dir=STATE_DIR)
    with os.fdopen(fd, "w") as f:
        f.write('rm -f -- "$0"\ncd %s && %s\n' % (shlex.quote(cwd), cmd))
    return path

def open_in_terminal_app(cmd, cwd):
    """Without tmux and without a terminal of our own (a notification click), open a new window in
    the user's terminal app. iTerm2 when it is running, else Terminal."""
    run = "/bin/sh %s" % shlex.quote(terminal_launch_file(cmd, cwd))
    running = subprocess.run(["osascript", "-e", 'tell application "System Events" to (name of processes) contains "iTerm2"'], capture_output=True, text=True).stdout.strip()
    if running == "true":
        osa = 'tell application "iTerm" to create window with default profile command "%s"' % run
    else:
        osa = 'tell application "Terminal" to do script "%s"' % run
    subprocess.run(["osascript", "-e", osa], capture_output=True)

def pane_exists(target):
    """target ends in a %pane id. tmux answers display-message for a dead target with the current
    pane and exit code 0, so existence is checked against the full pane list instead."""
    pane = target.split(".")[-1]
    return pane in tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.split()

def origin_pane():
    """The pane prefix r was pressed in. The picker runs in a split, so that is the window's previously
    active pane; run from a plain shell there is none and the picker's own pane is the origin."""
    own = os.environ.get("TMUX_PANE")
    if not own:
        return None
    for line in tmux("list-panes", "-t", own, "-F", "#{pane_id} #{pane_last}").stdout.split("\n"):
        pane, last = (line.split(" ") + [""])[:2]
        if last == "1" and pane != own:
            return pane
    return own

def launch_argv(st, live, prompt=None):
    """The claude command that opens the session in a terminal: `attach <jobId>` for a session
    running in the background, `--resume <id>` for a closed one, with prompt as its first message
    when given. None when the session already has an interactive process somewhere (resuming it
    would start a copy)."""
    if live and live.get("kind") == "bg" and live.get("jobId"):
        return [CLAUDE_BIN, "attach", live["jobId"]]
    if live:
        return None
    return [CLAUDE_BIN, "--resume", st["id"]] + ([prompt] if prompt else [])

HOLD = ' || { echo; echo "press Enter to close"; read -r _; }'

def login_shell():
    """The user's login shell from the passwd database: a launchd job need not set $SHELL."""
    try:
        return pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    except KeyError:
        return "/bin/sh"

def shell_argv(argv):
    """argv run from the user's interactive login shell, so claude gets the PATH and tools their shell
    setup provides (the wake job runs with a bare one). The login shell only execs /bin/sh, which runs
    argv and keeps the pane open when claude exits non-zero, so the error stays readable; a fish or
    csh login shell parses that one line too. csh and tcsh take -l only on its own."""
    shell = login_shell()
    flags = "-c" if os.path.basename(shell) in ("csh", "tcsh") else "-lic"
    script = " ".join(shlex.quote(a) for a in argv) + HOLD
    return [shell, flags, "exec /bin/sh -c " + shlex.quote(script)]

def shell_command(argv):
    """shell_argv as one command string, for tmux."""
    return " ".join(shlex.quote(a) for a in shell_argv(argv))

def remembered_target(sid, prev, live, exists=None):
    """The pane opened.json remembers for a session, if it can still be trusted: the pane must exist
    and no other session may be registered in it. A pane is reused when another session is resumed
    in place there, and jumping to it would land on that session instead."""
    if not prev:
        return None
    target = prev["target"]
    if not (exists or pane_exists)(target):
        return None
    pane = target.split(".")[-1]
    for other, entry in live.items():
        if other != sid and (entry.get("tmux") or "").endswith("." + pane):
            return None
    return target

def remember(opened, sid, target):
    """Record where a session was launched, forgetting any other session remembered in that pane."""
    for other in [k for k, v in opened.items() if k != sid and v.get("target") == target]:
        del opened[other]
    opened[sid] = {"target": target, "at": time.time()}

def open_session(st, origin=None, prompt=None):
    """Jump to the session if it runs in a tmux pane, otherwise open it (attach to a background
    session, resume a closed one): in `origin` (a tmux pane, whatever it runs is replaced) when given,
    else in a new window. With a prompt, a closed session is resumed with it as the first message in
    a window opened in the background, so the user's screen stays where it is; a running one is left
    alone. Returns a phrase for the log, starting with 'resumed' when a prompt was delivered."""
    all_live = live_sessions()
    live = all_live.get(st["id"])
    in_tmux = available()
    if prompt and live:
        return "already running, not resumed"
    if live and in_tmux and live.get("tmux"):
        jump(live["tmux"])
        return "jumped to " + live["tmux"]
    argv = launch_argv(st, live, prompt)
    if argv is None:
        msg = "already running in another terminal window; switch to it there"
        print(msg, file=sys.stderr)
        return msg
    verb = "attached" if argv[1] == "attach" else "resumed"
    cwd = st["cwd"] if os.path.isdir(st["cwd"]) else HOME
    cmd = shell_command(argv)
    if not in_tmux:
        if sys.stdin.isatty():
            os.chdir(cwd)
            os.execvp(login_shell(), shell_argv(argv))
        open_in_terminal_app(cmd, cwd)
        return verb + " in a new terminal window"
    # A window this tool opened may still be starting and not yet registered; a second
    # resume or attach there would start a copy or a second view, so jump to that window.
    opened = load_json(OPENED)
    prev = remembered_target(st["id"], opened.get(st["id"]), all_live)
    if prev and prompt:
        return "still starting at " + prev
    if prev:
        jump(prev)
        return "jumped to " + prev
    if origin:
        tmux("rename-window", "-t", origin, window_name(st, user_names().get(st["id"], "")))
        if origin == os.environ.get("TMUX_PANE"):
            os.chdir(cwd)
            os.execvp(login_shell(), shell_argv(argv))
        if tmux("respawn-pane", "-k", "-t", origin, "-c", cwd, cmd).returncode == 0:
            target = tmux("display-message", "-p", "-t", origin, "#{session_name}:#{window_id}.#{pane_id}").stdout.strip()
            remember(opened, st["id"], target)
            save_json(OPENED, opened)
            return verb + " in place at " + target
    sess = session_for(cwd)
    background = ["-d"] if prompt else []
    r = tmux("new-window", *background, "-t", sess + ":", "-n", window_name(st, user_names().get(st["id"], "")), "-c", cwd, "-P", "-F", "#{session_name}:#{window_id}.#{pane_id}", cmd)
    target = r.stdout.strip()
    if target:
        remember(opened, st["id"], target)
        save_json(OPENED, opened)
    if not prompt:
        tmux("switch-client", "-t", sess)
    elif not target:
        return "could not open a tmux window: " + (r.stderr.strip() or "unknown error")
    return verb + " in " + (target or sess)

WINDOWS = os.path.join(STATE_DIR, "windows.json")
MARKS = ("⏰ ", "⏾ ")

def mark_windows(states, snoozed, live):
    """Keep tmux window names in step with the sessions they host. With tmux_window_names on, every
    window running a session is named after the session's subject, '⏾ …' while snoozed and '⏰ …'
    when due. With it off, only snoozed windows are renamed, and they get their own name back once
    the snooze clears; the original name and its automatic-rename setting are kept in the state
    folder so that restore is exact."""
    from . import snooze as snooze_mod
    from .index import find
    name_all = cfg()["tmux_window_names"]
    if not (cfg()["tmux_window_marks"] or name_all) or not available():
        return
    remembered = load_json(WINDOWS)
    names = user_names()
    changed = False
    wanted = {}
    for sid, entry in live.items():
        target = entry.get("tmux") or ""
        if ":" not in target:
            continue
        window = target.split(".")[0]
        e = snoozed.get(sid) if cfg()["tmux_window_marks"] else None
        if not e and not name_all:
            continue
        st = find(states, sid)
        label = window_name(st, names.get(sid, "")) if st else sid[:8]
        mark = (MARKS[0] if snooze_mod.is_due(e) else MARKS[1]) if e else ""
        wanted[window] = mark + label
    for window, name in wanted.items():
        r = tmux("display-message", "-p", "-t", window, "#{window_name}\t#{automatic-rename}")
        if r.returncode != 0:
            continue
        current, auto = (r.stdout.rstrip("\n").split("\t") + [""])[:2]
        if not name_all and window not in remembered and not current.startswith(MARKS):
            remembered[window] = {"name": current, "automatic": auto == "1"}
            changed = True
        if current != name:
            tmux("rename-window", "-t", window, name)
    for window in list(remembered):
        if window in wanted or name_all:
            if name_all:
                del remembered[window]
                changed = True
            continue
        r = tmux("display-message", "-p", "-t", window, "#{window_name}")
        if r.returncode == 0 and r.stdout.strip().startswith(MARKS):
            if remembered[window].get("automatic"):
                tmux("set-option", "-w", "-t", window, "automatic-rename", "on")
            else:
                tmux("rename-window", "-t", window, remembered[window]["name"])
        del remembered[window]
        changed = True
    if changed:
        save_json(WINDOWS, remembered)

SGR_RE = re.compile(r"\x1b\[([0-9;]*)m|\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|(.)", re.S)
# A prompt box border: a run of rules, the top one optionally carrying the session name near its end.
RULE_RE = re.compile(r"^\s*─{8,}(?: .* ─+)?\s*$")
PROMPT_MARKS = ("❯", ">")

def _plain(line):
    return "".join(m.group(2) or "" for m in SGR_RE.finditer(line))

def _ghost(fg, dim):
    """Text Claude draws in the prompt box but the user did not type: dimmed or grey placeholders
    and suggestions. fg is ('basic', n), ('256', n), ('rgb', (r, g, b)) or None for the default."""
    if dim:
        return True
    if not fg:
        return False
    kind, value = fg
    if kind == "basic":
        return value == 90
    if kind == "256":
        return value == 8 or value >= 232
    r, g, b = value
    return r == g == b

def _sgr(params, fg, dim):
    """Apply one SGR escape's parameters to the current foreground and dim state."""
    codes = [int(c) if c.isdigit() else 0 for c in (params.split(";") if params else ["0"])]
    i = 0
    while i < len(codes):
        c = codes[i]
        if c == 0:
            fg, dim = None, False
        elif c == 2:
            dim = True
        elif c == 22:
            dim = False
        elif c == 39:
            fg = None
        elif c in (38, 48) and i + 1 < len(codes):
            width = 2 if codes[i + 1] == 5 else 4 if codes[i + 1] == 2 else 0
            if c == 38 and width == 2 and i + 2 < len(codes):
                fg = ("256", codes[i + 2])
            elif c == 38 and width == 4 and i + 4 < len(codes):
                fg = ("rgb", tuple(codes[i + 2:i + 5]))
            i += width
        elif 30 <= c <= 37 or 90 <= c <= 97:
            fg = ("basic", c)
        i += 1
    return fg, dim

def typed_in_box(capture):
    """What the user has typed into Claude's prompt box, from a `capture-pane -e` of its pane: ''
    when the box is empty or shows only a placeholder, None when no prompt box is on screen (a
    permission dialog, a menu or a selector is open instead)."""
    lines = capture.rstrip("\n").split("\n")
    rules = [i for i, l in enumerate(lines) if RULE_RE.match(_plain(l))]
    if len(rules) < 2 or rules[-1] - rules[-2] < 2:
        return None
    box = lines[rules[-2] + 1:rules[-1]]
    if not _plain(box[0]).lstrip().startswith(PROMPT_MARKS):
        return None
    typed, fg, dim = [], None, False
    for line in box:
        for m in SGR_RE.finditer(line):
            if m.group(1) is not None:
                fg, dim = _sgr(m.group(1), fg, dim)
            elif m.group(2) and not _ghost(fg, dim):
                typed.append(m.group(2))
        typed.append("\n")
    text = "".join(typed).strip()
    for mark in PROMPT_MARKS:
        if text.startswith(mark):
            return text[len(mark):].strip()
    return text

def pane_ready(target, idle_seconds):
    """None when a prompt can be typed into the pane without getting in the user's way, else why
    not: the pane is gone or in copy mode, a key was pressed in it within idle_seconds, or its
    prompt box holds a draft or is replaced by a dialog. tmux records key presses per client, so a
    client showing this pane that was used recently counts as typing in it; a pane no client shows
    cannot be typed into."""
    pane = target.split(".")[-1]
    if not pane_exists(target):
        return "pane gone"
    if tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}").stdout.strip() == "1":
        return "pane in copy mode"
    now = time.time()
    for line in tmux("list-clients", "-F", "#{client_activity}\t#{pane_id}").stdout.splitlines():
        activity, _, shown = line.partition("\t")
        if shown == pane and activity.isdigit() and now - int(activity) < idle_seconds:
            return "typed there %ds ago" % (now - int(activity))
    typed = typed_in_box(tmux("capture-pane", "-p", "-e", "-t", pane).stdout)
    if typed is None:
        return "no prompt box on screen (a dialog or menu is open)"
    if typed:
        return "a draft in the prompt box"
    return None

def type_prompt(target, text):
    """Type text into the pane and submit it. The Enter goes separately, after a pause, so Claude
    has taken the text in as one paste before it is submitted."""
    pane = target.split(".")[-1]
    if tmux("send-keys", "-t", pane, "-l", "--", text).returncode != 0:
        return False
    time.sleep(0.5)
    return tmux("send-keys", "-t", pane, "Enter").returncode == 0
