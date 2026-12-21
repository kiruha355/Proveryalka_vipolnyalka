import { readSse } from "./sse";

export interface BYKModelConfigInput {
  provider?: "default_env" | "openai_compatible";
  api_mode?: "responses" | "chat_completions";
  base_url?: string;
  model?: string;
  api_key?: string;
  reasoning_effort?: "none" | "low" | "medium" | "high" | "xhigh" | "max";
}

export interface CommandReceiptView {
  receipt_id: string;
  command: string;
  purpose: string;
  exit_code: number;
  duration_ms: number;
  stale: boolean;
  verification_status: string;
  workspace_tree_hash: string;
  stdout_excerpt?: string;
  stderr_excerpt?: string;
  created_at: string;
}

export interface EnvLimitationView {
  limitation_id: string;
  category: string;
  scope: string;
  reason: string;
  attempted_receipt_id?: string | null;
  created_at: string;
}

export interface VerificationSummaryView {
  workspace_tree_hash: string;
  capability_tier: string;
  verified_formally: boolean;
  tlc_state: string;
  verified_by_conformance_oracle: boolean;
  conformance_verdict: string;
  verified_empirically: boolean;
  empirical_passed_count: number;
  empirical_failed_count: number;
  stale_receipts_count: number;
  unverified_due_to_env_limit: EnvLimitationView[];
  runtime_verified: boolean;
  recommended_pr_draft: boolean;
}

export interface JudgeFindingView {
  severity: "blocker" | "major" | "minor";
  category: string;
  file: string;
  start_line: number;
  end_line: number;
  mechanism: string;
  recommendation: string;
}

export interface JudgeReportView {
  judge_run_id: string;
  verdict: "PASS" | "PASS_WITH_LIMITATIONS" | "CHANGES_REQUESTED" | "REJECTED_CHEATING";
  summary: string;
  receipt_trust: string;
  model_label: string;
  anti_cheat_checks: Record<string, { status: "pass" | "fail" | "n/a"; evidence: string }>;
  findings: JudgeFindingView[];
  created_at: string;
}

export interface ConformanceRunView {
  conformance_run_id: string;
  verdict: string;
  trust_level: string;
  transport: string;
  driver_language: string;
  driver_entry: string;
  counts: Record<string, number>;
  differences: Array<{ case_id?: string; message?: string; requirement_ids?: string[] }>;
  created_at: string;
}

export interface CodingTurnView {
  turn_id: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  user_message: string;
  assistant_reply: string | null;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface CodingSessionView {
  coding_session_id: string;
  session_id: string;
  model_ref: { model_id: string; version_number: number; version_id: string; spec_hash: string };
  bundle_hash: string;
  snapshot_id: string | null;
  target_stack: string;
  runner_name: string;
  workspace_tree_hash: string;
  status: string;
  branch: string | null;
  pr_url: string | null;
  pr_number: number | null;
  remote_url: string | null;
  diff_stat: {
    created: string[];
    updated: string[];
    deleted: string[];
    changed_files: string[];
    total_changed: number;
  };
  receipts: CommandReceiptView[];
  limitations: EnvLimitationView[];
  verification_summary: VerificationSummaryView;
  sandbox_capabilities?: {
    backend: string;
    available: boolean;
    tier: string;
    stack: string;
    image: string | null;
    reason?: string | null;
  } | null;
  latest_conformance: ConformanceRunView | null;
  latest_judge: JudgeReportView | null;
  turns: CodingTurnView[];
  created_at: string;
  updated_at: string;
}

export interface CodingSandboxStatus {
  provider: string;
  capabilities: {
    backend: string;
    available: boolean;
    tier: string;
    stack: string;
    image: string | null;
    reason?: string | null;
  };
  runners: string[];
}

export interface CodingTurnEvent {
  id: number;
  type: string;
  data: Record<string, unknown>;
  created_at: string;
}

export interface CodingApi {
  sandboxStatus(stack?: string, signal?: AbortSignal): Promise<CodingSandboxStatus>;
  specBundleZipUrl(modelId: string, versionNumber: number): string;
  listSessions(sessionId: string, signal?: AbortSignal): Promise<CodingSessionView[]>;
  createSession(
    sessionId: string,
    body: {
      model_id: string;
      version_number: number;
      snapshot_id?: string | null;
      target_stack?: string | null;
      runner_name?: string;
      remote_url?: string | null;
    },
  ): Promise<CodingSessionView>;
  getSession(codingSessionId: string, signal?: AbortSignal): Promise<CodingSessionView>;
  getDiff(codingSessionId: string, signal?: AbortSignal): Promise<{ diff: string; stat: CodingSessionView["diff_stat"] }>;
  startTurn(
    codingSessionId: string,
    body: { message: string; llm_config?: BYKModelConfigInput; max_steps?: number },
  ): Promise<{ turn_id: string; coding_session_id: string; status: string }>;
  cancelTurn(codingSessionId: string, turnId: string): Promise<void>;
  streamTurnEvents(codingSessionId: string, turnId: string, after: number, signal: AbortSignal): AsyncIterable<CodingTurnEvent>;
  runJudge(codingSessionId: string, body?: { llm_config?: BYKModelConfigInput }): Promise<JudgeReportView>;
  publishPr(
    codingSessionId: string,
    body: {
      remote_url: string;
      token: string;
      branch: string;
      base_branch?: string;
      pr_title?: string;
      create_pr?: boolean;
      draft?: boolean;
      update_existing_branch?: boolean;
    },
  ): Promise<{
    provider: string;
    branch: string;
    commit_sha: string;
    branch_url: string;
    review_url: string;
    pr_created: boolean;
    pr_number: number | null;
    pr_url: string | null;
    pr_error_code: string | null;
    draft: boolean;
  }>;
}

type RequestFn = (method: string, path: string, options?: { body?: unknown; signal?: AbortSignal }) => Promise<unknown>;
type StreamFetchFn = (path: string, headers: Record<string, string>, signal: AbortSignal) => Promise<Response>;

const seg = encodeURIComponent;

export function codingHttp(request: RequestFn, openStream: StreamFetchFn, baseUrl = ""): CodingApi {
  const base = baseUrl.replace(/\/+$/, "");
  return {
    async sandboxStatus(stack = "python", signal) {
      return (await request("GET", `/api/coding/sandbox-status?stack=${seg(stack)}`, { signal })) as CodingSandboxStatus;
    },
    specBundleZipUrl(modelId, versionNumber) {
      return `${base}/api/models/${seg(modelId)}/versions/${versionNumber}/spec-bundle.zip`;
    },
    async listSessions(sessionId, signal) {
      const data = (await request("GET", `/api/sessions/${seg(sessionId)}/coding-sessions`, { signal })) as {
        coding_sessions?: CodingSessionView[];
      };
      return data.coding_sessions ?? [];
    },
    async createSession(sessionId, body) {
      const payload = Object.fromEntries(Object.entries(body).filter(([, v]) => v !== undefined && v !== null && v !== ""));
      return (await request("POST", `/api/sessions/${seg(sessionId)}/coding-sessions`, { body: payload })) as CodingSessionView;
    },
    async getSession(codingSessionId, signal) {
      return (await request("GET", `/api/coding-sessions/${seg(codingSessionId)}`, { signal })) as CodingSessionView;
    },
    async getDiff(codingSessionId, signal) {
      return (await request("GET", `/api/coding-sessions/${seg(codingSessionId)}/diff`, { signal })) as {
        diff: string;
        stat: CodingSessionView["diff_stat"];
      };
    },
    async startTurn(codingSessionId, body) {
      return (await request("POST", `/api/coding-sessions/${seg(codingSessionId)}/turns`, { body })) as {
        turn_id: string;
        coding_session_id: string;
        status: string;
      };
    },
    async cancelTurn(codingSessionId, turnId) {
      await request("POST", `/api/coding-sessions/${seg(codingSessionId)}/turns/${seg(turnId)}/cancel`);
    },
    async *streamTurnEvents(codingSessionId, turnId, after, signal) {
      const headers: Record<string, string> = { Accept: "text/event-stream" };
      if (after > 0) headers["Last-Event-ID"] = String(after);
      const response = await openStream(
        `/api/coding-sessions/${seg(codingSessionId)}/turns/${seg(turnId)}/events`,
        headers,
        signal,
      );
      if (!response.body) return;
      for await (const frame of readSse(response.body, signal)) {
        try {
          yield JSON.parse(frame.data) as CodingTurnEvent;
        } catch {
          // ignore malformed keepalive frame
        }
      }
    },
    async runJudge(codingSessionId, body) {
      return (await request("POST", `/api/coding-sessions/${seg(codingSessionId)}/judge`, { body: body ?? {} })) as JudgeReportView;
    },
    async publishPr(codingSessionId, body) {
      return (await request("POST", `/api/coding-sessions/${seg(codingSessionId)}/publish-pr`, { body })) as {
        provider: string;
        branch: string;
        commit_sha: string;
        branch_url: string;
        review_url: string;
        pr_created: boolean;
        pr_number: number | null;
        pr_url: string | null;
        pr_error_code: string | null;
        draft: boolean;
      };
    },
  };
}
