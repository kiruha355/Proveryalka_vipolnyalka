import { readSse } from "./sse";
import type { PropertyKind, SkippedFile, Value, VerificationStatus } from "./types";

export interface CommandReceiptView {
  receipt_id: string;
  check_key?: string;
  sandbox_profile?: string;
  command: string;
  purpose: string;
  exit_code: number;
  duration_ms: number;
  stale: boolean;
  verification_status: string;
  parsed_tests?: { passed: number | null; failed: number | null; skipped: number | null } | null;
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
  conformance_stale_reason?: "workspace_changed" | "oracle_changed";
  verified_empirically: boolean;
  tests_passed?: boolean;
  empirical_passed_count: number;
  empirical_failed_count: number;
  stale_receipts_count: number;
  unverified_due_to_env_limit: EnvLimitationView[];
  runtime_verified: boolean;
  missing_runtime_checks?: string[];
  runtime_issues?: { tests?: string; launch?: string; environment?: string };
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
  verified_summary: VerificationSummaryView;
  conformance_run_id: string | null;
  verdict: "PASS" | "PASS_WITH_LIMITATIONS" | "CHANGES_REQUESTED" | "REJECTED_CHEATING";
  summary: string;
  receipt_trust: string;
  model_label: string;
  anti_cheat_checks: Record<string, { status: "pass" | "fail" | "n/a"; evidence: string }>;
  findings: JudgeFindingView[];
  created_at: string;
}

interface ScenarioResult {
  status: "applied" | "rejected";
  next?: Record<string, Value> | null;
  code?: string | null;
}

export interface MatchedScenario {
  case_id: string;
  featured: boolean;
  title: string | null;
  transition: string;
  state: Record<string, Value>;
  expected: ScenarioResult;
  actual: ScenarioResult | null;
}

export interface ConformanceRunView {
  conformance_run_id: string;
  workspace_tree_hash: string;
  verdict: string;
  trust_level: string;
  transport: string;
  driver_language: string;
  driver_entry: string;
  counts: Record<string, number>;
  scenarios?: MatchedScenario[];
  differences: Array<{
    case_id?: string; message?: string; requirement_ids?: string[];
    state?: unknown; transition?: string; expected?: unknown; actual?: unknown;
  }>;
  created_at: string;
}

export interface CodingTurnView {
  turn_id: string;
  conformance_run_id?: string | null;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  user_message: string;
  attachments?: { filename: string; kind: "document" | "image"; skipped?: SkippedFile[] }[];
  assistant_reply: string | null;
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface CodingSessionView {
  coding_session_id: string;
  publication_revision: string;
  approved?: boolean;
  workspace_file_count?: number;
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
  base_commit_sha?: string | null;
  has_unpublished_changes?: boolean;
  diff_stat: {
    created: string[];
    updated: string[];
    deleted: string[];
    changed_files: string[];
    total_changed: number;
    diff_sha256?: string;
    truncated?: boolean;
  };
  receipts: CommandReceiptView[];
  limitations: EnvLimitationView[];
  verification_summary: VerificationSummaryView;
  auto_judge?: boolean;
  judge_error?: { code: string; message: string } | null;
  model_label?: string | null;
  tlc_summary?: {
    state: string;
    properties: Array<{
      property_id: string;
      kind: PropertyKind | null;
      status: VerificationStatus | null;
      check_run_id: string | null;
    }>;
  };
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

export type TestRun = Pick<CommandReceiptView, "command" | "purpose" | "check_key" | "sandbox_profile" | "verification_status" |
  "exit_code" | "parsed_tests" | "stdout_excerpt" | "stderr_excerpt">;

export type CodingTurnEvent = { id: number; created_at: string } & (
  | { type: "tool_call"; data: { tool: string; purpose?: string; command?: string } }
  | { type: "tool_result"; data: { tool: string; workspace_tree_hash?: string } & Partial<TestRun> }
  | { type: "files_changed"; data: { path: string; workspace_tree_hash: string } }
  | { type: "conformance_checked"; data: Pick<ConformanceRunView, "conformance_run_id" | "verdict" | "counts" | "workspace_tree_hash"> }
  | { type: "judge_started"; data: { attempt: number } }
  | { type: "judge_finished"; data: { attempt: number; verdict: JudgeReportView["verdict"]; judge_run_id: string } }
  | { type: "judge_failed"; data: { code: string; message: string } }
  | { type: "repair_started"; data: { attempt: number; reason: "judge" | "checks" } }
  | { type: "turn_started" | "sandbox_ready" | "env_limitation" | "turn_finished"; data: Record<string, unknown> }
);

export interface CodingFileIndex {
  workspace_tree_hash: string;
  files: { path: string; size: number; sha256: string; change: "created" | "updated" | null }[];
}

interface CodingProjectSummary {
  coding_session_id: string;
  updated_at: string;
  model_id: string;
  version_number: number;
  status: string;
  target_stack: string;
  sandbox_profile: string;
  total_changed: number;
}

export interface CodingApi {
  projectZipUrl(codingSessionId: string, expectedTree?: string): string;
  downloadProjectZip(codingSessionId: string, expectedTree: string, signal: AbortSignal): Promise<void>;
  getConformance(runId: string, signal?: AbortSignal): Promise<ConformanceRunView>;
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
    key?: string,
  ): Promise<CodingSessionView>;
  getSession(codingSessionId: string, signal?: AbortSignal, resumeRead?: boolean): Promise<CodingSessionView>;
  listProjects(sessionId: string, signal?: AbortSignal): Promise<CodingProjectSummary[]>;
  listFiles(codingSessionId: string, signal?: AbortSignal): Promise<CodingFileIndex>;
  getFile(codingSessionId: string, path: string, signal?: AbortSignal): Promise<{ path: string; sha256: string; content: string | null }>;
  getDiff(codingSessionId: string, signal?: AbortSignal): Promise<{ diff: string; stat: CodingSessionView["diff_stat"] }>;
  startTurn(
    codingSessionId: string,
    body: { message: string; max_steps?: number; files?: File[] },
    key?: string,
  ): Promise<{ turn_id: string; coding_session_id: string; status: "queued"; created_at: string; attachments?: CodingTurnView["attachments"] }>;
  cancelTurn(codingSessionId: string, turnId: string): Promise<void>;
  streamTurnEvents(codingSessionId: string, turnId: string, after: number, signal: AbortSignal): AsyncIterable<CodingTurnEvent>;
  publishPr(
    codingSessionId: string,
    body: {
      remote_url: string;
      token: string;
      branch: string;
      expected_publication_revision?: string;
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

type RequestFn = (method: string, path: string, options?: { body?: unknown; key?: string; signal?: AbortSignal; resumeRead?: boolean }) => Promise<unknown>;
type StreamFetchFn = (path: string, headers: Record<string, string>, signal: AbortSignal) => Promise<Response>;

const seg = encodeURIComponent;

export function codingHttp(request: RequestFn, openStream: StreamFetchFn, baseUrl = ""): CodingApi {
  const base = baseUrl.replace(/\/+$/, "");
  const projectPath = (id: string, tree?: string) =>
    `/api/coding-sessions/${seg(id)}/project.zip${tree ? `?expected_tree=${seg(tree)}` : ""}`;
  return {
    projectZipUrl(codingSessionId, expectedTree) {
      return base + projectPath(codingSessionId, expectedTree);
    },
    async downloadProjectZip(id, tree, signal) {
      const response = await openStream(projectPath(id, tree), { Accept: "application/zip" }, signal);
      const archive = await response.blob();
      if (signal.aborted) return;
      const link = document.createElement("a");
      const url = URL.createObjectURL(archive);
      try {
        link.href = url;
        link.download = "project.zip";
        document.body.append(link);
        link.click();
      } finally {
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 0);
      }
    },
    async getConformance(runId, signal) {
      return (await request("GET", `/api/conformance-runs/${seg(runId)}`, { signal })) as ConformanceRunView;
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
    async createSession(sessionId, body, key) {
      const payload = Object.fromEntries(Object.entries(body).filter(([, v]) => v !== undefined && v !== null && v !== ""));
      return (await request("POST", `/api/sessions/${seg(sessionId)}/coding-sessions`, { body: payload, key })) as CodingSessionView;
    },
    async getSession(codingSessionId, signal, resumeRead) {
      return (await request("GET", `/api/coding-sessions/${seg(codingSessionId)}`, { signal, resumeRead })) as CodingSessionView;
    },
    async listProjects(sessionId, signal) {
      const data = await request("GET", `/api/sessions/${seg(sessionId)}/coding-sessions?summary=true`, { signal }) as {
        coding_sessions: CodingProjectSummary[];
      };
      return data.coding_sessions;
    },
    async listFiles(codingSessionId, signal) {
      return await request("GET", `/api/coding-sessions/${seg(codingSessionId)}/files`, { signal }) as CodingFileIndex;
    },
    async getFile(codingSessionId, path, signal) {
      const file = path.split("/").map(seg).join("/");
      return await request("GET", `/api/coding-sessions/${seg(codingSessionId)}/files/${file}`, { signal }) as {
        path: string; sha256: string; content: string | null;
      };
    },
    async getDiff(codingSessionId, signal) {
      return (await request("GET", `/api/coding-sessions/${seg(codingSessionId)}/diff`, { signal })) as {
        diff: string;
        stat: CodingSessionView["diff_stat"];
      };
    },
    async startTurn(codingSessionId, { files, ...params }, key) {
      const path = `/api/coding-sessions/${seg(codingSessionId)}/turns`;
      if (!files?.length) return request("POST", path, { body: params, key }) as ReturnType<CodingApi["startTurn"]>;
      const body = new FormData();
      body.append("message", params.message);
      if (params.max_steps != null) body.append("max_steps", String(params.max_steps));
      for (const file of files) body.append("files", file);
      return request("POST", path + "-with-files", { body, key }) as ReturnType<CodingApi["startTurn"]>;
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
