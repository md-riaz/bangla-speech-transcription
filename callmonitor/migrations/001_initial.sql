CREATE TABLE calls (
    id                 bigserial PRIMARY KEY,
    xml_cdr_uuid       uuid NOT NULL UNIQUE,
    domain_uuid        uuid,
    direction          text NOT NULL,
    caller_name        text,
    caller_number      text,
    destination_number text,
    agent_name         text,
    extension          text,
    queue_name         text,
    started_at         timestamptz NOT NULL,
    ended_at           timestamptz NOT NULL,
    duration_seconds   integer NOT NULL,
    record_path        text NOT NULL,
    record_name        text NOT NULL,
    status             text NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    attempts           integer NOT NULL DEFAULT 0,
    next_attempt_at    timestamptz NOT NULL DEFAULT now(),
    locked_at          timestamptz,
    claim_token        uuid,           -- set on claim; results are saved only if it still matches
    last_error         text,
    audio_file         text,           -- file name inside DATA_DIR/audio; NULL once deleted
    created_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (record_path, record_name)
);
CREATE INDEX calls_queue_idx ON calls (next_attempt_at) WHERE status = 'pending';
CREATE INDEX calls_started_idx ON calls (started_at DESC);
CREATE INDEX calls_agent_idx ON calls (agent_name, started_at DESC);

CREATE TABLE transcripts (
    call_id    bigint PRIMARY KEY REFERENCES calls (id) ON DELETE CASCADE,
    full_text  text NOT NULL,
    segments   jsonb NOT NULL,         -- [{start, end, speaker, text}, ...]
    model      text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE analyses (
    call_id               bigint PRIMARY KEY REFERENCES calls (id) ON DELETE CASCADE,
    is_conversation       boolean NOT NULL,
    call_summary          text NOT NULL,
    brand                 text,
    issue_category        text NOT NULL,
    issue_summary         text NOT NULL,
    resolution            text NOT NULL,
    resolution_note       text NOT NULL,
    customer_sentiment    text NOT NULL,
    sentiment_score       integer NOT NULL,
    customer_satisfaction text,
    satisfaction_reason   text NOT NULL,
    criteria              jsonb,       -- {greeting, listening, knowledge, politeness, resolution}
    agent_score           integer CHECK (agent_score BETWEEN 0 AND 100),
    agent_flags           jsonb NOT NULL DEFAULT '[]',
    strengths             jsonb NOT NULL DEFAULT '[]',
    coaching_tip          text NOT NULL,
    needs_attention       boolean NOT NULL,
    attention_reason      text,
    model                 text NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (is_conversation OR (agent_score IS NULL AND customer_satisfaction IS NULL))
);

CREATE TABLE emails (
    id              bigserial PRIMARY KEY,
    kind            text NOT NULL CHECK (kind IN ('daily', 'weekly', 'alert', 'test')),
    dedupe_key      text NOT NULL UNIQUE,
    recipients      text[] NOT NULL,
    subject         text NOT NULL,
    body_text       text NOT NULL,
    body_html       text NOT NULL,
    status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts        integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    sent_at         timestamptz
);
CREATE INDEX emails_queue_idx ON emails (next_attempt_at) WHERE status = 'pending';

CREATE TABLE users (
    id            bigserial PRIMARY KEY,
    email         text NOT NULL,
    password_hash text NOT NULL,
    role          text NOT NULL CHECK (role IN ('admin', 'viewer')),
    active        boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_idx ON users (lower(email));

-- Keys: poll_cursor, last_successful_poll, last_poll_error, last_poll_error_at
CREATE TABLE state (
    key        text PRIMARY KEY,
    value      text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
