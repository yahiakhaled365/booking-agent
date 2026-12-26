CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

CREATE TABLE IF NOT EXISTS faq_documents (
    id text PRIMARY KEY,
    title text NOT NULL,
    body text NOT NULL,
    embedding public.vector(384) NOT NULL
);

CREATE TABLE IF NOT EXISTS patients (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    insurance text NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id text PRIMARY KEY,
    patient_id integer NOT NULL REFERENCES patients(id),
    messages jsonb NOT NULL CHECK (jsonb_array_length(messages) <= 12),
    specialist text NOT NULL,
    workflow text NOT NULL,
    updated_at timestamp NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_sessions_updated ON chat_sessions(updated_at);

CREATE TABLE IF NOT EXISTS coverage_rules (
    plan text NOT NULL,
    specialty text NOT NULL,
    covered boolean NOT NULL,
    patient_cost_cents integer NOT NULL CHECK (patient_cost_cents >= 0),
    referral_required boolean NOT NULL,
    PRIMARY KEY (plan, specialty)
);

CREATE TABLE IF NOT EXISTS referrals (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id integer NOT NULL REFERENCES patients(id),
    specialty text NOT NULL,
    status text NOT NULL CHECK (status IN ('valid', 'expired')),
    issued_at timestamp NOT NULL,
    expires_at timestamp NOT NULL CHECK (expires_at > issued_at)
);

CREATE TABLE IF NOT EXISTS patient_memory (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id integer NOT NULL REFERENCES patients(id),
    key text NOT NULL CHECK (key IN (
        'preferred_doctor', 'preferred_time_of_day', 'preferred_weekday', 'language'
    )),
    value text NOT NULL,
    created_at timestamp NOT NULL,
    expires_at timestamp NOT NULL,
    UNIQUE (patient_id, key)
);

CREATE TABLE IF NOT EXISTS doctors (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    specialty text NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    doctor_id integer NOT NULL REFERENCES doctors(id),
    start_time timestamp NOT NULL,
    status text NOT NULL CHECK (status IN ('free', 'booked')),
    UNIQUE (doctor_id, start_time)
);

CREATE TABLE IF NOT EXISTS bookings (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id integer NOT NULL REFERENCES patients(id),
    slot_id integer NOT NULL REFERENCES slots(id),
    status text NOT NULL CHECK (status IN ('confirmed', 'cancelled')),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_booking_per_slot
    ON bookings (slot_id) WHERE status = 'confirmed';

CREATE TABLE IF NOT EXISTS llm_calls (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT now(),
    model text NOT NULL,
    session_id text NOT NULL,
    prompt_tokens integer NOT NULL,
    completion_tokens integer NOT NULL,
    latency_ms integer NOT NULL,
    est_cost_usd numeric NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_actions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id text NOT NULL,
    patient_id integer NOT NULL REFERENCES patients(id),
    tool text NOT NULL CONSTRAINT pending_actions_allowed_tool
        CHECK (tool IN ('book_slot', 'cancel_booking', 'reschedule_booking')),
    args json NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decided_at timestamptz
);

-- Existing clinics have PostgreSQL's original automatically named check.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint
               WHERE conrelid = 'pending_actions'::regclass
                 AND conname = 'pending_actions_tool_check') THEN
        ALTER TABLE pending_actions
            DROP CONSTRAINT pending_actions_tool_check,
            ADD CONSTRAINT pending_actions_allowed_tool
                CHECK (tool IN ('book_slot', 'cancel_booking', 'reschedule_booking'));
    END IF;
END;
$$;

ALTER TABLE pending_actions
    ADD COLUMN IF NOT EXISTS estimated_cost_cents integer CHECK (estimated_cost_cents >= 0),
    ADD COLUMN IF NOT EXISTS referral_required boolean,
    ADD COLUMN IF NOT EXISTS execution_succeeded boolean;

-- Guided mode reuses the existing decision, expiry and execution transaction.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid='pending_actions'::regclass
                     AND conname='pending_actions_allowed_tool'
                     AND pg_get_constraintdef(oid) LIKE '%save_preference%') THEN
        ALTER TABLE pending_actions DROP CONSTRAINT IF EXISTS pending_actions_allowed_tool,
            ADD CONSTRAINT pending_actions_allowed_tool CHECK (tool IN
            ('book_slot','cancel_booking','reschedule_booking','save_preference','join_waitlist','leave_waitlist'));
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS accounts (
    username text PRIMARY KEY,
    password_hash text NOT NULL,
    staff boolean NOT NULL,
    patient_id integer REFERENCES patients(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (staff = (patient_id IS NULL))
);

CREATE TABLE IF NOT EXISTS staff_sessions (
    token_hash text PRIMARY KEY,
    username text NOT NULL REFERENCES accounts ON DELETE CASCADE,
    expires_at timestamptz NOT NULL DEFAULT now() + interval '8 hours'
);

CREATE TABLE IF NOT EXISTS access_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT clock_timestamp(),
    username text NOT NULL,
    event text NOT NULL
);
CREATE INDEX IF NOT EXISTS access_log_user ON access_log (username, ts);

CREATE TABLE IF NOT EXISTS portal_sessions (
    token_hash text PRIMARY KEY,
    session_id text NOT NULL,
    patient_id integer NOT NULL REFERENCES patients(id),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '24 hours'
);

-- No username marks a demo session, which is refused while demo mode is off.
ALTER TABLE portal_sessions
    ADD COLUMN IF NOT EXISTS username text REFERENCES accounts ON DELETE CASCADE;

CREATE TABLE IF NOT EXISTS portal_requests (
    session_id text NOT NULL,
    request_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    feedback jsonb,
    PRIMARY KEY (session_id, request_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT clock_timestamp(),
    session_id text NOT NULL,
    patient_id integer NOT NULL,
    event text NOT NULL,
    detail json NOT NULL
);

CREATE OR REPLACE FUNCTION prevent_audit_changes() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;

CREATE OR REPLACE TRIGGER audit_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_log
FOR EACH STATEMENT EXECUTE FUNCTION prevent_audit_changes();

CREATE OR REPLACE TRIGGER access_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON access_log
FOR EACH STATEMENT EXECUTE FUNCTION prevent_audit_changes();

CREATE TABLE IF NOT EXISTS escalations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT clock_timestamp(),
    session_id text NOT NULL,
    patient_id integer NOT NULL,
    reason text NOT NULL,
    context json NOT NULL,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed'))
);

CREATE TABLE IF NOT EXISTS waitlist (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    patient_id integer NOT NULL REFERENCES patients(id),
    doctor_id integer NOT NULL REFERENCES doctors(id),
    date date NOT NULL,
    status text NOT NULL CHECK (status IN ('waiting', 'offered', 'fulfilled', 'removed')),
    offered_slot_id integer REFERENCES slots(id),
    created_at timestamp NOT NULL,
    updated_at timestamp NOT NULL,
    CHECK ((status = 'offered') = (offered_slot_id IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_waitlist_entry
    ON waitlist (patient_id, doctor_id, date) WHERE status IN ('waiting', 'offered');
CREATE UNIQUE INDEX IF NOT EXISTS one_offer_per_slot
    ON waitlist (offered_slot_id) WHERE status = 'offered';
CREATE INDEX IF NOT EXISTS waitlist_queue
    ON waitlist (doctor_id, date, created_at, id) WHERE status = 'waiting';
