"""MR watches: the merge requests a session created, checked by the minute job, which tells the
session when one has activity. Distinct from a snooze: a watched session stays where it is in the
picker. One entry per session id, holding one watch per MR, keyed 'group/project!iid'."""
import contextlib
import json
import os
import re

from .config import STATE_DIR, canonical, load_json, updating_json
from .gitlab import MR_URL_RE

WATCHES = os.path.join(STATE_DIR, "watches.json")
MCP_SAVE_RE = re.compile(r"^mcp__.+__save_merge_request$")
# A real MR link: a project path of path characters only, so an example such as <group>/<project> is no MR.
REAL_MR_URL_RE = re.compile(r"https?://[^/\s]+/[\w.\-]+(?:/[\w.\-]+)*/-/merge_requests/\d+")

def key(ref):
    return "%s!%d" % (ref["path"], ref["iid"])

def _by_session(raw):
    """The watches under each id's newest session id. A conversation that continued under a new id
    may hold watches under both; they merge, and the newer id's entry wins for the same MR."""
    data = {}
    for sid, ws in raw.items():
        if not isinstance(ws, dict) or not ws:
            continue
        sid_now = canonical(sid)
        merged = data.setdefault(sid_now, {})
        for k, w in ws.items():
            if sid == sid_now:
                merged[k] = w
            else:
                merged.setdefault(k, w)
    return data

def load():
    return _by_session(load_json(WATCHES))

@contextlib.contextmanager
def _editing():
    """The watches as they are on disk, under the store's lock and keyed by the newest session id,
    so a write meets the entry load() returned; written back on exit."""
    with updating_json(WATCHES, indent=1) as raw:
        data = _by_session(raw)
        raw.clear()
        raw.update(data)
        yield raw
        for sid in [s for s, ws in raw.items() if not ws]:
            del raw[sid]

def add(session_id, ref):
    """Watch an MR for a session; a watch that already exists keeps its baseline."""
    with _editing() as data:
        data.setdefault(canonical(session_id), {}).setdefault(key(ref), {"mr": ref})

def remove(session_id, k=None):
    with _editing() as data:
        ws = data.get(canonical(session_id), {})
        for name in [n for n in ws if k is None or n == k]:
            del ws[name]

def update(session_id, k, **fields):
    """Merge fields into a watch as it is on disk now; a no-op if it was removed meanwhile."""
    with _editing() as data:
        w = data.get(canonical(session_id), {}).get(k)
        if w is not None:
            w.update(fields)

def rearm(session_id, k, old_base, new_base, ended):
    """Move a watch to a new baseline, or end it, only if its baseline is still old_base. Whoever
    wins this takes the events between the two; a second wake that read the same file gets False
    and stays quiet, so one set of events is never delivered twice."""
    session_id = canonical(session_id)
    with _editing() as data:
        w = data.get(session_id, {}).get(k)
        if w is None or w.get("mr_base") != old_base:
            return False
        if ended:
            del data[session_id][k]
        else:
            w["mr_base"] = new_base
            for field in ("notified", "waiting"):
                w.pop(field, None)
        return True

def restore(session_id, k, entry):
    """Put a watch back as it was before a rearm whose delivery then failed."""
    with _editing() as data:
        data.setdefault(canonical(session_id), {})[k] = entry

def text(watches):
    """'👁 !187 !190' for a session's watches, '' for none."""
    if not watches:
        return ""
    return "👁 " + " ".join("!%d" % w["mr"]["iid"] for w in watches.values())

def prompt(mr, events, state):
    """The one-line message typed into the session for a set of events."""
    activity = [e.replace("\n", " ") for e in events if e not in ("merged", "closed")]
    tag = "!%d" % mr["iid"]
    if state == "merged":
        head = tag + " merged." + ((" It also had activity: " + "; ".join(activity) + ".") if activity else "")
        tail = ("Read it, handle what you can, then move" if activity else "Move") + " on to the next step; ask me only for decisions."
    elif state == "closed":
        head = tag + " was closed." + ((" It also had activity: " + "; ".join(activity) + ".") if activity else "")
        tail = "Find out why and tell me; ask me only for decisions."
    else:
        head = tag + " has activity: " + "; ".join(activity) + "."
        tail = "Read it and handle what you can; ask me only for decisions."
    return "Cockpit: %s %s %s" % (head, tail, mr["url"])

def _web_url(value):
    """The web_url of the merge request in an MCP tool response: a dict, a JSON string, or a list
    of content blocks holding one. The description may link other MRs, so only web_url counts."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, list):
        for item in value:
            found = _web_url(item)
            if found:
                return found
        return None
    if isinstance(value, dict):
        if isinstance(value.get("web_url"), str) and MR_URL_RE.match(value["web_url"]):
            return value["web_url"]
        for field in ("text", "content", "structuredContent"):
            if field in value:
                found = _web_url(value[field])
                if found:
                    return found
    return None

HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?:\n|$)", re.S)
GLAB_CREATE_RE = re.compile(r"(?:^|[\s;&|(`])glab\s+mr\s+create\b")

def runs_mr_create(command):
    """Whether a shell command runs `glab mr create`, rather than only mentioning it: in a search
    pattern, a quoted string or a heredoc fed to a script."""
    return bool(GLAB_CREATE_RE.search(_without_single_quotes(HEREDOC_RE.sub("\n", command or ""))))

def _without_single_quotes(command):
    """The command with single-quoted text blanked. A quote inside double quotes is literal, and
    double-quoted text is kept, since `$(glab mr create …)` runs there."""
    out, quote, i = [], None, 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = None
            out.append(" ")
        elif ch == "\\" :
            out.append(command[i:i + 2])
            i += 1
        elif quote == '"':
            if ch == '"':
                quote = None
            out.append(ch)
        elif ch in "'\"":
            quote = ch
            out.append(" " if ch == "'" else ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out)

def created_mr(tool_name, tool_input, tool_response):
    """The URL of the merge request a tool call created, or None. Bash: Claude Code's own record of
    a created MR, else the last MR link `glab mr create` printed; either only when the command runs
    `glab mr create`, since Claude's record also fires on a command that merely mentions it. GitLab
    MCP: save_merge_request without an iid, which creates one."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        if not runs_mr_create(str(tool_input.get("command", ""))):
            return None
        resp = tool_response if isinstance(tool_response, dict) else {"stdout": str(tool_response or "")}
        pr = (resp.get("gitOperation") or {}).get("pr") or {}
        if pr.get("action") == "created" and MR_URL_RE.match(pr.get("url") or ""):
            return pr["url"]
        if pr:
            return None
        links = [m.group(0) for m in REAL_MR_URL_RE.finditer(str(resp.get("stdout", "")))]
        return links[-1] if links else None
    if MCP_SAVE_RE.match(tool_name or "") and "merge_request_iid" not in tool_input:
        return _web_url(tool_response)
    return None
