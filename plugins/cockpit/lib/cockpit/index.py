"""Read-only index of Claude Code transcripts. Each session file is parsed once and then
incrementally from its last size; the result is cached under ~/.cache."""
import glob
import json
import os
import re
from collections import Counter

from .config import CACHE, PROJECTS, TICKETS, canonical, cfg, load_json, save_json, ticket_re

MR_RE = re.compile(r"merge_requests/(\d{3,6})")
MR_URL_RE = re.compile(r"https://gitlab\.com/[A-Za-z0-9_.\-/]+?/-/merge_requests/\d+")
COMMAND_RE = re.compile(r"<command-name>/?([a-z][a-z0-9-]*(?::[a-z][a-z0-9-]*)?)</command-name>")
ARGS_RE = re.compile(r"<command-args>([\s\S]*?)</command-args>")
# A git command that records work on the ticket its message or branch names.
GIT_WORK_RE = re.compile(r"\bgit\b[^\n;&|]*?\s(?:commit|checkout\s+-[bB]|switch\s+-[cC]|worktree\s+add|branch|push)\b")
JIRA_URL_RE = re.compile(r"https://([a-z0-9.-]+)/browse/[A-Z][A-Z0-9]{1,9}-\d{1,6}")
# What a title carries besides the work itself: a conventional-commit type ("feat(scope): "), a
# ticket key or NOJIRA with its separator, either of which the picker shows in its own column.
CONVENTIONAL_RE = re.compile(r"^[a-z]+(?:\([^)]*\))?!?:\s*")
KEY_PREFIX_RE = re.compile(r"^\s*(?:[A-Z][A-Z0-9]{1,9}-\d{1,6}|NOJIRA)\s*[:·\-]?\s*")
REMINDER_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>")
# Text the user pasted in from elsewhere; its ticket keys are someone else's, not the session's.
PASTE_RE = re.compile(r"<pasted_content\b[^>]*>[\s\S]*?</pasted_content\b[^>]*>")  # the closing tag repeats the id
JUNK_TITLE_RE = re.compile(r"^(please |i need|alternatively|base directory|review this pasted|want you to|then i)", re.I)
SKIP_DIRS = ("claude-rename-worker",)
# Bumped when a session's state gains a field that only a full read of its transcript fills.
SCHEMA = 8
PROMPT_KEEP = 8
PROMPT_CHARS = 400

def new_state(session_id, project_dir):
    return {
        "id": session_id, "project_dir": project_dir, "cwd": "", "branch": "",
        "custom_title": "", "ai_title": "", "first_prompt": "", "prompts": [],
        "tickets": {}, "tickets_assistant": {}, "tickets_worked": {}, "mrs_worked": [], "opened": False, "mrs": [], "mr_urls": [], "mr_urls_pasted": [], "created_mrs": [], "skills": [], "skill_runs": [], "first_skill": "",
        "first_ts": "", "last_ts": "", "turns": 0, "continued_in": "", "jira_host": "", "entrypoint": "", "_pending_cmd": None,
    }

def _prompt_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""

def absorb_line(state, line):
    tre = ticket_re()
    deny = set(cfg()["ticket_deny"])
    if '"type":"user"' in line and "Base directory for this skill" in line and state.get("_pending_cmd"):
        # The skill body Claude injects after a slash command; built-in commands have none. It is a
        # meta record, so it is recognised before the meta filter below.
        if state["_pending_cmd"] not in state["skills"]:
            state["skills"].append(state["_pending_cmd"])
        _note_skill(state, state["_pending_cmd"])
        state["_pending_cmd"] = None
        return
    if '"type":"pr-link"' in line:
        # Claude Code's own record of an MR this session opened, the one sure sign of its own work;
        # kept apart from mentioned links so later mentions never push it out.
        try:
            url = json.loads(line).get("prUrl") or ""
        except Exception:
            return
        created = state.setdefault("created_mrs", [])
        if url and url not in created:
            created.append(url)
        return
    if '"type":"continued-in"' in line:
        try:
            state["continued_in"] = json.loads(line).get("continuedInSessionId") or ""
        except Exception:
            pass
        return
    # A compaction summary is a user record Claude wrote; its keys and MRs were never typed.
    if '"type":"user"' in line and '"isMeta":true' not in line and '"isSidechain":true' not in line and '"isCompactSummary":true' not in line:
        try:
            rec = json.loads(line)
        except Exception:
            return
        if rec.get("type") != "user":
            return
        state["cwd"] = rec.get("cwd") or state["cwd"]
        state["branch"] = rec.get("gitBranch") or state["branch"]
        state["entrypoint"] = rec.get("entrypoint") or state.get("entrypoint") or ""
        ts = rec.get("timestamp") or ""
        if ts:
            state["first_ts"] = state["first_ts"] or ts
            state["last_ts"] = ts
        text = _prompt_text((rec.get("message") or {}).get("content"))
        if not text:
            return
        text = REMINDER_RE.sub("", text).strip()
        cmd = COMMAND_RE.search(text)
        state["_pending_cmd"] = cmd.group(1) if cmd else None
        args = ARGS_RE.search(text)
        if args:
            text = (("/" + cmd.group(1) + " ") if cmd else "") + args.group(1).strip()
        if not text or text.startswith("<"):
            return
        state["turns"] += 1
        typed = [t for t in tre.findall(PASTE_RE.sub(" ", text)) if t not in deny]
        for t in typed:
            state["tickets"][t] = state["tickets"].get(t, 0) + 1
        # The request the session opened with, and what a slash command was pointed at, are work the
        # session took on; a key asked about later in passing is not.
        bare_command = bool(cmd) and not (args and args.group(1).strip())
        if (not state.get("opened") and not bare_command) or (cmd and not bare_command):
            _note_worked(state, typed, PASTE_RE.sub(" ", text))
        state["opened"] = state.get("opened") or not bare_command
        for m in MR_RE.findall(text):
            if m not in state["mrs"]:
                state["mrs"].append(m)
        _note_mr_urls(state, text)
        _note_mr_urls(state, text, "mr_urls_pasted")
        jira = JIRA_URL_RE.search(text)
        if jira and not state.get("jira_host"):
            state["jira_host"] = jira.group(1)
        short = re.sub(r"\s+", " ", text)[:PROMPT_CHARS]
        state["first_prompt"] = state["first_prompt"] or short
        state["prompts"].append(short)
        del state["prompts"][:-PROMPT_KEEP]
        return
    if '"type":"assistant"' in line:
        if '"name":"Skill"' in line and '"isSidechain":true' not in line:
            _note_skill_calls(state, line)
        if '"name":"Bash"' in line and "git" in line and '"isSidechain":true' not in line:
            _note_git_work(state, line)
        for t in tre.findall(line):
            if t not in deny:
                state["tickets_assistant"][t] = state["tickets_assistant"].get(t, 0) + 1
        _note_mr_urls(state, line)
        return
    if '"type":"custom-title"' in line:
        try:
            state["custom_title"] = json.loads(line).get("customTitle") or state["custom_title"]
        except Exception:
            pass
        return
    if '"type":"ai-title"' in line:
        try:
            state["ai_title"] = json.loads(line).get("aiTitle") or state["ai_title"]
        except Exception:
            pass

def _note_skill(state, name):
    """Keep the skills a session has run, latest last: a slash command, or a skill Claude started
    itself, as when one skill hands over to the next. The first one is kept on its own, since the
    list drops a skill when it repeats and keeps only the latest eight."""
    if not state.get("first_skill"):
        state["first_skill"] = name
    runs = state.setdefault("skill_runs", [])
    if name in runs:
        runs.remove(name)
    runs.append(name)
    del runs[:-8]

def _note_skill_calls(state, line):
    try:
        content = (json.loads(line).get("message") or {}).get("content")
    except Exception:
        return
    for c in content if isinstance(content, list) else []:
        if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Skill":
            name = (c.get("input") or {}).get("skill")
            if isinstance(name, str) and name:
                _note_skill(state, name)
            skill_args = (c.get("input") or {}).get("args")
            if isinstance(skill_args, str):
                _note_worked(state, ticket_re().findall(skill_args), skill_args)

def _note_worked(state, keys, text=""):
    """Keys and MR links the session took on as work; an MR given to review or fix files the
    session under that MR's ticket."""
    deny = set(cfg()["ticket_deny"])
    worked = state.setdefault("tickets_worked", {})
    for t in keys:
        if t not in deny:
            worked[t] = worked.get(t, 0) + 1
    given = state.setdefault("mrs_worked", [])
    for u in MR_URL_RE.findall(text):
        if u not in given:
            given.append(u)

def _note_git_work(state, line):
    """Keys in the git commits, branches and pushes the session ran: the work itself names them."""
    try:
        content = (json.loads(line).get("message") or {}).get("content")
    except Exception:
        return
    for c in content if isinstance(content, list) else []:
        if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Bash":
            command = str((c.get("input") or {}).get("command", ""))
            if GIT_WORK_RE.search(command):
                _note_worked(state, ticket_re().findall(command))

def _note_mr_urls(state, text, key="mr_urls"):
    """Keep the MR links a session has dealt with, latest last, so the status line can name the
    one the session is working on even when it lives in another repository."""
    urls = state.setdefault(key, [])
    for u in MR_URL_RE.findall(text):
        if u in urls:
            urls.remove(u)
        urls.append(u)
    del urls[:-6]

def refresh_entry(cache, path):
    """Bring one transcript's cache entry up to date. Returns True when it changed."""
    st = os.stat(path)
    entry = cache.get(path)
    if entry and entry["size"] == st.st_size and entry["mtime"] == st.st_mtime:
        return False
    if entry and entry["size"] < st.st_size:
        state, offset = entry["state"], entry["size"]
    else:
        state, offset = new_state(os.path.basename(path)[:-6], os.path.basename(os.path.dirname(path))), 0
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            try:
                absorb_line(state, raw.decode("utf-8", "replace"))
            except Exception:
                pass
    cache[path] = {"size": st.st_size, "mtime": st.st_mtime, "state": state}
    return True

def index_sessions(force=False):
    """All sessions: list of states plus id -> transcript mtime."""
    cache = {} if force else load_json(CACHE)
    if cache.get("_schema") != SCHEMA:
        cache = {"_schema": SCHEMA}
        force = True
    seen = set()
    real_dirs = set()
    changed = force
    # Real folders before symlinks: a project folder linked to another (two starting folders that
    # share one session list) is read once, under its real name, so no session is listed twice.
    names = os.listdir(PROJECTS) if os.path.isdir(PROJECTS) else []
    for project_dir in sorted(names, key=lambda n: (os.path.islink(os.path.join(PROJECTS, n)), n)):
        if any(s in project_dir for s in SKIP_DIRS):
            continue
        full = os.path.join(PROJECTS, project_dir)
        if not os.path.isdir(full) or os.path.realpath(full) in real_dirs:
            continue
        real_dirs.add(os.path.realpath(full))
        for name in os.listdir(full):
            if name.endswith(".jsonl"):
                path = os.path.join(full, name)
                seen.add(path)
                changed |= refresh_entry(cache, path)
    for path in [p for p in cache if p not in seen and not p.startswith("_")]:
        del cache[path]
        changed = True
    entries = [e for k, e in cache.items() if not k.startswith("_") and listed(e["state"])]
    ids = {e["state"]["id"] for e in entries}
    alias = {e["state"]["id"]: e["state"]["continued_in"] for e in entries if e["state"].get("continued_in") in ids}
    if cache.get("_alias") != alias:
        cache["_alias"] = alias
        changed = True
    if changed:
        save_json(CACHE, cache)
    # A superseded transcript is folded into the one that continues it: one row, the newest activity.
    mtimes = {}
    for e in entries:
        head = canonical(e["state"]["id"])
        mtimes[head] = max(mtimes.get(head, 0), e["mtime"])
    return [e["state"] for e in entries if e["state"]["id"] not in alias], mtimes

def listed(state):
    """Whether the picker shows a session. A transcript with no user record is a background agent's
    stub (title records only), and one started headless (`claude -p`, entrypoint `sdk-cli`) is a
    script's run; nobody resumes either from the picker."""
    return bool(state["first_ts"]) and state.get("entrypoint") != "sdk-cli"

def one_session(session_id):
    """Cheap path for the status line: refresh only this session's entry."""
    cache = load_json(CACHE)
    if cache.get("_schema") != SCHEMA:
        cache = {"_schema": SCHEMA}
    paths = glob.glob(os.path.join(PROJECTS, "*", canonical(session_id) + ".jsonl"))
    if not paths:
        return None
    if refresh_entry(cache, paths[0]):
        save_json(CACHE, cache)
    return cache[paths[0]]["state"]

def find(states, session_id):
    session_id = canonical(session_id)
    for st in states:
        if st["id"] == session_id or st["id"].startswith(session_id):
            return st
    return None

def set_ticket(session_id, key):
    """Pin a session's ticket, or with "" say it has none; either overrides what the prompts say.
    Every pin in the file is moved to its canonical id first, so a new pin replaces one made before
    the conversation continued under another id instead of sitting beside it."""
    data = pinned_tickets()
    data[canonical(session_id)] = key
    save_json(TICKETS, data)

def pinned_tickets():
    """Pins keyed by canonical session id. A pin made before the conversation continued under a new
    id (a compaction, a background job) is stored under the old one and must still be found; when
    both ids carry a pin the later entry in the file wins, since that is the later /ticket."""
    pins = {}
    for sid, key in _pin_file().items():
        pins[canonical(sid)] = key
    return pins

_pins = (None, {})

def _pin_file():
    """The pin file as stored. The picker asks for every row, so it is read again only when it changes."""
    global _pins
    try:
        st = os.stat(TICKETS)
    except OSError:
        return {}
    key = (TICKETS, st.st_mtime_ns, st.st_size)
    if _pins[0] != key:
        _pins = (key, load_json(TICKETS))
    return _pins[1]

def primary_ticket(state):
    """The ticket a session is filed under, from what the session worked on rather than what it
    mentioned: a /ticket pin, else the ticket of the MRs it created, else its branch's, else the
    ticket of an MR it was given to work on (in the request it opened with or a skill's or slash
    command's arguments, as a review is), else a key it worked on (those same places, its own
    commits and branches), else one in its title. A key only asked about along the way files nothing
    but stays searchable in the picker; one only named in Claude's replies files nothing either."""
    pinned = pinned_tickets().get(state["id"])
    if pinned is not None:
        return pinned
    tre = ticket_re()
    deny = set(cfg()["ticket_deny"])
    from . import mrs
    def mr_tickets(urls):
        # Oldest first, so on a tie the first MR wins: later ones tend to be side work.
        found = Counter()
        for url in urls:
            for t in tre.findall((mrs.cached_url(url) or {}).get("title") or ""):
                if t not in deny:
                    found[t] += 1
        return found
    made = mr_tickets(state.get("created_mrs", []))
    if made:
        return made.most_common(1)[0][0]
    m = tre.search(state["branch"] or "")
    if m and m.group(0) not in deny:
        return m.group(0)
    titles = {k: 1 for k in tre.findall(state["ai_title"] + " " + state["custom_title"]) if k not in deny}
    for source in (mr_tickets(state.get("mrs_worked", [])), state.get("tickets_worked", {}), titles):
        if source:
            return Counter(source).most_common(1)[0][0]
    return ""

def _shaped_prompt(state):
    """A readable stand-in for a session Claude never titled: the skill and what it was pointed at,
    MR links as !iid, ticket links as their key, then the first words of the prompt."""
    p = state["first_prompt"]
    if not p:
        return state["skills"][0] if state["skills"] else "(untitled)"
    p = re.sub(r"https?://\S+?/-/merge_requests/(\d+)\S*", r"!\1", p)
    p = re.sub(r"https?://\S+?/browse/([A-Z][A-Z0-9]+-\d+)\S*", r"\1", p)
    p = re.sub(r"https?://\S+", "link", p)
    m = re.match(r"/([a-z][a-z0-9:-]*)\s*(.*)", p)
    if m:
        name = m.group(1).split(":")[-1]
        prefix = cfg()["skill_prefix"]
        if prefix and name.startswith(prefix):
            name = name[len(prefix):]
        rest = m.group(2).strip()
        return (name + (" " + rest if rest else "")).strip()[:70]
    return p[:70]

def title_of(state):
    custom = state["custom_title"]
    if custom and JUNK_TITLE_RE.search(custom):
        custom = ""
    return custom or state["ai_title"] or _shaped_prompt(state)

def verb_of(state):
    """The kind of work, from the latest skill the session ran that the config names. A plugin
    skill (`doxy:review`) counts as its old standalone name (`doxy-review`)."""
    verbs = cfg()["skill_verbs"]
    for s in reversed(state.get("skill_runs") or state["skills"]):
        verb = verbs.get(s) or verbs.get(s.replace(":", "-"))
        if verb:
            return verb
    return ""

def began_as_review(state):
    """True when the first skill the session ran is a review: the session exists to review the MR
    it was given. A session that reviews something along the way is still about its own work."""
    first = state.get("first_skill") or ""
    if not first:
        return False
    verbs = cfg()["skill_verbs"]
    return (verbs.get(first) or verbs.get(first.replace(":", "-"))) == "Review"

def subject_of(state, live_name=""):
    """What the session is about, without identifiers. A name the user gave the running session
    wins; a session that began as a review is named after the MR it was given once the wake has
    fetched it; otherwise the session title. A leading commit type, ticket key or repeat of the verb
    is dropped, since the picker and the status line show those on their own."""
    subject = live_name
    if not subject and began_as_review(state) and state["mr_urls"]:
        from . import mrs
        mr = mrs.lookup_url(state["mr_urls"][0])
        subject = (mr or {}).get("title") or ""
    subject = subject or title_of(state)
    subject = KEY_PREFIX_RE.sub("", CONVENTIONAL_RE.sub("", subject)).strip()
    verb = verb_of(state)
    if verb and subject.lower().startswith(("doxy-" + verb.lower() + " ", "doxy:" + verb.lower() + " ", verb.lower() + " ")):
        subject = subject.split(" ", 1)[1]
    subject = subject[:1].upper() + subject[1:]
    return subject or primary_ticket(state) or "(untitled)"

def ticket_url(state):
    """The Jira link for the session's ticket: the configured host, else the host of a Jira link
    the session was given; empty without either."""
    ticket = primary_ticket(state)
    host = cfg()["jira_host"] or state.get("jira_host") or ""
    return "https://%s/browse/%s" % (host, ticket) if ticket and host else ""

def project_of(state):
    """The repository a session belongs to: the checkout folder, also for a worktree inside it."""
    cwd = state["cwd"]
    if not cwd:
        return state["project_dir"].split("--")[0].rsplit("-", 1)[-1]
    if "/.claude/worktrees/" in cwd:
        cwd = cwd.split("/.claude/worktrees/")[0]
    if "/.worktrees/" in cwd:
        cwd = cwd.split("/.worktrees/")[0]
    parts = [p for p in cwd.split("/") if p]
    return parts[-1] if parts else "?"

def skill_of(state):
    prefix = cfg()["skill_prefix"]
    for s in state["skills"]:
        if prefix and s.startswith(prefix):
            return s[len(prefix):]
    return "" if prefix else (state["skills"][0] if state["skills"] else "")
