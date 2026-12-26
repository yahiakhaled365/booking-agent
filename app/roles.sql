-- Least privilege for the running services. Unqualified names follow the caller's search path.
REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM clinic_app, clinic_schedule, clinic_coverage;
GRANT USAGE ON SCHEMA {schema} TO clinic_app, clinic_schedule, clinic_coverage;

GRANT SELECT ON slots, doctors TO clinic_schedule;
GRANT SELECT ON coverage_rules TO clinic_coverage;

GRANT SELECT ON patients, doctors, slots, bookings, coverage_rules, referrals, faq_documents,
    patient_memory, chat_sessions, pending_actions, audit_log, escalations, waitlist,
    portal_sessions, portal_requests, llm_calls, accounts, staff_sessions, access_log TO clinic_app;
GRANT INSERT ON bookings, patient_memory, chat_sessions, pending_actions, audit_log, escalations,
    waitlist, portal_sessions, portal_requests, staff_sessions, access_log TO clinic_app;
GRANT UPDATE ON patient_memory, chat_sessions, waitlist TO clinic_app;
GRANT UPDATE (status) ON slots, bookings, escalations TO clinic_app;
GRANT UPDATE (status, decided_at, execution_succeeded) ON pending_actions TO clinic_app;
GRANT UPDATE (feedback) ON portal_requests TO clinic_app;
GRANT UPDATE (session_id) ON portal_sessions TO clinic_app;
GRANT DELETE ON portal_sessions, portal_requests, staff_sessions TO clinic_app;
-- Queue locks need an UPDATE privilege. An identity column cannot be given a chosen value.
GRANT UPDATE (id) ON doctors TO clinic_app;
