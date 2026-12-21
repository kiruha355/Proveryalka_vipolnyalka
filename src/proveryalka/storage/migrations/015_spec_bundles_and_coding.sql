-- Spec Bundle conformance oracle runs/challenges, ergonomic MCP v2 token scopes,
-- interactive coding sessions/turns/events, and stateless CodeJudge runs.

CREATE TABLE IF NOT EXISTS conformance_challenges (
    challenge_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    model_id TEXT NOT NULL REFERENCES models(id),
    version_id TEXT NOT NULL REFERENCES model_versions(id),
    version_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    conformance_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    expected_json TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conformance_challenges_session
    ON conformance_challenges(session_id, created_at);

CREATE TABLE IF NOT EXISTS conformance_runs (
    conformance_run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    model_id TEXT NOT NULL REFERENCES models(id),
    version_id TEXT NOT NULL REFERENCES model_versions(id),
    version_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    conformance_sha256 TEXT NOT NULL,
    trust_level TEXT NOT NULL,
    transport TEXT NOT NULL,
    driver_language TEXT NOT NULL,
    driver_entry TEXT NOT NULL,
    workspace_tree_hash TEXT,
    repo_commit_sha TEXT,
    verdict TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    differences_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conformance_runs_version
    ON conformance_runs(version_id, created_at);

CREATE TABLE IF NOT EXISTS mcp_token_policies (
    token_hash TEXT PRIMARY KEY REFERENCES user_sessions(token_hash) ON DELETE CASCADE,
    scope_kind TEXT NOT NULL CHECK(scope_kind IN ('models', 'session', 'owner_all')),
    session_id TEXT,
    tools_json TEXT
);

CREATE TABLE IF NOT EXISTS coding_sessions (
    coding_session_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    model_id TEXT NOT NULL REFERENCES models(id),
    version_id TEXT NOT NULL REFERENCES model_versions(id),
    version_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    bundle_hash TEXT NOT NULL,
    snapshot_id TEXT,
    target_stack TEXT NOT NULL,
    runner_name TEXT NOT NULL,
    workspace_dir TEXT NOT NULL,
    workspace_tree_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    branch TEXT,
    pr_url TEXT,
    pr_number INTEGER,
    latest_conformance_run_id TEXT,
    latest_judge_run_id TEXT,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coding_sessions_session
    ON coding_sessions(session_id, created_at);

CREATE TABLE IF NOT EXISTS coding_turns (
    turn_id TEXT PRIMARY KEY,
    coding_session_id TEXT NOT NULL REFERENCES coding_sessions(coding_session_id),
    session_id TEXT NOT NULL REFERENCES sessions(id),
    status TEXT NOT NULL,
    user_message TEXT NOT NULL,
    assistant_reply TEXT,
    error_code TEXT,
    error_message TEXT,
    workspace_tree_hash TEXT,
    diff_stat_json TEXT,
    receipts_json TEXT,
    limitations_json TEXT,
    conformance_run_id TEXT,
    judge_run_id TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_coding_turns_session
    ON coding_turns(coding_session_id, created_at);

CREATE TABLE IF NOT EXISTS coding_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT NOT NULL REFERENCES coding_turns(turn_id),
    event_type TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coding_events_turn
    ON coding_events(turn_id, id);

CREATE TABLE IF NOT EXISTS judge_runs (
    judge_run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    model_id TEXT NOT NULL REFERENCES models(id),
    version_id TEXT NOT NULL REFERENCES model_versions(id),
    version_number INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    coding_session_id TEXT,
    conformance_run_id TEXT,
    diff_sha256 TEXT NOT NULL,
    receipt_trust TEXT NOT NULL,
    verdict TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_judge_runs_session
    ON judge_runs(session_id, created_at);
