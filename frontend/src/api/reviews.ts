import { expect, expectList, isObject, isRun } from "./guards";
import type { Run, SourceRef } from "./types";

export interface ReviewFinding {
  kind: "missing" | "unsupported" | "domain" | "source" | "preserved" | "impact" | "conflict" | "coverage";
  text: string;
  element_id: string | null;
  source_ref: SourceRef;
  location: { path: string; start_line: number; end_line: number; snapshot_id?: string; commit_sha?: string } | null;
}

export interface ModelReview {
  id: string;
  version_id: string;
  created_at: string;
  mode: "review" | "impact";
  feature: string | null;
  source_id: string | null;
  snapshot_id?: string | null;
  commit_sha?: string | null;
  summary: string;
  findings: ReviewFinding[];
}

export interface ReviewApi {
  list(session: string, version: string, signal?: AbortSignal): Promise<ModelReview[]>;
  create(session: string, version: string, body: { snapshot_id?: string; feature?: string }, key: string): Promise<ModelReview>;
  apply(session: string, version: string, review: string): Promise<Run>;
}

type Request = (method: string, path: string, options?: { body?: unknown; key?: string; signal?: AbortSignal }) => Promise<unknown>;

const isReview = (value: unknown): value is ModelReview =>
  isObject(value) && typeof value.id === "string" && typeof value.version_id === "string" && typeof value.summary === "string"
  && (value.snapshot_id == null || typeof value.snapshot_id === "string")
  && (value.commit_sha == null || typeof value.commit_sha === "string")
  && (value.mode === "review" || value.mode === "impact")
  && Array.isArray(value.findings) && value.findings.every((item) => isObject(item) && typeof item.text === "string" && isObject(item.source_ref));

export function reviewHttp(request: Request): ReviewApi {
  const path = (session: string, version: string) =>
    `/api/sessions/${encodeURIComponent(session)}/versions/${encodeURIComponent(version)}/reviews`;
  return {
    async list(session, version, signal) {
      return expectList(await request("GET", path(session, version), { signal }), isReview, "Сверка модели");
    },
    async create(session, version, body, key) {
      return expect(await request("POST", path(session, version), { body, key }), isReview, "Сверка модели");
    },
    async apply(session, version, review) {
      return expect(await request("POST", `${path(session, version)}/${encodeURIComponent(review)}/apply`), isRun, "Запуск агента");
    },
  };
}
