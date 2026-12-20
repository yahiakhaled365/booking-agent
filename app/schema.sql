CREATE TABLE IF NOT EXISTS patients (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    insurance text NOT NULL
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
