"""Appointment summaries and patient decisions."""

from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from client import call

LABELS = {"book_slot": "Book appointment", "cancel_booking": "Cancel appointment",
          "reschedule_booking": "Move appointment", "join_waitlist": "Join waitlist",
          "leave_waitlist": "Leave waitlist", "save_preference": "Save preference"}
ERRORS = {
    "SLOT_TAKEN": "This time was taken. Please search for another opening.",
    "REFERRAL_REQUIRED": "A valid referral is required. Contact the clinic before booking.",
    "COVERAGE_UNKNOWN": "Coverage could not be verified. Please contact clinic staff.",
    "COST_CHANGED": "The price changed. Request a fresh estimate for approval.",
    "REAPPROVAL_REQUIRED": "Your referral terms changed. Request a new proposal.",
    "EXPIRED": "The review window ended. Request a new proposal.",
    "ALREADY_DECIDED": "Already processed. Refresh and check recent decisions.",
    "NOT_FOUND": "This item is unavailable. Refresh your appointments.",
    "INVALID_INPUT": "Please check the appointment details and try again.",
    "TOOL_UNAVAILABLE": "A clinic service is unavailable. Try again later.",
    "TIMEOUT": "The clinic lookup timed out. Refresh before retrying.",
    "DB_UNAVAILABLE": "The clinic database is unavailable. Please try again later.",
    "LLM_ERROR": "The assistant is busy. Wait a minute before retrying.",
    "QUOTA_EXHAUSTED": "The assistant reached its provider limit. Contact staff.",
    "BUDGET_EXHAUSTED": "Assistant spending limit reached. Please contact staff.",
}


def describe_error(code: str) -> str:
    """Provide safe next steps without exposing exception bodies."""
    return ERRORS.get(code, "Unable to finish this request. Refresh to check its status or contact staff.")


def visit(item: dict, label: str) -> None:
    """Show the clinic's authoritative local schedule."""
    start = datetime.fromisoformat(item["start_time"])
    st.caption(label.upper())
    st.subheader(item["doctor_name"])
    st.text(item["specialty"].title() + "  ·  " + start.strftime("%a, %d %b %Y  ·  %H:%M"))


def decide(item: dict, choice: str) -> None:
    """Send exactly one decision for the clicked card, then fetch current state."""
    state = st.session_state
    result = call(f"/actions/{item['id']}/{choice}", {"patient_id": state.owner}, token=state.token)
    if result["ok"]:
        state.notice = ("success", "Approved and completed." if choice == "approve"
                        else "Rejected. No change was made.")
    else:
        state.notice = ("warning", describe_error(result["error"]["code"]))
    st.rerun()


def review(item: dict) -> None:
    """Present each requested move as a single decision."""
    with st.container(border=True):
        st.subheader(LABELS[item["tool"]])
        visits = item.get("visits", [])
        for index, appt in enumerate(visits):
            visit(appt, ("Original", "Replacement")[index] if len(visits) == 2 else "Appointment")
        for field, value in item.get("change", {}).items():
            st.text(field.replace("_", " ").capitalize() + " · " + str(value))
        if item["estimated_cost_cents"] is not None:
            referral = "Required" if item["referral_required"] else "Not required"
            st.write(f"Estimated cost · USD {item['estimated_cost_cents']/100:.2f}   /   Referral · {referral}")
            st.caption("Estimate only. No payment is taken.")
        if item["status"] != "pending":
            outcome = item["status"].title()
            if item["status"] == "approved":
                outcome += " · " + {True: "Completed", False: "Execution failed",
                                     None: "Execution unverified"}[item["execution_succeeded"]]
            st.write(outcome)
            return
        deadline = datetime.fromisoformat(item["expires_at"]).astimezone(ZoneInfo("Africa/Cairo"))
        st.info("Awaiting your decision · Expires " + deadline.strftime("%d %b, %H:%M:%S Cairo"))
        missing = "visits" in item and len(visits) != (2 if item["tool"] == "reschedule_booking" else 1)
        if missing:
            st.warning("Appointment details unavailable. Reject this request and start again.")
        left, right = st.columns(2)
        if left.button("Approve", key=f"approve{item['id']}", type="primary",
                       disabled=missing, use_container_width=True):
            decide(item, "approve")
        if right.button("Reject", key=f"reject{item['id']}", use_container_width=True):
            decide(item, "reject")
