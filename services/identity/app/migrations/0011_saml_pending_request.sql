CREATE TABLE IF NOT EXISTS saml_pending_request (
    request_id TEXT PRIMARY KEY,
    state_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
