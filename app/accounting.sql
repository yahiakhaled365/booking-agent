CREATE TABLE IF NOT EXISTS budget (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    activated_at timestamptz NOT NULL DEFAULT now(),
    ceiling numeric NOT NULL CHECK (ceiling > 0)
);

CREATE TABLE IF NOT EXISTS campaigns (
    name text PRIMARY KEY,
    fingerprint text NOT NULL,
    ceiling numeric NOT NULL CHECK (ceiling > 0),
    max_requests integer NOT NULL CHECK (max_requests > 0)
);

CREATE TABLE IF NOT EXISTS samples (
    campaign text REFERENCES campaigns NOT NULL,
    sample text NOT NULL,
    PRIMARY KEY (campaign, sample)
);

CREATE TABLE IF NOT EXISTS attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started timestamptz NOT NULL DEFAULT now(),
    campaign text,
    sample text,
    FOREIGN KEY (campaign, sample) REFERENCES samples MATCH FULL,
    model text NOT NULL,
    retry integer NOT NULL CHECK (retry >= 0),
    reserved numeric NOT NULL CHECK (reserved > 0),
    max_output integer NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','uncertain','settled','rejected','manual')),
    provider_model text,
    prompt_tokens integer,
    completion_tokens integer,
    latency_ms integer,
    cost numeric CHECK (cost >= 0),
    note text,
    CHECK ((cost IS NULL) = (status IN ('pending','uncertain')))
);

CREATE OR REPLACE VIEW balance AS
SELECT b.*, a.*, ceiling - spent - held AS remaining
FROM budget b CROSS JOIN (
    SELECT count(*) AS requests, coalesce(sum(cost),0) AS spent,
           coalesce(sum(reserved) FILTER (WHERE cost IS NULL),0) AS held
    FROM attempts
) a;
