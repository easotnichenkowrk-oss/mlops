CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS domain_accounts (
    tenant text PRIMARY KEY,
    data jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS domain_statuses (
    region text NOT NULL,
    service text NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY (region, service)
);
CREATE TABLE IF NOT EXISTS domain_tickets (
    world text NOT NULL,
    ticket_id text NOT NULL,
    owner text NOT NULL,
    tenant text NOT NULL,
    operation_id uuid,
    data jsonb NOT NULL,
    PRIMARY KEY (world, ticket_id),
    UNIQUE (world, owner, operation_id)
);
CREATE SEQUENCE IF NOT EXISTS domain_ticket_seq START WITH 1000;

CREATE TABLE IF NOT EXISTS documents (
    document_id text NOT NULL,
    version integer NOT NULL,
    title text NOT NULL,
    original text NOT NULL,
    kind text NOT NULL,
    PRIMARY KEY (document_id, version)
);
CREATE TABLE IF NOT EXISTS chunks (
    document_id text NOT NULL,
    version integer NOT NULL,
    chunk_id integer NOT NULL,
    content text NOT NULL,
    embedding vector(1024) NOT NULL,
    PRIMARY KEY (document_id, version, chunk_id),
    FOREIGN KEY (document_id, version) REFERENCES documents ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS index_info (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    source_hash text NOT NULL,
    embedding_model text NOT NULL
);
CREATE TABLE IF NOT EXISTS dialogs (
    world text NOT NULL,
    owner text NOT NULL,
    dialog text NOT NULL,
    PRIMARY KEY (world, owner, dialog)
);
CREATE TABLE IF NOT EXISTS messages (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    world text NOT NULL,
    owner text NOT NULL,
    dialog text NOT NULL,
    question text NOT NULL,
    answer text NOT NULL,
    FOREIGN KEY (world, owner, dialog) REFERENCES dialogs
);
CREATE INDEX IF NOT EXISTS messages_history ON messages(world, owner, dialog, seq DESC);
CREATE TABLE IF NOT EXISTS requests (
    request_id uuid PRIMARY KEY,
    world text NOT NULL,
    owner text NOT NULL,
    dialog text NOT NULL,
    state text NOT NULL CHECK(state IN ('running','completed','error','cancelled')),
    first_text_ms double precision,
    duration_ms double precision,
    trace jsonb NOT NULL DEFAULT '{}',
    FOREIGN KEY (world, owner, dialog) REFERENCES dialogs
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_dialog
    ON requests(world, owner, dialog) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS memory (
    world text NOT NULL,
    owner text NOT NULL,
    key text NOT NULL,
    value text,
    version integer NOT NULL,
    deleted boolean NOT NULL DEFAULT false,
    PRIMARY KEY (world, owner, key)
);
CREATE TABLE IF NOT EXISTS memory_vectors (
    world text NOT NULL,
    owner text NOT NULL,
    key text NOT NULL,
    version integer NOT NULL,
    embedding vector(1024) NOT NULL,
    PRIMARY KEY (world, owner, key, version),
    FOREIGN KEY (world, owner, key) REFERENCES memory
);

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id uuid PRIMARY KEY,
    world text NOT NULL,
    owner text NOT NULL,
    dialog text NOT NULL,
    payload jsonb NOT NULL,
    ticket_id text,
    FOREIGN KEY (world, owner, dialog) REFERENCES dialogs,
    UNIQUE (world, owner, proposal_id)
);
ALTER TABLE proposals ADD COLUMN IF NOT EXISTS superseded boolean NOT NULL DEFAULT false;
ALTER TABLE proposals ADD COLUMN IF NOT EXISTS confirmed boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS confirmations (
    world text NOT NULL,
    owner text NOT NULL,
    client_key text NOT NULL,
    proposal_id uuid NOT NULL,
    PRIMARY KEY (world, owner, client_key),
    FOREIGN KEY (world, owner, proposal_id) REFERENCES proposals(world, owner, proposal_id)
);
CREATE TABLE IF NOT EXISTS write_attempts (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id uuid NOT NULL REFERENCES proposals,
    outcome text NOT NULL,
    ticket_id text,
    config jsonb NOT NULL
);
