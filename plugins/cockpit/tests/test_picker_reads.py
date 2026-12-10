"""Building the picker's rows reads each state file once, not once per row. A list of ~65 sessions
re-read the ticket pins 130 times and rewrote the MR cache for every review session on every open."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from cockpit import index, mrs  # noqa: E402

MR = "https://gitlab.com/g/p/-/merge_requests/%d"

def bump(path):
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

class PinnedTicketsRead(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "tickets.json")
        p = mock.patch.object(index, "TICKETS", self.path)
        p.start()
        self.addCleanup(p.stop)

    def write(self, pins):
        with open(self.path, "w") as f:
            json.dump(pins, f)

    def test_many_lookups_read_the_pins_once(self):
        self.write({"s1": "PROD-1"})
        with mock.patch.object(index, "load_json", wraps=index.load_json) as load:
            for _ in range(50):
                self.assertEqual(index.pinned_tickets(), {"s1": "PROD-1"})
        self.assertEqual(load.call_count, 1)

    def test_a_rewritten_pin_file_is_read_again(self):
        self.write({"s1": "PROD-1"})
        index.pinned_tickets()
        self.write({"s1": "PROD-2", "s2": ""})
        bump(self.path)
        self.assertEqual(index.pinned_tickets(), {"s1": "PROD-2", "s2": ""})

    def test_changing_the_returned_pins_leaves_the_next_read_alone(self):
        self.write({"s1": "PROD-1"})
        index.pinned_tickets()["s1"] = "PROD-9"
        self.assertEqual(index.pinned_tickets(), {"s1": "PROD-1"})

class MrInterest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "mrs.json")
        p = mock.patch.object(mrs, "MRS", self.path)
        p.start()
        self.addCleanup(p.stop)

    def entry(self, n, wanted):
        return {"project": "g/p", "iid": n, "checked": 1, "wanted": wanted,
                "mr": {"iid": n, "title": "t%d" % n, "url": MR % n, "state": "opened", "author": "me"}}

    def write(self, data):
        with open(self.path, "w") as f:
            json.dump(data, f)

    def test_interest_recorded_lately_is_not_written_again(self):
        self.write({"g/p!%d" % n: self.entry(n, time.time()) for n in range(30)})
        with mock.patch.object(mrs, "updating_json", wraps=mrs.updating_json) as write:
            for n in range(30):
                self.assertEqual(mrs.lookup_url(MR % n)["title"], "t%d" % n)
        self.assertEqual(write.call_count, 0)

    def test_old_interest_is_renewed(self):
        self.write({"g/p!1": self.entry(1, time.time() - 2 * mrs.WANT_EVERY)})
        mrs.lookup_url(MR % 1)
        with open(self.path) as f:
            self.assertGreater(json.load(f)["g/p!1"]["wanted"], time.time() - 60)

    def test_a_link_never_asked_about_is_recorded(self):
        self.assertIsNone(mrs.lookup_url(MR % 7))
        with open(self.path) as f:
            self.assertIn("g/p!7", json.load(f))

if __name__ == "__main__":
    unittest.main()
