"""Harbor Clinic patient and staff workspaces."""

from datetime import datetime
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

import streamlit as st

from client import PortalError, call
from reviews import describe_error, review, visit

st.set_page_config(page_title="Harbor Clinic", layout="centered", initial_sidebar_state="expanded")
state = st.session_state
PAGES = ["Assistant", "Appointments", "Waitlist", "My profile"]


def reset() -> None:
    """Discard every credential, cached reply and widget belonging to the previous workspace."""
    for key in list(state):
        if key not in ("workspace", "identity"):
            del state[key]


def brand() -> None:
    """Style only application-owned elements and keyed Streamlit containers."""
    st.html("""
    <style>
    .harbor {display:flex;align-items:center;gap:12px;margin:0 0 20px;font-size:22px;
      letter-spacing:-.7px;font-weight:700;color:#13324a}
    .harbor::before {content:"";width:36px;height:36px;background:
      linear-gradient(white,white) center/18px 5px no-repeat,
      linear-gradient(white,white) center/5px 18px no-repeat,#006f6b;border-radius:10px}
    .eyebrow {color:#006863;font-size:12px;font-weight:700;letter-spacing:1.7px;margin-bottom:6px}
    .lead {font-size:30px;line-height:1.2;font-weight:700;letter-spacing:-1px;margin-bottom:10px}
    .intro {background:#edf7f5;border-radius:18px;padding:24px 26px;margin-bottom:6px}
    .intro p {margin:0;max-width:540px;line-height:1.55}
    .st-key-review {border-left:4px solid #00756f;padding-left:14px}
    .st-key-navigation button {justify-content:flex-start}
    </style>""")
    with st.sidebar:
        st.html('<div class="harbor">Harbor Clinic</div>')
        st.radio("Workspace", ["Patient", "Staff"], horizontal=True, key="workspace", on_change=reset)


def heading(label: str, title: str) -> None:
    """Keep dynamic headings escaped."""
    st.html(f'<div class="eyebrow">{escape(label.upper())}</div><div class="lead">{escape(title)}</div>')


def navigate(page: str) -> None:
    """Use a callback so navigation happens before rendering."""
    state.page = page


def start(patient_id: int, resume: bool) -> None:
    """Open a new backend credential after clearing previous patient state."""
    mode = state.get("mode", "Assisted") if not resume else "Assisted"
    reset()
    state.mode = mode
    credentials = call("/demo/session", {"patient_id": patient_id, "resume": resume})
    state.token = credentials["token"]
    state.owner = patient_id
    state.request_id = str(uuid4())


def sign_in(path: str) -> dict | None:
    """Collect credentials in a form that clears itself on submission."""
    with st.form("access", clear_on_submit=True):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            return call(path, {"username": username.strip().lower(), "password": password})
    return None


def sign_out() -> None:
    """Forget local state even if the clinic cannot be reached."""
    try:
        call("/logout", {}, token=state.get("token", ""), staff=state.get("staff", ""))
    except PortalError:
        pass
    reset()


def new_conversation() -> None:
    """Clear the history for the same signed-in patient."""
    call("/me/new", {}, token=state.token)
    state.page = PAGES[0]


def account_access() -> None:
    """Require an individual patient login."""
    if not state.get("token"):
        heading("Patient portal", "Sign in")
        if credentials := sign_in("/login"):
            state.token, state.owner = credentials["token"], credentials["patient_id"]
            state.request_id = str(uuid4())
            st.rerun()
        st.stop()
    with st.sidebar:
        st.button("Sign out", on_click=sign_out)
        if st.button("New conversation", icon=":material/add:", use_container_width=True):
            new_conversation()


def demo_access(roster: dict[int, str]) -> None:
    """Patient selection is an explicit synthetic identity switch."""
    selected = st.selectbox("Demo patient", list(roster), format_func=roster.get,
                            key="identity", on_change=reset)
    st.caption("Demo only · Synthetic records")
    if selected != state.get("owner"):
        start(selected, True)
    if st.button("New conversation", icon=":material/add:", use_container_width=True):
        start(selected, False)
        st.rerun()


def sidebar() -> None:
    """Navigation and autonomy for the current patient."""
    state.setdefault("page", PAGES[0])
    with st.container(key="navigation"):
        for page, icon in zip(PAGES, ["chat", "calendar_month", "format_list_bulleted", "person"]):
            st.button(page, icon=f":material/{icon}:", on_click=navigate, args=(page,),
                      type="primary" if state.page == page else "tertiary", use_container_width=True)
    mode = st.radio("Assistant autonomy", ["Assisted", "Guided"], horizontal=True, key="mode")
    st.caption("Assisted applies requested waitlist and preference changes immediately."
               if mode == "Assisted" else "Guided asks you to review waitlist and preference changes.")
    st.caption("Appointment changes always need approval.")
    st.button("Refresh", icon=":material/refresh:")


def compose(text: str) -> None:
    """Prefill a request for editing without contacting the model."""
    state.page = PAGES[0]
    state.chat = text


def send(text: str) -> None:
    """Only an explicit chat submission may start a model request."""
    with st.spinner("Reviewing your request…"):
        try:
            call("/me/chat", {"message": text, "mode": state.mode.lower(),
                              "request_id": state.request_id}, token=state.token)
        finally:
            state.request_id = str(uuid4())
    st.rerun()


def transparency(info: dict) -> None:
    """Show heuristic confidence and safe tool names without prompts or raw results."""
    for code in dict.fromkeys(info["errors"]):
        st.warning(describe_error(code))
    if info["escalated"]:
        st.warning("A case was recorded for staff review. For urgent concerns seek immediate help.")
    score = info["confidence"]
    if score is None:
        return
    roles = [s["role"].title() for s in info["steps"]]
    path = [r for i, r in enumerate(roles) if i == 0 or roles[i-1] != r]
    label = "Low" if score < .6 else "Moderate" if score < .9 else "High"
    route = " → ".join(path) if path and path != ["Single"] else "Clinic assistant"
    st.caption(f"{route}   ·   Process confidence: {label} ({score:.0%})")
    with st.expander("How this response was handled"):
        st.write("This score reflects tool errors and steps taken. It does not measure medical accuracy.")
        for step in info["steps"]:
            st.text(step["role"].title() + "  /  " + (", ".join(step["tools"]) or "Response"))


def assistant(data: dict) -> None:
    """Render completed chat turns and keep live approvals prominent."""
    heading("Patient portal   /   Assistant", "How can we help today?")
    if not data["history"]:
        name = escape(data["profile"]["name"].split()[0])
        st.html(f"""<div class="intro"><div class="eyebrow">WELCOME, {name.upper()}</div>
        <p>Find an appointment, check your coverage or ask about a clinic visit.
        You review every appointment change before it happens.</p></div>""")
        st.caption("Start with a suggestion, then edit and send.")
        for col, label, text in zip(st.columns(3), ["Find a visit", "Check coverage", "Clinic hours"],
                                    ["Show available general practice visits.", "What does my insurance cover?",
                                     "What are the clinic opening hours?"]):
            col.button(label, on_click=compose, args=(text,), use_container_width=True)
    for message in data["history"]:
        with st.chat_message(message["role"], avatar=":material/person:" if message["role"] == "user"
                             else ":material/local_hospital:"):
            content = message["content"]
            if message["role"] == "assistant" and not any(ch in content for ch in "[]<>!"):
                st.markdown(content, unsafe_allow_html=False)
            else:
                st.text(content)
    if data["feedback"]:
        transparency(data["feedback"])
    pending = [a for a in data["actions"] if a["status"] == "pending"]
    if pending:
        with st.container(key="review"):
            for item in pending:
                review(item)
    closed = [a for a in data["actions"] if a["status"] != "pending"]
    if closed:
        with st.expander("Recent decisions and expired requests"):
            for item in closed:
                review(item)
    st.caption("Clinic time · Cairo   /   For emergencies, contact local emergency services.")
    if text := st.chat_input("Ask Harbor Clinic…", key="chat", max_chars=3000):
        send(text)


def appointments(data: dict) -> None:
    """Appointment shortcuts always return to an editable request."""
    heading("Your care", "Upcoming appointments")
    if not data["visits"]:
        st.info("You have no upcoming appointments.")
    for item in data["visits"]:
        with st.container(border=True):
            visit(item, "Confirmed")
            for col, action in zip(st.columns(2), ["Reschedule", "Cancel"]):
                text = f"{action} booking {item['booking_id']} with {item['doctor_name']} at {item['start_time']}"
                col.button(action, key=text, on_click=compose, args=(text,), use_container_width=True)
    st.button("Find a new appointment", type="primary", on_click=compose,
              args=("Show me available appointment times.",))


def queue(data: dict) -> None:
    """Show non-exclusive offers and explicit membership entry points."""
    heading("Your care", "Waitlist")
    st.caption("Check here for offers. Slots are first come, first served and never reserved.")
    if not data["waitlist"]:
        st.info("You are not on a waitlist.")
    for entry in data["waitlist"]:
        with st.container(border=True):
            doctor = entry["doctor_name"]
            st.subheader(doctor)
            st.write(entry["date"])
            if entry["status"] == "offered":
                st.success("Available offer · " + entry["start_time"])
                st.button("Request this appointment", key=f"offer{entry['entry_id']}", type="primary",
                          on_click=compose, args=(f"Book my offered slot {entry['offered_slot_id']} "
                                                f"with {doctor} at {entry['start_time']}.",))
            else:
                st.caption("Waiting for a suitable opening")
            st.button("Leave waitlist", key=f"leave{entry['entry_id']}", on_click=compose,
                      args=(f"Leave my waitlist entry {entry['entry_id']} for {doctor}.",))


def profile(data: dict) -> None:
    """Use the backend's current eligibility and preference data."""
    p = data["profile"]
    heading("My profile", p["name"])
    with st.container(border=True):
        st.subheader("Insurance and referrals")
        st.write(p["insurance"] or "Insurance unavailable")
        st.write("Valid referrals · " + (", ".join(p["valid_referrals"]) or "None"))
        st.caption("Estimates are in USD. Harbor Clinic does not collect payment here.")
    with st.container(border=True):
        st.subheader("Saved preferences")
        if not data["preferences"]:
            st.caption("No preferences saved yet.")
        for key, value in data["preferences"].items():
            st.text(key.replace("_", " ").capitalize() + " · " + value)


def staff_view() -> None:
    """Keep staff review separate from patient actions."""
    heading("Staff workspace", "Cases for review")
    if not state.get("staff"):
        if credentials := sign_in("/staff/login"):
            state.staff = credentials["token"]
            st.rerun()
        return
    st.sidebar.button("Sign out", on_click=sign_out)
    status = st.radio("Case status", ["Open", "Closed"], horizontal=True)
    items = [c for c in call("/staff/cases", staff=state.staff) if c["status"] == status.lower()]
    if not items:
        st.info(f"No {status.lower()} cases.")
    for item in items:
        staff_card(item)


def staff_card(item: dict) -> None:
    """Expose only review and resolution, never patient approval controls."""
    with st.container(border=True):
        stamp = datetime.fromisoformat(item["ts"]).astimezone(ZoneInfo("Africa/Cairo"))
        st.caption(f"Case {item['id']}   ·   {item['status'].title()}   ·   {stamp:%d %b %Y, %H:%M} Cairo")
        st.subheader(item["reason"].replace("_", " ").capitalize())
        st.text(item["name"])
        for request in item["requests"]:
            st.text(request)
        with st.expander("Supporting audit events"):
            for event in item["events"]:
                st.text(" · ".join(str(v) for v in event.values() if v))
        if item["status"] == "open":
            with st.form(f"resolve{item['id']}"):
                note = st.text_input("Resolution note", max_chars=300)
                if st.form_submit_button("Mark resolved", type="primary"):
                    call(f"/staff/cases/{item['id']}/resolve", {"note": note}, staff=state.staff)
                    st.rerun()


def main() -> None:
    """Fetch fresh read models on each rerun without replaying submissions."""
    brand()
    if state.workspace == "Staff":
        staff_view()
        return
    roster = {p["id"]: p["name"] for p in call("/demo/patients")}
    if roster:
        with st.sidebar:
            demo_access(roster)
    else:
        account_access()
    with st.sidebar:
        sidebar()
    data = call("/me", token=state.token)
    if notice := state.pop("notice", None):
        kind, message = notice
        getattr(st, kind)(message)
    dict(zip(PAGES, [assistant, appointments, queue, profile]))[state.page](data)


try:
    main()
except PortalError as exc:
    st.error(str(exc))
    st.button("Try refreshing")
    st.button("Reset workspace", on_click=reset)
