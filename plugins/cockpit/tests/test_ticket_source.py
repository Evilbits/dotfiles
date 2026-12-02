"""Which ticket a session is filed under when it names several: the work decides, not a mention.

Session 08bc9326 implemented PROD-15440 and opened a dozen MRs for it, then was asked "PROD-12103 is
this something we can find with linting rules?" and was filed under PROD-12103 (2026-12-02)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from cockpit import index, mrs  # noqa: E402

MR = "https://gitlab.com/doxyme/code/doxyme-core/-/merge_requests/%d"

def user(text, branch="HEAD"):
    return json.dumps({"type": "user", "gitBranch": branch, "message": {"role": "user", "content": text},
                       "timestamp": "2026-12-01T10:00:00Z"}, separators=(",", ":"))

def command(name, args=""):
    return user("<command-name>/%s</command-name>\n<command-message>%s</command-message>\n<command-args>%s</command-args>" % (name, name, args))

def tool(name, **inputs):
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": name, "input": inputs}]}}, separators=(",", ":"))

def said(text):
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}, separators=(",", ":"))

def created(n):
    return json.dumps({"type": "pr-link", "prNumber": n, "prRepository": "doxyme/code/doxyme-core", "prUrl": MR % n}, separators=(",", ":"))

class TicketSource(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = {}
        for target, attr, value in ((index, "TICKETS", os.path.join(self.dir, "tickets.json")),
                                    (mrs, "MRS", os.path.join(self.dir, "mrs.json"))):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def fetched(self, n, title):
        """The MR as the wake fetched it into the MR cache."""
        self.cache["doxyme/code/doxyme-core!%d" % n] = {"project": "doxyme/code/doxyme-core", "iid": n, "checked": 1, "wanted": 1,
                                                        "mr": {"iid": n, "title": title, "url": MR % n, "state": "opened", "author": "me"}}
        with open(mrs.MRS, "w") as f:
            json.dump(self.cache, f)

    def absorb(self, *lines):
        st = index.new_state("s1", "p")
        for line in lines:
            index.absorb_line(st, line)
        return st

    def test_a_question_about_another_ticket_does_not_take_over_the_session_that_made_mrs(self):
        self.fetched(23101, "test(extensions-common): PROD-15440 - Tests fail on an incomplete capability")
        self.fetched(23281, "feat: PROD-15440 - Move app rules into lint")
        st = self.absorb(command("model"), user("Read the spec and plan it."), created(23101), created(23281),
                         said("PROD-15440 is done"), user("https://doxyme.atlassian.net/browse/PROD-12103 is this something we can find with linting rules?"))
        self.assertEqual(index.primary_ticket(st), "PROD-15440")

    def test_the_ticket_of_its_mrs_beats_the_branch_and_the_first_prompt(self):
        self.fetched(18222, "fix: PROD-12298 - Show the MR")
        st = self.absorb(user("look at PROD-10977 please", branch="PROD-11000-old"), created(18222))
        self.assertEqual(index.primary_ticket(st), "PROD-12298")

    def test_an_mr_without_a_ticket_leaves_the_choice_to_the_next_source(self):
        self.fetched(18222, "chore: NOJIRA - Tidy")
        st = self.absorb(user("go", branch="PROD-11000-tidy"), created(18222))
        self.assertEqual(index.primary_ticket(st), "PROD-11000")

    def test_an_mr_not_fetched_yet_is_asked_for_and_the_branch_decides_meanwhile(self):
        st = self.absorb(user("go", branch="PROD-11000-tidy"), created(18222))
        self.assertEqual(index.primary_ticket(st), "PROD-11000")
        self.assertIn("doxyme/code/doxyme-core!18222", json.load(open(mrs.MRS)))

    def test_the_branch_beats_a_ticket_mentioned_along_the_way(self):
        st = self.absorb(user("carry on", branch="PROD-11000-fix"), user("is PROD-12103 related?", branch="PROD-11000-fix"))
        self.assertEqual(index.primary_ticket(st), "PROD-11000")

    def test_a_ticket_only_asked_about_mid_session_is_not_the_sessions(self):
        st = self.absorb(user("Read the spec and plan it."), user("PROD-12103 is this something we can find with linting rules?"))
        self.assertEqual(index.primary_ticket(st), "")
        self.assertEqual(st["tickets"], {"PROD-12103": 1}, "it stays searchable")

    def test_the_ticket_the_session_opened_with_counts(self):
        st = self.absorb(command("model"), user("https://doxyme.atlassian.net/browse/PROD-12103 implement this"), user("and what about PROD-9?"))
        self.assertEqual(index.primary_ticket(st), "PROD-12103")

    def test_the_implement_skills_ticket_counts(self):
        st = self.absorb(user("Read the spec and plan it."),
                         tool("Skill", skill="doxy-apps:implement", args="https://doxyme.atlassian.net/browse/PROD-15440 — plan approved"),
                         user("what about PROD-12103?"))
        self.assertEqual(index.primary_ticket(st), "PROD-15440")

    def test_a_slash_commands_ticket_counts(self):
        st = self.absorb(user("hello"), command("doxy-apps:implement", "https://doxyme.atlassian.net/browse/PROD-15440"))
        self.assertEqual(index.primary_ticket(st), "PROD-15440")

    def test_a_ticket_in_a_commit_or_branch_the_session_made_counts(self):
        st = self.absorb(user("hello"), user("what about PROD-12103?"),
                         tool("Bash", command="git -C /x commit -m \"feat: PROD-15440 - Add rules\""))
        self.assertEqual(index.primary_ticket(st), "PROD-15440")
        st = self.absorb(user("hello"), tool("Bash", command="git worktree add .worktrees/x -b PROD-15441-rules origin/master"))
        self.assertEqual(index.primary_ticket(st), "PROD-15441")

    def test_a_review_is_filed_under_the_ticket_of_the_mr_it_was_given(self):
        self.fetched(18736, "feat: PROD-12819 - Teleconsent")
        st = self.absorb(command("doxy-apps:review", MR % 18736), said("PROD-9 came up"), user("and PROD-12103?"))
        self.assertEqual(index.primary_ticket(st), "PROD-12819")

    def test_on_a_tie_the_first_mr_the_session_created_wins(self):
        self.fetched(23128, "feat(api-core): PROD-11877 - Let patients get a token")
        self.fetched(23326, "chore: PROD-15440 - Side fix")
        st = self.absorb(user("go"), created(23128), created(23326))
        self.assertEqual(index.primary_ticket(st), "PROD-11877")

    def test_claudes_replies_alone_do_not_file_the_session(self):
        st = self.absorb(user("hello"), said("PROD-15440 PROD-15440 PROD-15440"))
        self.assertEqual(index.primary_ticket(st), "")

    def test_a_key_asked_about_stays_searchable_and_one_claude_named_does_not(self):
        # "I wanted to search for PROD-12666 ... it shows up for multiple sessions even though I haven't
        # started work on it at all." (2026-10-30)
        from cockpit import snooze, ui
        st = self.absorb(user("Read the spec and plan it."), user("is PROD-12103 lintable?"), said("see PROD-9608"))
        with mock.patch.object(snooze, "load", return_value={}), mock.patch.object(ui, "user_names", return_value={}), \
             mock.patch.object(ui.watch, "load", return_value={}):
            row = ui.rows([st], {"s1": 0}, {})[0]
        self.assertEqual(index.primary_ticket(st), "")
        self.assertIn("PROD-12103", row)
        self.assertNotIn("PROD-9608", row)

    def test_a_pin_still_wins_over_everything(self):
        self.fetched(18222, "fix: PROD-12298 - Show the MR")
        st = self.absorb(user("go", branch="PROD-11000-x"), created(18222))
        index.set_ticket("s1", "PROD-1")
        self.assertEqual(index.primary_ticket(st), "PROD-1")

if __name__ == "__main__":
    unittest.main()
