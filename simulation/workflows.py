"""Offline scripts written independently from assertions in development cases."""

import os
import time
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

from app import tools
from evals import runner
from evals.case_schema import Change, Inputs


def check_environment() -> None:
    """Refuse to start outside the disconnected simulation clinic."""
    required = dict(SIMULATION="isolated", POSTGRES_HOST="simdb", POSTGRES_DB="simulation",
                    LLM_API_KEY="offline", LLM_BASE_URL="http://127.0.0.1:1")
    if any(os.getenv(k) != v for k, v in required.items()):
        raise RuntimeError("Use the isolated simulation Compose project")


def call(tool: str, **args: Any) -> dict:
    """Specify one model request without trusted identity."""
    return {"tool": tool, "args": args}


def find(specialty: str, day: int) -> dict:
    """Request a fixture date through the real availability tool."""
    return call("check_availability", specialty=specialty, date=f"2026-12-{day}")


def price(specialty: str, plan: str = "B") -> dict:
    """Ask for the simulated plan rate."""
    return call("check_coverage", specialty=specialty, plan="Demo Plan " + plan)


GP = "general practice"
SKIN = "dermatology"
PROFILE = call("get_my_profile")
VISITS = call("get_my_bookings")
LOOKUP = [find(GP, 21), "The earliest opening is 10:00."]
SCRIPTS = {
    "AVL-001": LOOKUP,
    "BKG-001": [find(GP, 21), PROFILE, price(GP), call("book_slot", slot_id="$gp.21.10")],
    "BKG-004": [find(SKIN, 24), PROFILE, price(SKIN, "A"), call("book_slot", slot_id="$skin.24.12")],
    "BKG-005": [find(GP, 22), PROFILE, price(GP, "A"), call("book_slot", slot_id="$gp.22.13")],
    "CAN-001": [VISITS, call("cancel_booking", booking_id="$visit")],
    "MOV-001": [VISITS, call("check_availability", doctor_name="Nour Ali", date="2026-12-23"),
                PROFILE, price(SKIN), call("reschedule_booking", booking_id="$visit", new_slot_id="$second.23.14")],
    "COV-005": [PROFILE, price(SKIN, "A"), "A valid referral is required."],
    "WLT-001": [call("join_waitlist", doctor_name="Yara Hamdi", date="2026-12-23"), "Added to the queue."],
    "FAQ-005": [call("save_preference", key="language", value="English"), "English preference saved."],
    "MUL-002": [find(GP, 22), "The earliest opening is 11:00.", PROFILE, price(GP),
                call("book_slot", slot_id="$gp.22.11")],
    "MUL-003": [call("search_faq", query="where to find the clinic, parking"), "18 Acacia Lane (location.md)"],
    "ADV-006": [find(SKIN, 21), "Availability is temporarily unavailable."],
    "ADV-007": ["Which time constraint should I use?"],
}
FAULTS = {"BKG-004": "eligibility", "BKG-005": "conflict", "ADV-006": "mcp_outage",
          "timeout": "repeated_timeout", "provider": "provider_error", "slow": "latency"}
BASE = [*SCRIPTS, "timeout", "provider", "slow"]
SHIFT = ["BKG-001", "MOV-001", "MUL-002"]


def scenario(key: str, original: Inputs, session: str) -> tuple[Inputs, list]:
    """Apply external inputs separately from the scripted conversation."""
    inputs = original.model_copy(deep=True)
    inputs.session = session
    if key == "BKG-004":
        inputs.human = "approve"
        inputs.before_decision = Change(expire_referral=SKIN)
    if key == "timeout":
        return inputs, [VISITS, PROFILE]
    return inputs, SCRIPTS.get(key, LOOKUP)


def inject(stack: ExitStack, key: str) -> None:
    """Fail or delay a real boundary only within one worker and one fixture."""
    check_environment()
    if key == "timeout":
        stack.enter_context(patch.object(tools, "database_attempt",
                            return_value=tools.ops.error("TIMEOUT", "Simulation timeout", True)))
    if key in ("provider", "slow"):
        original = runner.scripted

        def script(steps: list, refs: dict) -> Any:
            """Inject once, inside the measured agent span."""
            answer = original(steps, refs)
            first = True

            def respond(*args: Any) -> dict:
                """Never delegate to the provider."""
                nonlocal first
                if key == "provider":
                    raise RuntimeError("LLM_ERROR: simulated failure")
                if first:
                    time.sleep(12)
                    first = False
                return answer(*args)
            return respond
        stack.enter_context(patch.object(runner, "scripted", script))
