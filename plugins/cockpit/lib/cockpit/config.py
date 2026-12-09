"""Paths and user configuration. Everything a person might want to change lives here or in
~/.config/cockpit/config.json, so the code itself carries no personal constants."""
import contextlib
import fcntl
import json
import os
import re
import shutil

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
REGISTRY = os.path.join(HOME, ".claude", "sessions")
CACHE_DIR = os.path.join(HOME, ".cache", "cockpit")
STATE_DIR = os.path.join(HOME, ".local", "state", "cockpit")
CACHE = os.path.join(CACHE_DIR, "index.json")
SNOOZE = os.path.join(STATE_DIR, "snooze.json")
OPENED = os.path.join(STATE_DIR, "opened.json")
TICKETS = os.path.join(STATE_DIR, "tickets.json")  # per-session ticket overrides: id -> key, "" for none
WAKE_LOG = os.path.join(STATE_DIR, "wake.log")
CONFIG = os.path.join(HOME, ".config", "cockpit", "config.json")
LAUNCHD_LABEL = "com.doxyme.cockpit.wake"
PLIST = os.path.join(HOME, "Library", "LaunchAgents", LAUNCHD_LABEL + ".plist")
KEYCHAIN_SERVICE = "cockpit-gitlab"
CLAUDE_BIN = shutil.which("claude") or os.path.join(HOME, ".local", "bin", "claude")

DEFAULTS = {
    # Jira-style keys counted in prompts; the most frequent one becomes the session's ticket.
    "ticket_pattern": r"\b[A-Z][A-Z0-9]{1,9}-\d{1,6}\b",
    # Keys never counted, e.g. examples that live in instruction files.
    "ticket_deny": [],
    # Slash-command skills worth a column; empty means any command the session invoked.
    "skill_prefix": "",
    # The kind of work a session is, from the latest skill it ran: shown before its subject in the
    # picker and the menu bar. Skills not listed here give no verb; a plugin skill `doxy-apps:x` counts as `doxy-apps-x`.
    "skill_verbs": {"doxy-review": "Review", "doxy-implement": "Implement", "doxy-design": "Design",
                    "doxy-ticket": "Ticket", "doxy-epic": "Epic", "doxy-debug": "Debug",
                    "doxy-blitz-test": "Test", "doxy-feature": "Feature", "doxy-vibe-app": "App",
                    "doxy-apps-review": "Review", "doxy-apps-implement": "Implement",
                    "doxy-apps-design": "Design", "doxy-apps-ticket": "Ticket", "doxy-apps-debug": "Debug",
                    "doxy-apps-blitz-test": "Test", "doxy-apps-feature": "Feature",
                    "doxy-apps-vibe-app": "App"},
    # Host for ticket links in the status line; empty means the host of the first Jira link a
    # session was given, and no link when it never saw one.
    "jira_host": "",
    # Comment authors treated as bots by MR snoozes and watches (regex on the username): their notes
    # count only in a resolvable thread (a review finding) or as a review verdict.
    "bot_pattern": r"bot|^doxyme-auditor-agent$",
    # A bot note whose body matches this is a review verdict and counts, e.g. Blitzen's "**Review: approved**".
    "bot_verdict_pattern": r"^\s*\*\*Review:",
    # Where MR review activity is polled; only gitlab.com-style APIs are supported.
    "gitlab_host": "gitlab.com",
    # Environment variables tried, in order, before the keychain, for the GitLab token.
    "token_env": ["GITLAB_TOKEN", "GITLAB_NPM_TOKEN"],
    # Slash commands that do not count as working on a snoozed session, so typing them keeps the
    # snooze: leaving, clearing, re-snoozing and plugin housekeeping. Compared without the slash.
    "snooze_keep_commands": ["exit", "quit", "clear", "compact", "snooze", "unsnooze", "cockpit:snooze",
                             "cockpit:unsnooze", "plugin", "reload-plugins", "reload", "recap", "status",
                             "config", "help", "cost", "model", "color", "resume", "context"],
    # Wake reopens closed sessions in tmux when their snooze fires.
    "reopen_on_wake": True,
    # Watch every MR a session creates (glab mr create, the GitLab MCP's save_merge_request) and
    # notify when someone else comments, approves, the pipeline fails, it conflicts, merges or closes.
    "watch_created_mrs": True,
    # Bots whose every note counts as activity on a watched MR, status notes included.
    "watch_bots": [],
    # On watched-MR activity, type a prompt into the session so it carries on by itself: into its
    # tmux pane once it is idle and untouched for auto_continue_idle seconds, or by reopening it.
    "auto_continue": False,
    "auto_continue_idle": 120,
    # Prefix the tmux window of a snoozed session with ⏾ and of a due one with ⏰; restored afterwards.
    "tmux_window_marks": True,
    # Name every tmux window that hosts a running session after the session's subject, so the window
    # list reads as work; off, only snoozed windows are touched and get their own name back.
    "tmux_window_names": True,
    # Colours (256-colour indexes) used by the picker preview and status line.
    "colour_accent": 183,
    "colour_branch": 116,
}

_cfg = None

def cfg():
    global _cfg
    if _cfg is None:
        data = dict(DEFAULTS)
        try:
            with open(CONFIG) as f:
                user = json.load(f)
            data.update(user)
            # Verbs add to the defaults, so a verb added here reaches a config that names its own.
            if isinstance(user.get("skill_verbs"), dict):
                data["skill_verbs"] = {**DEFAULTS["skill_verbs"], **user["skill_verbs"]}
        except Exception:
            pass
        _cfg = data
    return _cfg

def ticket_re():
    return re.compile(cfg()["ticket_pattern"])

_alias = (None, {})

def _alias_map():
    """The continued-in map from the index cache. The cache is several MB and the picker resolves
    hundreds of ids per open, so it is parsed again only when the file changes."""
    global _alias
    try:
        st = os.stat(CACHE)
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    if _alias[0] != key:
        _alias = (key, load_json(CACHE).get("_alias", {}))
    return _alias[1]

def canonical(session_id):
    """A conversation can continue under a new id (a background job, a fork on resume, a compaction);
    the old transcript then carries a continued-in record. Every id in such a chain resolves to
    the newest one, so snoozes, live processes and picker rows all meet on one session."""
    alias = _alias_map()
    seen = set()
    while session_id in alias and session_id not in seen:
        seen.add(session_id)
        session_id = alias[session_id]
    return session_id

def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}

def save_json(path, data, indent=None):
    """Atomic write that follows a symlink, so a settings file linked from a dotfiles repo is
    updated in place instead of being replaced by a plain file."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # One temporary file per writer: status lines in every session and the minute job write the
    # same caches, and a shared one let one writer's rename take another's half-written file.
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(data, f, indent=indent)
    os.replace(tmp, path)

@contextlib.contextmanager
def updating_json(path, indent=None):
    """Read, change and write a JSON file under an exclusive lock, so a writer that loaded the file
    earlier can never write back a copy that drops another writer's change."""
    real = os.path.realpath(path)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_json(real)
        yield data
        save_json(real, data, indent)
