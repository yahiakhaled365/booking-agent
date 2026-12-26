"""Run with python -m unittest checks in the UI image without reaching the network."""

import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from client import PortalError


class PortalTests(unittest.TestCase):
    def setUp(self) -> None:
        """Use a fresh synthetic workspace and a recording HTTP boundary."""
        self.data = {"profile": {"name": "Test Person", "insurance": "Demo Plan B",
                                 "valid_referrals": []}, "history": [], "feedback": None,
                     "preferences": {}, "actions": [], "visits": [], "waitlist": []}
        self.posts = []
        self.roster = [{"name": "First", "id": 1}, {"name": "Second", "id": 2}]
        for target in ("reviews.call", "client.call"):
            mock = patch(target, side_effect=self.call)
            mock.start()
            self.addCleanup(mock.stop)
        self.ui = AppTest.from_file("home.py").run()
        self.assertFalse(self.ui.exception)

    def call(self, path: str, body: dict | None = None, **credentials: str) -> object:
        """Simulate HTTP responses and remember explicit writes."""
        if path == "/demo/patients":
            return self.roster
        if path == "/demo/session":
            return {"token": str(body["patient_id"])}
        if path == "/me":
            return self.data
        if path == "/staff/cases":
            return []
        if path in ("/login", "/staff/login"):
            return {"token": path, "patient_id": 7}
        self.posts.append((path, body))
        return {"ok": True}

    def click(self, label: str) -> None:
        """Click once, then perform an unrelated rerun."""
        next(b for b in self.ui.button if b.label == label).click().run().run()
        self.assertFalse(self.ui.exception)

    def test_submit_once(self) -> None:
        """Suggestions and mode changes do not submit chat messages."""
        self.click("Find a visit")
        self.ui.radio(key="mode").set_value("Guided").run()
        self.assertEqual(self.posts, [])
        self.ui.chat_input[0].set_value("Find a visit").run().run()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0][1]["mode"], "guided")

    def test_switch(self) -> None:
        """Switching identity discards patient-specific fields and staff has no token."""
        self.click("My profile")
        self.ui.session_state["private"] = "previous patient"
        self.ui.selectbox[0].set_value(2).run()
        self.assertNotIn("private", self.ui.session_state.filtered_state)
        self.assertEqual(self.ui.session_state["token"], "2")
        self.assertEqual(self.ui.session_state["page"], "Assistant")
        self.ui.radio(key="workspace").set_value("Staff").run()
        self.assertNotIn("token", self.ui.session_state.filtered_state)
        self.assertFalse(self.ui.exception)

    def sign_in(self) -> None:
        """Complete the visible credential form."""
        self.ui.text_input[0].set_value(" Amal ")
        self.ui.text_input[1].set_value("synthetic")
        self.click("Sign in")

    def test_accounts(self) -> None:
        """Without demo mode the portal shows nothing until a patient signs in."""
        self.roster = []
        self.ui = AppTest.from_file("home.py").run()
        self.assertFalse(self.ui.selectbox)
        self.assertFalse(self.ui.chat_input)
        self.sign_in()
        self.assertEqual(self.ui.session_state["owner"], 7)
        self.assertTrue(self.ui.chat_input)
        self.click("New conversation")
        self.click("Sign out")
        self.assertEqual([path for path, _ in self.posts], ["/me/new", "/logout"])
        self.assertNotIn("token", self.ui.session_state.filtered_state)

    def test_staff_account(self) -> None:
        """Staff use the separate login and sign out on the server too."""
        self.ui.radio(key="workspace").set_value("Staff").run()
        self.sign_in()
        self.assertEqual(self.ui.session_state["staff"], "/staff/login")
        self.click("Sign out")
        self.assertNotIn("staff", self.ui.session_state.filtered_state)

    def test_new_chat(self) -> None:
        """A fresh conversation keeps the patient's current choice of autonomy."""
        self.ui.radio(key="mode").set_value("Guided").run()
        self.click("New conversation")
        self.assertEqual(self.ui.session_state["mode"], "Guided")
        self.assertEqual(self.posts, [])

    def test_failed_decision(self) -> None:
        """A failed execution is labeled separately from the approval itself."""
        self.data["actions"] = [{"tool": "cancel_booking", "status": "approved",
                                 "estimated_cost_cents": None, "execution_succeeded": False}]
        self.ui.run()
        self.assertTrue(any("Execution failed" in m.value for m in self.ui.markdown))
        self.assertFalse(any(b.label == "Approve" for b in self.ui.button))

    def test_move(self) -> None:
        """One pair of decision controls covers both visits."""
        visits = [{"doctor_name": d, "start_time": "2026-12-28 11:00", "specialty": "cardiology"}
                  for d in ("First", "Replacement")]
        self.data["actions"] = [{"id": 1, "tool": "reschedule_booking", "status": "pending",
                                 "visits": visits, "estimated_cost_cents": 4500,
                                 "referral_required": False, "expires_at": "2026-12-28T10:00:00Z"}]
        self.ui.run()
        self.assertEqual([s.value for s in self.ui.subheader][-2:], ["First", "Replacement"])
        self.click("Approve")
        self.assertEqual(self.posts, [("/actions/1/approve", {"patient_id": 1})])
        self.data["actions"][0]["id"] = 2
        self.ui.run()
        self.click("Reject")
        self.assertEqual(self.posts[-1][0], "/actions/2/reject")
        self.assertEqual(len(self.posts), 2)

    def test_offer_and_confidence(self) -> None:
        """Only an offered slot has a booking shortcut, which needs submission."""
        self.data["waitlist"] = [{"entry_id": 1, "date": "2026-12-28", "doctor_name": "Doctor",
                                  "status": "offered", "offered_slot_id": 9, "start_time": "11:00"}]
        self.data["feedback"] = {"steps": [{"role": "coverage", "tools": ["get_my_profile"]}],
                                 "confidence": .5, "escalated": True, "errors": ["COVERAGE_UNKNOWN"]}
        self.click("Waitlist")
        self.click("Request this appointment")
        self.assertTrue(any("Low" in c.value for c in self.ui.caption))
        self.assertTrue(self.ui.warning)
        self.assertEqual(self.posts, [])

    def test_outage(self) -> None:
        """Render a safe failure without replaying an operation."""
        with patch("client.call", side_effect=PortalError("Refresh to retry")):
            self.ui.run()
            self.assertEqual(self.ui.error[0].value, "Refresh to retry")
            self.assertFalse(self.ui.exception)
        self.assertEqual(self.posts, [])
