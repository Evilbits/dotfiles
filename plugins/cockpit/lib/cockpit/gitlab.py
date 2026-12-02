"""Just enough GitLab to watch a merge request: state, notes by others, approvals, pipeline, and
whether it is ready to merge."""
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request

# gitlab.com resolves to IPv4 and IPv6; a machine without an IPv6 route fails with "No route to
# host" whenever urllib happens to try the IPv6 address first (curl falls back, urllib does not).
# Prefer IPv4 for every connection this module makes.
_getaddrinfo = socket.getaddrinfo

def _ipv4_first(*args, **kwargs):
    infos = _getaddrinfo(*args, **kwargs)
    return [i for i in infos if i[0] == socket.AF_INET] + [i for i in infos if i[0] != socket.AF_INET]

socket.getaddrinfo = _ipv4_first

from .config import CACHE, HOME, KEYCHAIN_SERVICE, cfg, load_json, save_json

MR_URL_RE = re.compile(r"https?://([^/]+)/(.+?)/-/merge_requests/(\d+)")
_token = None

def token():
    """Env var first, then the login keychain (what the launchd job relies on), then a literal in ~/.npmrc."""
    global _token
    if _token is not None:
        return _token
    for var in cfg()["token_env"]:
        if os.environ.get(var):
            _token = os.environ[var]
            return _token
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        _token = r.stdout.strip()
        return _token
    try:
        for line in open(os.path.join(HOME, ".npmrc")):
            if "_authToken=" in line and cfg()["gitlab_host"] in line:
                val = line.split("_authToken=", 1)[1].strip()
                if val and not val.startswith("${"):
                    _token = val
                    return _token
    except Exception:
        pass
    _token = ""
    return _token

def token_source():
    """Where token() found its value: 'env:NAME', 'keychain', 'npmrc' or ''. Same order as token()."""
    for var in cfg()["token_env"]:
        if os.environ.get(var):
            return "env:" + var
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        return "keychain"
    return "npmrc" if token() else ""

def store_token(value):
    """Put the token in the login keychain under this plugin's name, so the launchd job can read it."""
    r = subprocess.run(["security", "add-generic-password", "-U", "-a", os.environ.get("USER", "me"), "-s", KEYCHAIN_SERVICE, "-w", value], capture_output=True, text=True)
    return r.returncode == 0

def get(host, path, attempts=3):
    """One GET; a connection-level failure (timeout, no route) is retried, an HTTP error is not.
    The token is only ever sent to the configured GitLab host."""
    if host != cfg()["gitlab_host"]:
        raise ValueError("refusing to send the GitLab token to %s" % host)
    req = urllib.request.Request("https://%s/api/v4/%s" % (host, path), headers={"PRIVATE-TOKEN": token()})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError):
            if attempt == attempts - 1:
                raise

def mr_ref(url):
    m = MR_URL_RE.match(url.strip())
    if not m or m.group(1) != cfg()["gitlab_host"]:
        return None
    host, project, iid = m.groups()
    return {"host": host, "project": urllib.parse.quote(project, safe=""), "path": project, "iid": int(iid), "url": url.strip()}

def me():
    """The token owner's username, cached in the index file so it is fetched once."""
    cache = load_json(CACHE)
    who = cache.get("_me")
    if not who:
        try:
            who = get(cfg()["gitlab_host"], "user")["username"]
            cache["_me"] = who
            save_json(CACHE, cache)
        except Exception:
            who = ""
    return who

BASE_KEYS = ("state", "conflicts", "pipeline", "pipeline_id", "approvers", "max_note", "merge_status")

# Merge statuses GitLab passes through while it re-checks an MR, such as after the target branch
# moves; they say nothing about whether it is still ready.
RECHECKING = ("unchecked", "checking", "preparing", "approvals_syncing")

def base(snap):
    """The part of a snapshot kept as the baseline that later snapshots are compared with."""
    return {k: snap.get(k) for k in BASE_KEYS}

def settled(old_base, snap):
    """The baseline with the merge status moved on, when an MR that was ready to merge no longer is,
    so it can fire again once it is; None when nothing needs moving. A re-check does not count."""
    status = snap.get("merge_status")
    if old_base.get("merge_status") != "mergeable" or status == "mergeable" or status in RECHECKING:
        return None
    return dict(old_base, merge_status=status)

def counts(note, user, keep=()):
    """Whether a note is activity. The token owner's never is. A person's always is. A bot's (an
    author matching bot_pattern) is when it opens or answers a resolvable thread, such as a review
    finding on the diff, or is a review verdict (bot_verdict_pattern on its body); its status notes,
    such as "Reviewing <sha>", are not. Every note of a bot named in keep counts."""
    name = note["author"]["username"]
    if note.get("system") or name == user:
        return False
    bot = cfg()["bot_pattern"] and re.search(cfg()["bot_pattern"], name, re.I)
    if not bot or name in keep or note.get("resolvable"):
        return True
    verdict = cfg()["bot_verdict_pattern"]
    return bool(verdict and re.search(verdict, note.get("body") or ""))

def snapshot(ref, user, keep=()):
    """The MR as a watch sees it: only notes that counts() takes as activity are among the others,
    and the token owner's approvals never count."""
    base_path = "projects/%s/merge_requests/%d" % (ref["project"], ref["iid"])
    mr = get(ref["host"], base_path)
    notes = get(ref["host"], base_path + "/notes?sort=desc&order_by=updated_at&per_page=50")
    approvals = get(ref["host"], base_path + "/approvals")
    keep = set(keep)
    others = [n for n in notes if counts(n, user, keep)]
    pipeline = mr.get("head_pipeline") or {}
    return {
        "state": mr.get("state"),
        "conflicts": bool(mr.get("has_conflicts")),
        "pipeline": pipeline.get("status"),
        "pipeline_id": pipeline.get("id"),
        "approvers": sorted(a["user"]["username"] for a in approvals.get("approved_by", []) if a["user"]["username"] != user),
        "max_note": max([n["id"] for n in notes] or [0]),
        "merge_status": mr.get("detailed_merge_status"),
        "others": [(n["id"], n["author"]["username"]) for n in others],
        "title": mr.get("title", ""),
    }

READY = "ready to merge"

def events(entry, snap):
    """What changed since the baseline stored on the snooze entry, as short phrases."""
    base = entry.get("mr_base") or {}
    ev = []
    closed = snap["state"] in ("merged", "closed") and base.get("state") == "opened"
    if entry.get("mr_mode") == "merge":
        return [snap["state"]] if closed else []
    new = [u for (nid, u) in snap["others"] if nid > base.get("max_note", 0)]
    if new:
        ev.append("%d new comment%s (%s)" % (len(new), "" if len(new) == 1 else "s", ", ".join(sorted(set(new)))))
    for a in snap["approvers"]:
        if a not in base.get("approvers", []):
            ev.append("approved by " + a)
    # A pipeline that fails counts once; a later pipeline, started by a new push, can fail again.
    new_pipeline = "pipeline_id" in base and snap.get("pipeline_id") != base["pipeline_id"]
    if snap["pipeline"] == "failed" and (base.get("pipeline") != "failed" or new_pipeline):
        ev.append("pipeline failed")
    if snap["conflicts"] and not base.get("conflicts"):
        ev.append("has conflicts")
    # Approved as required, threads resolved, pipeline passed. Drafts report draft_status instead.
    if snap.get("merge_status") == "mergeable" and base.get("merge_status") != "mergeable" and not closed:
        ev.append(READY)
    if closed:
        ev.append(snap["state"])
    return ev
