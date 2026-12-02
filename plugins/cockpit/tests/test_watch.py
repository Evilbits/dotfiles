"""MR watches: a session that creates an MR is continued when the MR has activity."""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from cockpit import cli, config, gitlab, tmux, ui, wake, watch  # noqa: E402
from cockpit.index import new_state  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
URL = "https://gitlab.com/doxyme/code/doxyme-core/-/merge_requests/187"
STATE = dict(new_state(SID, "-repo"), cwd="/tmp", first_ts="2026-12-01T09:00:00Z", ai_title="Add the watch")

def mcp_response(body):
    return [{"type": "text", "text": json.dumps(body)}]

class CreatedMr(unittest.TestCase):
    """The PostToolUse hook gets the tool's name, input and response; only a created MR counts."""

    def test_bash_with_claudes_own_record_of_a_created_mr(self):
        resp = {"stdout": "remote: \n" + URL, "gitOperation": {"pr": {"number": 187, "url": URL, "action": "created"}}}
        self.assertEqual(watch.created_mr("Bash", {"command": "git push && glab mr create --fill"}, resp), URL)

    def test_glab_mr_create_without_the_record_uses_the_last_link_printed(self):
        out = "Creating draft merge request for b into master\n\n" + URL + "\n"
        self.assertEqual(watch.created_mr("Bash", {"command": "glab mr create --draft"}, {"stdout": out}), URL)

    def test_a_push_alone_is_not_a_created_mr(self):
        out = "remote: To create a merge request for b, visit:\nremote:   https://gitlab.com/g/p/-/merge_requests/new?merge_request%5Bsource_branch%5D=b\n"
        self.assertIsNone(watch.created_mr("Bash", {"command": "git push -u origin b"}, {"stdout": out}))
        self.assertIsNone(watch.created_mr("Bash", {"command": "glab mr view 187"}, {"stdout": URL}))

    def test_a_command_that_only_mentions_glab_mr_create_is_not_one(self):
        # Claude Code's own record fires on these too: a search for the words, a script that prints them.
        resp = {"stdout": URL, "gitOperation": {"pr": {"number": 187, "url": URL, "action": "created"}}}
        for cmd in ("grep -rl 'glab mr create' ~/.claude/projects | head",
                    "python3 - <<'EOF'\nprint('glab mr create')\nEOF",
                    "echo glab-mr-create-docs"):
            self.assertIsNone(watch.created_mr("Bash", {"command": cmd}, resp), cmd)

    def test_glab_mr_create_inside_a_compound_command_counts(self):
        for cmd in ("cd x && git push -u origin b && glab mr create --fill", "URL=$(glab mr create -f) ; echo $URL",
                    "glab  mr create --title \"feat: x\" --description \"$(cat body.md)\"",
                    "git commit -m \"Link the project's thread\" && git push; glab mr create --fill --yes",
                    "glab mr create --description 'It'\"'\"'s done' --yes",
                    "python3 - <<'EOF'\nprint(\"it's\")\nEOF\nglab mr create --fill"):
            self.assertEqual(watch.created_mr("Bash", {"command": cmd}, {"stdout": URL}), URL, cmd)

    def test_a_placeholder_link_in_the_output_is_not_an_mr(self):
        # A hook that blocked `glab mr create` printed an example link (session 817dad1c, 2026-12).
        out = "PreToolUse:Bash hook error: link !168 as [!168](https://gitlab.com/<group>/<project>/-/merge_requests/168)."
        self.assertIsNone(watch.created_mr("Bash", {"command": "glab mr create --fill"}, out))

    def test_bash_record_of_an_updated_mr_is_not_a_created_one(self):
        resp = {"stdout": URL, "gitOperation": {"pr": {"number": 187, "url": URL, "action": "updated"}}}
        self.assertIsNone(watch.created_mr("Bash", {"command": "glab mr update 187"}, resp))

    def test_mcp_create_uses_web_url_even_when_the_description_links_other_mrs(self):
        body = {"iid": 187, "description": "Follows https://gitlab.com/g/p/-/merge_requests/9", "web_url": URL}
        for name in ("mcp__gitLab__save_merge_request", "mcp__claude_ai_Gitlab__save_merge_request"):
            self.assertEqual(watch.created_mr(name, {"project_id": "p", "title": "t"}, mcp_response(body)), URL, name)
            self.assertEqual(watch.created_mr(name, {"project_id": "p"}, json.dumps(body)), URL, name)

    def test_mcp_update_is_not_a_created_mr(self):
        body = {"iid": 187, "web_url": URL}
        self.assertIsNone(watch.created_mr("mcp__gitLab__save_merge_request", {"project_id": "p", "merge_request_iid": 187}, mcp_response(body)))

    def test_other_tools_are_ignored(self):
        self.assertIsNone(watch.created_mr("Read", {"file_path": "x"}, URL))

class Registered(unittest.TestCase):
    def test_the_post_tool_use_hook_matches_the_tools_that_create_mrs(self):
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        hooks = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["PostToolUse"]
        entry = next(h for h in hooks if "--watch-hook" in h["hooks"][0]["command"])
        matches = lambda name: re.fullmatch(entry["matcher"], name) is not None  # noqa: E731
        for name in ("Bash", "mcp__gitLab__save_merge_request", "mcp__claude_ai_Gitlab__save_merge_request"):
            self.assertTrue(matches(name), name)
        for name in ("Read", "mcp__gitLab__save_note", "BashOutput"):
            self.assertFalse(matches(name), name)

class Store(unittest.TestCase):
    def setUp(self):
        self.saved = watch.WATCHES
        watch.WATCHES = os.path.join(tempfile.mkdtemp(), "watches.json")

    def tearDown(self):
        watch.WATCHES = self.saved

    def test_adding_twice_keeps_the_first_baseline(self):
        ref = gitlab.mr_ref(URL)
        watch.add(SID, ref)
        watch.update(SID, watch.key(ref), mr_base={"state": "opened"})
        watch.add(SID, ref)
        self.assertEqual(watch.load()[SID][watch.key(ref)]["mr_base"], {"state": "opened"})

    def test_text_names_every_watched_mr(self):
        watch.add(SID, gitlab.mr_ref(URL))
        self.assertEqual(watch.text(watch.load().get(SID)), "👁 !187")
        self.assertEqual(watch.text(None), "")

    def test_rearm_is_a_compare_and_set(self):
        ref = gitlab.mr_ref(URL)
        watch.add(SID, ref)
        k = watch.key(ref)
        watch.update(SID, k, mr_base={"max_note": 1})
        self.assertTrue(watch.rearm(SID, k, {"max_note": 1}, {"max_note": 5}, ended=False))
        # A second wake that read the old baseline cannot fire the same events again.
        self.assertFalse(watch.rearm(SID, k, {"max_note": 1}, {"max_note": 5}, ended=False))
        self.assertTrue(watch.rearm(SID, k, {"max_note": 5}, {"max_note": 6}, ended=True))
        self.assertNotIn(SID, watch.load())

    def test_a_watch_follows_its_session_to_a_new_id(self):
        # The MR was created while the conversation had id "old"; a compaction then continued it
        # as SID, so the minute job reads the watch under SID and writes back under SID.
        ref, other = gitlab.mr_ref(URL), gitlab.mr_ref(URL.replace("187", "190"))
        watch.add("old", ref)
        k = watch.key(ref)
        with mock.patch.object(watch, "canonical", side_effect=lambda s: SID if s == "old" else s):
            watch.add(SID, other)
            self.assertEqual(set(watch.load()[SID]), {k, watch.key(other)})
            watch.update(SID, k, mr_base={"max_note": 1})
            self.assertEqual(watch.load()[SID][k]["mr_base"], {"max_note": 1})
            self.assertTrue(watch.rearm(SID, k, {"max_note": 1}, {"max_note": 2}, ended=False))
            self.assertEqual(watch.load()[SID][k]["mr_base"], {"max_note": 2})
            watch.remove(SID, k)
            self.assertEqual(set(watch.load()[SID]), {watch.key(other)})

class Prompt(unittest.TestCase):
    MR = {"iid": 187, "url": URL}

    def test_activity(self):
        self.assertEqual(watch.prompt(self.MR, ["2 new comments (jane.doe)", "pipeline failed"], "opened"),
                         "Cockpit: !187 has activity: 2 new comments (jane.doe); pipeline failed. Read it and handle what you can; ask me only for decisions. " + URL)

    def test_merged_says_so_so_the_session_moves_on(self):
        text = watch.prompt(self.MR, ["merged"], "merged")
        self.assertTrue(text.startswith("Cockpit: !187 merged."), text)
        self.assertIn("next step", text)

    def test_one_line_only(self):
        self.assertNotIn("\n", watch.prompt(self.MR, ["1 new comment (a\nb)"], "opened"))

class Hook(unittest.TestCase):
    def setUp(self):
        self.saved = (watch.WATCHES, wake.log, config._cfg)
        watch.WATCHES = os.path.join(tempfile.mkdtemp(), "watches.json")
        wake.log = lambda msg: None
        config._cfg = dict(config.DEFAULTS)
        self.env = mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"})
        self.env.start()

    def tearDown(self):
        watch.WATCHES, wake.log, config._cfg = self.saved
        self.env.stop()

    def run_hook(self, payload):
        sys.stdin = io.StringIO(json.dumps(payload))
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--watch-hook"], "/nowhere/cockpit")
        return out.getvalue()

    CREATE = {"session_id": SID, "tool_name": "Bash", "tool_input": {"command": "glab mr create"}, "tool_response": {"stdout": URL}}

    def test_creating_an_mr_starts_a_watch_without_snoozing(self):
        out = self.run_hook(self.CREATE)
        self.assertIn(SID, watch.load())
        self.assertIn("!187", json.loads(out)["systemMessage"])

    def test_off_in_the_config(self):
        config._cfg["watch_created_mrs"] = False
        self.assertEqual(self.run_hook(self.CREATE), "")
        self.assertEqual(watch.load(), {})

    def test_a_headless_run_is_not_watched(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.run_hook(self.CREATE)
        self.assertEqual(watch.load(), {})

    def test_anything_else_is_quiet(self):
        self.assertEqual(self.run_hook({"session_id": SID, "tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": {"stdout": ""}}), "")
        self.assertEqual(self.run_hook({}), "")

def note(nid, user, body="", resolvable=False, type=None):
    return {"id": nid, "system": False, "author": {"username": user}, "body": body, "resolvable": resolvable, "type": type}

BUGBOT = "project_47790772_bot_78ad0b93bedc73bbf8311d7f334437c3"
BLITZEN = "doxyme-auditor-agent"

class Snapshot(unittest.TestCase):
    """Only other people's activity, plus allowed review bots, wakes a watch."""

    def snap(self, notes, approvers=(), pipeline=None, keep=(), merge_status="not_approved"):
        def fake_get(host, path):
            if path.endswith("/notes?sort=desc&order_by=updated_at&per_page=50"):
                return notes
            if path.endswith("/approvals"):
                return {"approved_by": [{"user": {"username": a}} for a in approvers]}
            return {"state": "opened", "head_pipeline": pipeline, "title": "t", "detailed_merge_status": merge_status}
        with mock.patch.object(gitlab, "get", side_effect=fake_get):
            return gitlab.snapshot(gitlab.mr_ref(URL), "me", keep=keep)

    def test_own_notes_and_other_bots_are_ignored_but_an_allowed_bot_counts(self):
        s = self.snap([note(3, "me"), note(4, "project_1_bot_x"), note(5, "doxyme-auditor-agent-bot")], keep=["doxyme-auditor-agent-bot"])
        self.assertEqual([u for _, u in s["others"]], ["doxyme-auditor-agent-bot"])

    def test_a_bot_finding_in_a_resolvable_thread_counts(self):
        """Cursor Bugbot's finding on doxyme-core !23361 (2026-12-02) was dropped as a bot comment."""
        s = self.snap([note(7, BUGBOT, "### Import walk breaks on macOS tmpdir", resolvable=True, type="DiffNote"),
                       note(6, BUGBOT, "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes")])
        self.assertEqual(s["others"], [(7, BUGBOT)])

    def test_a_bot_reply_in_a_resolvable_thread_counts(self):
        s = self.snap([note(8, BLITZEN, "Resolved in d6af74d: the README now says so.", resolvable=True, type="DiffNote")])
        self.assertEqual(s["others"], [(8, BLITZEN)])

    def test_a_bot_review_verdict_counts(self):
        s = self.snap([note(9, BLITZEN, "**Review: changes needed** (head 40b946a)\n\nThis change cannot merge yet.")])
        self.assertEqual(s["others"], [(9, BLITZEN)])

    def test_blitzens_status_notes_do_not_count(self):
        s = self.snap([note(10, BLITZEN, "\U0001f916 Reviewing d6af74d."),
                       note(11, BLITZEN, "\U0001f916 Talked about in #blitz: https://doxyme.slack.com/archives/x")])
        self.assertEqual(s["others"], [])
        self.assertEqual(s["max_note"], 11)

    def test_a_bot_named_in_watch_bots_counts_for_every_note(self):
        s = self.snap([note(10, BLITZEN, "\U0001f916 Reviewing d6af74d.")], keep=[BLITZEN])
        self.assertEqual(s["others"], [(10, BLITZEN)])

    def test_people_count_whatever_they_write(self):
        s = self.snap([note(12, "jane.doe", "lgtm")])
        self.assertEqual(s["others"], [(12, "jane.doe")])

    def test_the_defaults_name_no_bot_to_keep(self):
        self.assertEqual(config.DEFAULTS["watch_bots"], [])

    def test_own_approval_is_not_activity(self):
        self.assertEqual(self.snap([], approvers=["me", "jane"])["approvers"], ["jane"])

    def test_a_new_pipeline_failing_after_an_earlier_failure_wakes(self):
        base = gitlab.base(self.snap([], pipeline={"id": 1, "status": "failed"}))
        running = self.snap([], pipeline={"id": 2, "status": "running"})
        self.assertEqual(gitlab.events({"mr_base": base}, running), [])
        failed = self.snap([], pipeline={"id": 2, "status": "failed"})
        self.assertEqual(gitlab.events({"mr_base": base}, failed), ["pipeline failed"])

    def test_a_pipeline_started_by_its_own_push_does_not_wake(self):
        base = gitlab.base(self.snap([], pipeline={"id": 1, "status": "success"}))
        self.assertEqual(gitlab.events({"mr_base": base}, self.snap([], pipeline={"id": 2, "status": "running"})), [])

    def test_the_merge_status_is_part_of_the_baseline(self):
        self.assertEqual(gitlab.base(self.snap([], merge_status="mergeable"))["merge_status"], "mergeable")

CAPTURE = ("some output\n\x1b[38;5;244m" + "─" * 40 + "\x1b[39m\n%s\n\x1b[38;5;244m" + "─" * 40 + "\x1b[39m\n"
           "  Opus · medium | repo\n  ⏵⏵ auto mode on\n")

class PromptBox(unittest.TestCase):
    def test_empty_box(self):
        self.assertEqual(tmux.typed_in_box(CAPTURE % "\x1b[39m❯ "), "")

    def test_top_border_may_carry_the_session_name(self):
        named = CAPTURE.replace("─" * 40, "─" * 40 + " PROD-12300: Add call block ─", 1)
        self.assertEqual(tmux.typed_in_box(named % "❯ "), "")

    def test_a_draft_is_found(self):
        self.assertEqual(tmux.typed_in_box(CAPTURE % "\x1b[39m❯ fix the te"), "fix the te")

    def test_ghost_suggestion_counts_as_empty(self):
        self.assertEqual(tmux.typed_in_box(CAPTURE % "\x1b[39m❯ \x1b[2mTry \"run the tests\"\x1b[22m"), "")
        self.assertEqual(tmux.typed_in_box(CAPTURE % "❯ \x1b[38;5;246mPress up to edit\x1b[39m"), "")

    def test_coloured_typed_text_is_still_a_draft(self):
        self.assertEqual(tmux.typed_in_box(CAPTURE % "❯ \x1b[38;5;153m/review\x1b[39m now"), "/review now")

    def test_no_box_means_a_dialog_is_open(self):
        self.assertIsNone(tmux.typed_in_box("Do you want to proceed?\n❯ 1. Yes\n  2. No\n"))

class PaneReady(unittest.TestCase):
    def fake(self, in_mode="0", clients="", box=CAPTURE % "❯ "):
        def run(*args):
            out = ""
            if args[0] == "list-panes":
                out = "%5\n%6\n"
            elif args[0] == "display-message":
                out = in_mode + "\n"
            elif args[0] == "list-clients":
                out = clients
            elif args[0] == "capture-pane":
                out = box
            return mock.Mock(returncode=0, stdout=out)
        return mock.patch.object(tmux, "tmux", side_effect=run)

    def test_ready(self):
        with self.fake(clients="%d\t%%5\n" % (time.time() - 600)):
            self.assertIsNone(tmux.pane_ready("s:@1.%5", 120))

    def test_recent_keys_in_that_pane_wait(self):
        with self.fake(clients="%d\t%%5\n" % (time.time() - 30)):
            self.assertIn("typed", tmux.pane_ready("s:@1.%5", 120))

    def test_recent_keys_in_another_pane_do_not_count(self):
        with self.fake(clients="%d\t%%6\n" % (time.time() - 5)):
            self.assertIsNone(tmux.pane_ready("s:@1.%5", 120))

    def test_draft_copy_mode_and_gone_panes_wait(self):
        with self.fake(box=CAPTURE % "❯ half a thought"):
            self.assertIn("draft", tmux.pane_ready("s:@1.%5", 120))
        with self.fake(in_mode="1"):
            self.assertIn("copy mode", tmux.pane_ready("s:@1.%5", 120))
        with self.fake():
            self.assertIn("gone", tmux.pane_ready("s:@1.%9", 120))

class Wake(unittest.TestCase):
    """The minute job's part: baseline, notify once, continue the session once, re-arm."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = (watch.WATCHES, config._cfg)
        watch.WATCHES = os.path.join(self.dir, "watches.json")
        config._cfg = dict(config.DEFAULTS, auto_continue=True)
        self.logs, self.notes, self.typed, self.opened = [], [], [], []
        self.snap = {"state": "opened", "conflicts": False, "pipeline": "running", "pipeline_id": 1, "approvers": [], "max_note": 10, "others": [], "title": "t"}
        self.live = {}
        self.ready = None
        self.patches = [
            mock.patch.object(wake, "log", side_effect=self.logs.append),
            mock.patch.object(wake, "notify", side_effect=lambda title, body, sid, entry: self.notes.append(body)),
            mock.patch.object(gitlab, "snapshot", side_effect=lambda ref, user, keep=(): dict(self.snap)),
            mock.patch.object(wake, "pane_ready", side_effect=lambda pane, idle: self.ready),
            mock.patch.object(wake, "type_prompt", side_effect=lambda pane, text: self.typed.append((pane, text)) or True),
            mock.patch.object(wake, "open_session", side_effect=lambda st, origin=None, prompt=None: self.opened.append(prompt) or "resumed in s:@9.%9"),
            mock.patch.object(wake, "available", return_value=True),
        ]
        for p in self.patches:
            p.start()
        watch.add(SID, gitlab.mr_ref(URL))

    def tearDown(self):
        for p in self.patches:
            p.stop()
        watch.WATCHES, config._cfg = self.saved

    def tick(self):
        wake.check_watches("/nowhere/cockpit", [STATE], self.live, "me")

    def comment(self, nid=11, who="jane.doe"):
        self.snap = dict(self.snap, max_note=nid, others=[(nid, who)])

    def test_first_tick_takes_the_baseline_and_fires_nothing(self):
        self.tick()
        self.assertEqual(watch.load()[SID][watch.key(gitlab.mr_ref(URL))]["mr_base"]["max_note"], 10)
        self.assertEqual((self.notes, self.typed, self.opened), ([], [], []))

    def test_idle_session_in_tmux_gets_the_prompt_once(self):
        self.live = {SID: {"status": "idle", "tmux": "s:@1.%5"}}
        self.tick()
        self.comment()
        self.tick()
        self.tick()
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.typed[0][0], "s:@1.%5")
        self.assertIn("!187 has activity: 1 new comment (jane.doe)", self.typed[0][1])
        self.assertEqual(len(self.notes), 1)
        self.assertTrue(any(SID[:8] in l and "Cockpit: !187" in l for l in self.logs), self.logs)

    def test_typing_waits_and_notifies_once_then_continues(self):
        self.live = {SID: {"status": "busy", "tmux": "s:@1.%5"}}
        self.ready = "you typed there 30s ago"
        self.tick()
        self.comment()
        self.tick()
        self.live = {SID: {"status": "idle", "tmux": "s:@1.%5"}}
        self.tick()
        self.assertEqual((self.typed, len(self.notes)), ([], 1))
        self.ready = None
        self.tick()
        self.assertEqual(len(self.typed), 1)

    def test_a_session_mid_turn_that_nobody_touches_gets_the_prompt_queued(self):
        # Claude Code queues what is typed during a turn and answers it after; a session that stayed
        # busy held the prompt for good (!23101, 2026-12-02: "waits for !23101: mid-turn").
        self.live = {SID: {"status": "busy", "tmux": "s:@1.%5"}}
        self.tick()
        self.comment()
        self.tick()
        self.tick()
        self.assertEqual(len(self.typed), 1)
        self.assertIn("!187 has activity", self.typed[0][1])

    def test_a_busy_background_session_still_waits(self):
        self.live = {SID: {"status": "busy", "kind": "bg"}}
        self.tick()
        self.comment()
        self.tick()
        self.assertEqual((self.typed, self.opened), ([], []))

    def test_one_prompt_per_session_a_minute(self):
        # Two MRs with news: the second prompt waits for the next minute rather than landing on the first.
        watch.add(SID, gitlab.mr_ref(URL.replace("187", "188")))
        self.live = {SID: {"status": "busy", "tmux": "s:@1.%5"}}
        self.tick()
        self.comment()
        self.tick()
        self.assertEqual(len(self.typed), 1)
        self.tick()
        self.assertEqual(len(self.typed), 2)
        self.assertNotEqual(self.typed[0][1], self.typed[1][1])

    def test_closed_session_is_reopened_with_the_prompt(self):
        self.tick()
        self.comment()
        self.tick()
        self.assertEqual(len(self.opened), 1)
        self.assertIn("!187 has activity", self.opened[0])

    def test_a_failed_reopen_is_retried(self):
        self.tick()
        self.comment()
        with mock.patch.object(wake, "open_session", return_value="still starting at s:@9.%9"):
            self.tick()
        self.tick()
        self.assertEqual(len(self.opened), 1)

    def test_running_outside_tmux_waits(self):
        self.live = {SID: {"status": "idle"}}
        self.tick()
        self.comment()
        self.tick()
        self.assertEqual((self.typed, self.opened, len(self.notes)), ([], [], 1))

    def test_merge_continues_with_the_news_and_ends_the_watch(self):
        self.live = {SID: {"status": "idle", "tmux": "s:@1.%5"}}
        self.tick()
        self.snap = dict(self.snap, state="merged")
        self.tick()
        self.assertTrue(self.typed[0][1].startswith("Cockpit: !187 merged."))
        self.assertNotIn(SID, watch.load())

    def test_auto_continue_off_only_notifies_and_rearms(self):
        config._cfg["auto_continue"] = False
        self.live = {SID: {"status": "idle", "tmux": "s:@1.%5"}}
        self.tick()
        self.comment()
        self.tick()
        self.tick()
        self.assertEqual((self.typed, self.opened, len(self.notes)), ([], [], 1))

    def merge_status(self, status="mergeable"):
        self.snap = dict(self.snap, merge_status=status)

    def test_ready_to_merge_notifies_once_without_a_prompt(self):
        self.live = {SID: {"status": "idle", "tmux": "s:@1.%5"}}
        self.merge_status("ci_still_running")
        self.tick()
        self.merge_status()
        self.tick()
        self.tick()
        self.assertEqual((self.typed, self.opened), ([], []))
        self.assertEqual(len(self.notes), 1)
        self.assertIn("!187 ready to merge", self.notes[0])
        self.assertEqual(watch.load()[SID][watch.key(gitlab.mr_ref(URL))]["mr_base"]["merge_status"], "mergeable")

    def test_ready_to_merge_waits_for_no_one(self):
        self.merge_status("ci_still_running")
        self.tick()
        self.merge_status()
        self.tick()
        self.tick()
        self.assertEqual((self.opened, len(self.notes)), ([], 1))

    def test_ready_to_merge_fires_again_after_a_drop_but_not_after_a_recheck(self):
        self.merge_status("ci_still_running")
        self.tick()
        self.merge_status()
        self.tick()
        self.merge_status("checking")
        self.tick()
        self.merge_status()
        self.tick()
        self.assertEqual(len(self.notes), 1)
        self.merge_status("discussions_not_resolved")
        self.tick()
        self.merge_status()
        self.tick()
        self.assertEqual(len(self.notes), 2)

    def test_with_other_activity_the_prompt_mentions_it(self):
        self.live = {SID: {"status": "idle", "tmux": "s:@1.%5"}}
        self.merge_status("not_approved")
        self.tick()
        self.snap = dict(self.snap, approvers=["jane.doe"])
        self.merge_status()
        self.tick()
        self.assertEqual(len(self.typed), 1)
        self.assertIn("approved by jane.doe; ready to merge", self.typed[0][1])

    def test_an_mr_already_merged_when_first_seen_is_dropped(self):
        self.snap = dict(self.snap, state="merged")
        self.tick()
        self.assertNotIn(SID, watch.load())

class WholeWake(unittest.TestCase):
    """wake.wake() from start to end with only the outside world stubbed: a crash anywhere in it stops
    every snooze and watch (an `events` local once shadowed the events module, 2026-12-02)."""

    def setUp(self):
        from cockpit import events, mrs, snooze, tmux as tmux_mod
        self.dir = tempfile.mkdtemp()
        self.notes = []
        self.snap = {"state": "opened", "conflicts": False, "pipeline": "running", "pipeline_id": 1, "approvers": [], "max_note": 10, "others": [], "title": "t"}
        self.patches = [
            mock.patch.object(watch, "WATCHES", os.path.join(self.dir, "watches.json")),
            mock.patch.object(snooze, "SNOOZE", os.path.join(self.dir, "snooze.json")),
            mock.patch.object(events, "EVENTS", os.path.join(self.dir, "events.jsonl")),
            mock.patch.object(events, "bar_running", return_value=True),
            mock.patch.object(config, "_cfg", dict(config.DEFAULTS, auto_continue=True)),
            mock.patch.object(mrs, "refresh_wanted"),
            mock.patch.object(tmux_mod, "mark_windows"),
            mock.patch.object(wake, "index_sessions", return_value=([STATE], {SID: 0})),
            mock.patch.object(wake, "live_sessions", return_value={}),
            mock.patch.object(wake, "primary_ticket", return_value="PROD-1"),
            mock.patch.object(wake, "tmux"),
            mock.patch.object(wake, "log"),
            mock.patch.object(wake, "available", return_value=False),
            mock.patch.object(wake, "open_session", return_value="resumed in s:@9.%9"),
            mock.patch.object(gitlab, "me", return_value="me"),
            mock.patch.object(gitlab, "snapshot", side_effect=lambda ref, user, keep=(): dict(self.snap)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.events = events

    def test_nothing_to_do(self):
        wake.wake("/nowhere/cockpit")
        self.assertEqual(self.events.load(), [])

    def test_a_due_snooze_and_watch_activity_reach_cockpit_bar(self):
        from cockpit import snooze
        snooze.put(SID, {"until": time.time() - 5})
        watch.add(SID, gitlab.mr_ref(URL))
        wake.wake("/nowhere/cockpit")
        self.snap = dict(self.snap, max_note=11, others=[(11, "jane.doe")])
        wake.wake("/nowhere/cockpit")
        titles = [e["title"] for e in self.events.load()]
        self.assertEqual(titles, ["Claude session due", "MR activity"])
        self.assertTrue(snooze.load()[SID].get("due"))

class WholeWakeWithGitLab(unittest.TestCase):
    """wake.wake() end to end with only GitLab's HTTP answers stubbed, so the real snapshot decides
    which bot notes wake the session: a Bugbot finding does, a Blitzen "Reviewing" note does not."""

    def setUp(self):
        from cockpit import events, mrs, snooze, tmux as tmux_mod
        self.dir = tempfile.mkdtemp()
        self.notes = [note(10, "jane.doe", "first look")]
        self.patches = [
            mock.patch.object(watch, "WATCHES", os.path.join(self.dir, "watches.json")),
            mock.patch.object(snooze, "SNOOZE", os.path.join(self.dir, "snooze.json")),
            mock.patch.object(events, "EVENTS", os.path.join(self.dir, "events.jsonl")),
            mock.patch.object(events, "bar_running", return_value=True),
            mock.patch.object(config, "_cfg", dict(config.DEFAULTS, auto_continue=True)),
            mock.patch.object(mrs, "refresh_wanted"),
            mock.patch.object(tmux_mod, "mark_windows"),
            mock.patch.object(wake, "index_sessions", return_value=([STATE], {SID: 0})),
            mock.patch.object(wake, "live_sessions", return_value={}),
            mock.patch.object(wake, "primary_ticket", return_value="PROD-1"),
            mock.patch.object(wake, "tmux"),
            mock.patch.object(wake, "log"),
            mock.patch.object(wake, "available", return_value=False),
            mock.patch.object(wake, "open_session", return_value="resumed in s:@9.%9"),
            mock.patch.object(gitlab, "me", return_value="me"),
            mock.patch.object(gitlab, "get", side_effect=self.fake_get),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.events = events
        watch.add(SID, gitlab.mr_ref(URL))
        wake.wake("/nowhere/cockpit")

    def fake_get(self, host, path):
        if "/notes?" in path:
            return sorted(self.notes, key=lambda n: -n["id"])
        if path.endswith("/approvals"):
            return {"approved_by": []}
        return {"state": "opened", "head_pipeline": {"id": 1, "status": "running"}, "title": "t", "detailed_merge_status": "not_approved"}

    def activity(self):
        return [e["body"] for e in self.events.load() if e["title"] == "MR activity"]

    def test_blitzen_reviewing_note_does_not_wake(self):
        self.notes.append(note(11, BLITZEN, "\U0001f916 Reviewing d6af74d."))
        wake.wake("/nowhere/cockpit")
        self.assertEqual(self.activity(), [])

    def test_bugbot_diff_note_wakes(self):
        self.notes.append(note(11, BLITZEN, "\U0001f916 Reviewing d6af74d."))
        self.notes.append(note(12, BUGBOT, "### Import walk breaks on macOS tmpdir", resolvable=True, type="DiffNote"))
        wake.wake("/nowhere/cockpit")
        self.assertEqual(len(self.activity()), 1)
        self.assertIn("1 new comment (%s)" % BUGBOT, self.activity()[0])

class Shown(unittest.TestCase):
    def test_status_line_and_picker_show_the_eye(self):
        w = {SID: {"g!187": {"mr": {"iid": 187, "url": URL}}}}
        with mock.patch.object(watch, "load", return_value=w), \
             mock.patch("cockpit.snooze.load", return_value={}), \
             mock.patch.object(ui, "user_names", return_value={}), \
             mock.patch("cockpit.mrs.session_mrs", return_value=[]):
            self.assertEqual(ui.statusline_fields(STATE, SID).split("\t")[1], "👁 !187")
            row = ui.rows([STATE], {}, {})[0]
        self.assertIn("👁 !187", row)

if __name__ == "__main__":
    unittest.main()
