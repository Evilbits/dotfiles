"""Notifications go to Cockpit Bar through an events file when it runs: with Do Not Disturb on and only
Cockpit Bar allowed, terminal-notifier's notifications were dropped while it exited 0 (2026-12-02)."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from cockpit import events, wake  # noqa: E402

class EventsFile(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(events, "EVENTS", os.path.join(tempfile.mkdtemp(), "events.jsonl"))
        p.start()
        self.addCleanup(p.stop)

    def test_each_post_is_one_line_with_its_own_id(self):
        a = events.post("MR activity", "PROD-1 · Work — !1 approved", "sid-1")
        b = events.post("MR activity", "PROD-1 · Work — !1 approved", "sid-1")
        lines = [json.loads(l) for l in open(events.EVENTS)]
        self.assertEqual([e["id"] for e in lines], [a, b])
        self.assertNotEqual(a, b)
        self.assertEqual({k: lines[0][k] for k in ("title", "body", "session")},
                         {"title": "MR activity", "body": "PROD-1 · Work — !1 approved", "session": "sid-1"})

    def test_load_returns_the_recent_ones_oldest_first(self):
        events.post("a", "1", "s")
        events.post("b", "2", "s")
        self.assertEqual([e["title"] for e in events.load()], ["a", "b"])
        self.assertEqual(events.load(since=time.time() + 60), [])

    def test_old_events_are_dropped_when_a_new_one_is_written(self):
        with open(events.EVENTS, "w") as f:
            f.write(json.dumps({"id": "old", "ts": time.time() - events.KEEP - 60, "title": "t", "body": "b", "session": "s"}) + "\n")
            f.write("not json\n")
        events.post("new", "b", "s")
        self.assertEqual([e["title"] for e in events.load()], ["new"])

    def test_a_missing_file_is_no_events(self):
        self.assertEqual(events.load(), [])

    def test_ensure_creates_the_file_and_keeps_what_is_in_it(self):
        events.ensure()
        self.assertTrue(os.path.exists(events.EVENTS))
        events.post("a", "1", "s")
        events.ensure()
        self.assertEqual(len(events.load()), 1)

class Notify(unittest.TestCase):
    def setUp(self):
        self.runs, self.posted = [], []
        for p in (mock.patch.object(wake.subprocess, "run", side_effect=lambda args, **kw: self.runs.append(args) or mock.Mock(returncode=0, stderr="")),
                  mock.patch.object(wake.bar_events, "post", side_effect=lambda *a: self.posted.append(a) or "id1"),
                  mock.patch.object(wake, "tmux"), mock.patch.object(wake, "log")):
            p.start()
            self.addCleanup(p.stop)

    def test_with_cockpit_bar_running_the_event_goes_to_it_and_nothing_else_pops_up(self):
        with mock.patch.object(wake.bar_events, "bar_running", return_value=True):
            wake.notify("MR activity", "!1 approved", "sid-1", "/x/cockpit")
        self.assertEqual(self.posted, [("MR activity", "!1 approved", "sid-1")])
        self.assertEqual(self.runs, [])

    def test_without_cockpit_bar_terminal_notifier_or_osascript_is_the_fallback(self):
        with mock.patch.object(wake.bar_events, "bar_running", return_value=False):
            wake.notify("MR activity", "!1 approved", "sid-1", "/x/cockpit")
        self.assertEqual(self.posted, [])
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(os.path.basename(self.runs[0][0]) in ("terminal-notifier", "osascript"), self.runs)

if __name__ == "__main__":
    unittest.main()
