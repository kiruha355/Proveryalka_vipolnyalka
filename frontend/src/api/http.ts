import { codingHttp } from "./coding";
import { reviewHttp } from "./reviews";
import type { ApiCapabilities, CheckVersion, MessageBody, ProveryalkaApi } from "./api";
import { ApiError, requiresSignIn } from "./errors";
import {
  expect, expectList, isAgentRunTracePage, isDialogueView, isDocumentUpload, isArtifactEntry, isCheckRun, isModel, isModelVersion, isRun, isRunEvent, isSession, isSessionDetail,
} from "./guards";
import { readSse } from "./sse";
import { gitConnectionsHttp, repositoryHttp } from "./repositories";
import { isImageAnalysis, isImageAnalysisRecord, isImageProvenance, isImageSource, type ImageRegion } from "./images";
import type { CheckRequest, ReadyInfo, RunEvent, SourceRef } from "./types";

type FetchLike = typeof fetch;

interface RequestOptions {
  body?: unknown;
  key?: string;
  signal?: AbortSignal;
  headers?: Record<string, string>;
  resumeRead?: boolean;
}

const segment = encodeURIComponent;
const imagesPath = (sessionId: string) => `/api/sessions/${segment(sessionId)}/images`;
const imagePath = (sessionId: string, sourceId: string) => `${imagesPath(sessionId)}/${segment(sourceId)}`;

function discardResponse(response: Response) {
  // The browser may already have terminated the stream via the request signal.
  void response.body?.cancel().catch(() => {});
}

export interface AuthUser {
  id: string;
  email: string;
}

export interface AuthSession {
  user: AuthUser;
  csrf_token: string;
}

function authSession(value: unknown): AuthSession {
  const result = value as Partial<AuthSession> | null;
  if (!result?.user || typeof result.user.id !== "string" || !result.user.id
    || typeof result.user.email !== "string" || typeof result.csrf_token !== "string" || !result.csrf_token) {
    throw new ApiError("malformed", "Сервер вернул неполные данные о входе");
  }
  return { user: result.user, csrf_token: result.csrf_token };
}

interface AccountTransport {
  ownerId: string;
  csrfToken: string;
  onAuthError(error: ApiError): void;
}

export class HttpApi implements ProveryalkaApi {
  readonly id: string;
  readonly ownerId?: string;
  private readonly base: string;
  private readonly fetcher: FetchLike;
  private readonly onAuthError?: AccountTransport["onAuthError"];
  private csrfToken: string | null;
  private authEpoch = 0;
  private recoverReads = false;
  private pendingLogin?: AbortController;
  private capabilitiesPromise: Promise<ApiCapabilities> | null = null;

  readonly reviews = reviewHttp((method, path, options) => this.request(method, path, options));
  readonly coding: ReturnType<typeof codingHttp>;
  readonly repositories = repositoryHttp((method, path, options) => this.request(method, path, options));
  readonly gitConnections = gitConnectionsHttp(
    (method, path, options) => this.request(method, path, options),
    async (path, signal) => {
      const response = await this.send("DELETE", path, { signal });
      if (!response.ok) throw await errorFrom(response);
    },
  );

  constructor(baseUrl = "", fetcher?: FetchLike, account?: AccountTransport) {
    this.base = baseUrl.replace(/\/+$/, "");
    this.fetcher = fetcher ?? ((input, init) => fetch(input, init));
    this.id = `http:${this.base || "same-origin"}`;
    this.ownerId = account?.ownerId;
    this.csrfToken = account?.csrfToken ?? null;
    this.onAuthError = account?.onAuthError;
    this.coding = codingHttp(
      (method, path, options) => this.request(method, path, options),
      async (path, headers, signal) => {
        const response = await this.send("GET", path, { headers, signal });
        if (!response.ok) throw await errorFrom(response);
        return response;
      },
      this.base,
    );
  }

  /** Only a mounted workspace can show the re-login dialog and continue its reads. */
  mountWorkspace() {
    this.recoverReads = true;
    return () => {
      this.recoverReads = false;
      this.releaseReads();
    };
  }

  private releaseReads() {
    this.pendingLogin?.abort();
    this.pendingLogin = undefined;
  }

  suspendAccount() {
    this.csrfToken = null;
    this.authEpoch++;
    this.releaseReads();
  }

  resumeAccount(session: AuthSession) {
    if (this.ownerId !== session.user.id) throw new Error("Workspace account mismatch");
    this.csrfToken = session.csrf_token;
    this.releaseReads();
  }

  /** Also used by optional file extensions, so downloads share account state. */
  readonly fetchWithSession = async (input: RequestInfo | URL, init?: RequestInit, resumeRead = true): Promise<Response> => {
    const method = init?.method ?? (input instanceof Request ? input.method : "GET");
    if (!resumeRead || !this.recoverReads || method.toUpperCase() !== "GET") return this.fetchOnce(input, init);
    const signal = init?.signal ?? (input instanceof Request ? input.signal : undefined);
    for (;;) {
      const epoch = this.authEpoch;
      try {
        const response = await this.fetchOnce(input, init);
        if (epoch === this.authEpoch) return response;
        discardResponse(response);
      } catch (error) {
        if (!requiresSignIn(error) || (epoch === this.authEpoch && !this.pendingLogin)) throw error;
      }
      // Another request may have already triggered (and even completed) sign-in.
      const pending = this.pendingLogin?.signal;
      if (pending) {
        const wake = signal ? AbortSignal.any([signal, pending]) : pending;
        if (!wake.aborted) await new Promise<void>(resolve => wake.addEventListener("abort", () => resolve(), { once: true }));
      }
      if (signal?.aborted || !this.recoverReads || !this.csrfToken) throw new ApiError("aborted", "Запрос отменён");
    }
  };

  private async fetchOnce(input: RequestInfo | URL, init?: RequestInit) {
    const epoch = this.authEpoch;
    const signal = init?.signal ?? (input instanceof Request ? input.signal : undefined);
    const signedOut = () => new ApiError("http", "Требуется вход", { status: 401, code: "AUTH_REQUIRED" });
    if (this.ownerId && !this.csrfToken) {
      throw signedOut();
    }
    let headers = init?.headers;
    if (this.csrfToken) {
      headers = new Headers(headers);
      headers.set("X-CSRF-Token", this.csrfToken);
    }
    const response = await this.fetcher(input, { ...init, headers, credentials: "include" });
    const checkLifetime = () => {
      if (!signal?.aborted && epoch === this.authEpoch) return;
      discardResponse(response);
      if (signal?.aborted) throw new ApiError("aborted", "Запрос отменён");
      throw signedOut();
    };
    checkLifetime();
    if (this.onAuthError && (response.status === 401 || response.status === 403)) {
      const error = await errorFrom(response.clone());
      checkLifetime();
      if (requiresSignIn(error)) {
        this.suspendAccount();
        if (this.recoverReads) this.pendingLogin = new AbortController();
        this.onAuthError(error);
      }
    }
    return response;
  }

  async me(signal?: AbortSignal): Promise<AuthSession> {
    return authSession(await this.request("GET", "/api/auth/me", { signal }));
  }

  async login(email: string, password: string) {
    return authSession(await this.request("POST", "/api/auth/login", { body: { email, password } }));
  }

  async register(email: string, password: string) {
    await this.request("POST", "/api/auth/register", { body: { email, password } });
  }

  async requestPasswordReset(email: string) {
    await this.request("POST", "/api/auth/password/reset-request", { body: { email } });
  }

  async resetPassword(token: string, password: string) {
    await this.request("POST", "/api/auth/password/reset", { body: { token, password } });
  }

  async changePassword(current: string, next: string) {
    await this.request("POST", "/api/auth/password", { body: { current_password: current, new_password: next } });
  }

  async logout(all: boolean) {
    await this.request(all ? "DELETE" : "POST", all ? "/api/auth/sessions" : "/api/auth/logout");
  }

  // Read-only capability discovery is shared across consumers. Do not bind its
  // cached promise to a StrictMode mount signal that can be aborted on remount.
  capabilities(_signal?: AbortSignal): Promise<ApiCapabilities> {
    if (!this.capabilitiesPromise) {
      this.capabilitiesPromise = this.request("GET", "/capabilities")
        .then(detectCapabilities)
        .catch((error: unknown) => {
          // Older deployments may serve a 404 or the SPA shell for an unknown path.
          if (error instanceof ApiError && (error.status === 404 || error.kind === "malformed")) {
            return this.request("GET", "/openapi.json").then(detectCapabilities);
          }
          throw error;
        })
        .catch((error: unknown) => {
          this.capabilitiesPromise = null;
          throw error;
        });
    }
    return this.capabilitiesPromise;
  }

  async ready(signal?: AbortSignal): Promise<ReadyInfo> {
    const value = await this.request("GET", "/ready", { signal });
    if (typeof value !== "object" || value === null) {
      throw new ApiError("malformed", "Ответ /ready не подтверждает готовность сервера");
    }
    const info = value as ReadyInfo;
    if (info.status !== "ready"
      || (info.checker !== undefined && typeof info.checker !== "string")
      || (info.llm_provider != null && typeof info.llm_provider !== "string")
      || (info.agent_configured !== undefined && typeof info.agent_configured !== "boolean")) {
      throw new ApiError("malformed", "Ответ /ready не подтверждает готовность сервера");
    }
    return info;
  }

  async listSessions(signal?: AbortSignal) {
    return expectList(await this.request("GET", "/api/sessions?limit=200", { signal }), isSession, "Список сессий");
  }

  async createSession(body: { title: string }, key: string, signal?: AbortSignal) {
    return expect(await this.request("POST", "/api/sessions", { body: { title: body.title, mode: "analyzer" }, key, signal }), isSession, "Сессия");
  }

  async getSession(sessionId: string, signal?: AbortSignal) {
    return expect(await this.request("GET", `/api/sessions/${segment(sessionId)}`, { signal }), isSessionDetail, "Сессия с историей");
  }

  async deleteSession(sessionId: string) {
    await this.request("DELETE", `/api/sessions/${segment(sessionId)}`);
  }

  async sendMessage(sessionId: string, body: MessageBody, key: string, signal?: AbortSignal) {
    const payload: MessageBody = { ...body };
    return expect(await this.request("POST", `/api/sessions/${segment(sessionId)}/messages`, { body: payload, key, signal }), isRun, "Запуск агента");
  }

  async getDialogue(sessionId: string, signal?: AbortSignal) {
    return expect(await this.request("GET", `/api/sessions/${segment(sessionId)}/dialogue`, { signal }), isDialogueView, "Диалог");
  }
  async retryPending(sessionId: string, key: string, signal?: AbortSignal) {
    return expect(await this.request("POST", `/api/sessions/${segment(sessionId)}/pending/retry`, {key, signal}), isRun, "Повтор анализа");
  }
  async discardPending(sessionId: string, signal?: AbortSignal) {
    return expect(await this.request("POST", `/api/sessions/${segment(sessionId)}/pending/discard`, {signal}), isDialogueView, "Диалог");
  }
  async retryExplanation(runId: string, key: string, signal?: AbortSignal) {
    return expect(await this.request("POST", `/api/checks/${segment(runId)}/explanation`, {key, signal}), isRun, "Объяснение");
  }
  async uploadDocument(sessionId: string, file: File, key: string, signal?: AbortSignal) {
    const body = new FormData(); body.append("file", file);
    const response = await this.request("POST", `/api/sessions/${segment(sessionId)}/documents`, { body, key, signal });
    const data = expect(response, isDocumentUpload, "Загруженный документ");
    return {id: data.source.id, session_id: sessionId, filename: data.document.filename,
      media_type: data.document.media_type, size: data.document.size_bytes, status: "extracted" as const,
      text: data.source.text, error: null, skipped: data.document.skipped};
  }

  async createSessionFromDocument(title: string, file: File, key: string, signal?: AbortSignal) {
    const body = new FormData();
    body.append("title", title);
    body.append("file", file);
    const data = await this.request("POST", "/api/sessions/from-document", { body, key, signal });
    return expect((data as { session?: unknown } | null)?.session, isSession, "Сессия с документом");
  }

  async getRun(runId: string, signal?: AbortSignal) {
    return expect(await this.request("GET", `/api/runs/${segment(runId)}`, { signal }), isRun, "Запуск");
  }

  async uploadImage(sessionId: string, file: File, key: string, signal?: AbortSignal) {
    const body = new FormData();
    body.append("file", file);
    return expect(await this.request("POST", imagesPath(sessionId), { body, key, signal }), isImageSource, "Загруженное изображение");
  }

  async listImages(sessionId: string, signal?: AbortSignal) {
    return expectList(await this.request("GET", imagesPath(sessionId), { signal }), isImageSource, "Изображения");
  }

  getImageContentUrl(sessionId: string, sourceId: string) {
    return `${this.base}${imagePath(sessionId, sourceId)}/content`;
  }

  async analyzeImage(sessionId: string, sourceId: string, region: ImageRegion | null, key: string, signal?: AbortSignal) {
    return expect(await this.request("POST", `${imagePath(sessionId, sourceId)}/analysis`, { body: { region }, key, signal }),
      isImageAnalysis, "Разбор изображения");
  }

  async listImageAnalyses(sessionId: string, sourceId: string, signal?: AbortSignal) {
    return expectList(await this.request("GET", `${imagePath(sessionId, sourceId)}/analyses`, { signal }),
      isImageAnalysisRecord, "Сохранённые разборы изображения");
  }

  async useImageAnalysisInDialogue(
    sessionId: string,
    sourceId: string,
    analysisId: string,
    key: string,
    signal?: AbortSignal,
    options?: { text?: string; questionId?: string | null; baseVersionId?: string | null },
  ) {
    const source = await this.request("POST", `${imagePath(sessionId, sourceId)}/analyses/${segment(analysisId)}/source`, { signal });
    if (typeof source !== "object" || source === null || !("id" in source) || typeof source.id !== "string") {
      throw new ApiError("malformed", "Текстовый источник разбора");
    }
    const body: { source_id: string; text?: string; question_id?: string; base_version_id?: string } = { source_id: source.id };
    if (options?.text) body.text = options.text;
    if (options?.questionId) body.question_id = options.questionId;
    if (options?.baseVersionId) body.base_version_id = options.baseVersionId;
    return this.sendMessage(sessionId, body, key, signal);
  }

  async getImageProvenance(sessionId: string, ref: Pick<SourceRef, "source_id" | "start" | "end">, signal?: AbortSignal) {
    const params = new URLSearchParams({ start: String(ref.start), end: String(ref.end) });
    const value = await this.request("GET", `/api/sessions/${segment(sessionId)}/sources/${segment(ref.source_id)}/provenance?${params}`, { signal });
    if (value === null || (typeof value === "object" && value !== null && "kind" in value && value.kind === "repository")) return null;
    return expect(value, isImageProvenance, "Ссылка на область изображения");
  }

  async listAgentRuns(sessionId: string, before?: number | null, signal?: AbortSignal) {
    const query = new URLSearchParams({limit: "50"});
    if (before !== undefined && before !== null) query.set("before", String(before));
    return expect(await this.request("GET", `/api/sessions/${segment(sessionId)}/agent-runs?${query}`, {signal}), isAgentRunTracePage, "Ход работы агента");
  }

  async cancelRun(runId: string, signal?: AbortSignal) {
    return expect(await this.request("POST", `/api/runs/${segment(runId)}/cancel`, { signal }), isRun, "Запуск");
  }

  async *streamEvents(runId: string, after: number, signal: AbortSignal): AsyncIterable<RunEvent> {
    const headers: Record<string, string> = { Accept: "text/event-stream" };
    if (after > 0) headers["Last-Event-ID"] = String(after);
    const response = await this.send("GET", `/api/runs/${segment(runId)}/events`, { signal, headers });
    if (!response.ok) throw await errorFrom(response);
    const type = response.headers.get("content-type") ?? "";
    if (!type.includes("text/event-stream") || !response.body) {
      throw new ApiError("malformed", "Поток событий вернул не text/event-stream");
    }
    for await (const message of readSse(response.body, signal)) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(message.data);
      } catch {
        throw new ApiError("malformed", "Событие запуска содержит некорректный JSON");
      }
      yield expect(parsed, isRunEvent, "Событие запуска");
    }
  }

  async listModels(sessionId: string, signal?: AbortSignal) {
    return expectList(await this.request("GET", `/api/sessions/${segment(sessionId)}/models`, { signal }), isModel, "Список моделей");
  }

  async listVersions(modelId: string, signal?: AbortSignal) {
    return expectList(await this.request("GET", `/api/models/${segment(modelId)}/versions`, { signal }), isModelVersion, "Список версий");
  }

  async getVersion(modelId: string, number: number, signal?: AbortSignal) {
    return expect(await this.request("GET", `/api/models/${segment(modelId)}/versions/${number}`, { signal }), isModelVersion, "Версия");
  }

  async listCheckRuns(version: CheckVersion, signal?: AbortSignal) {
    const runs = expectList(
      await this.request("GET", `/api/models/${segment(version.model_id)}/versions/${version.number}/checks`, { signal }),
      isRun,
      "Список проверок версии",
    );
    return runs.map((r) => r.run_id);
  }

  async createVersion(modelId: string, body: {spec: import("./types").BehavioralModel; parent_id?: string | null}, key: string, signal?: AbortSignal) {
    return expect(await this.request("POST", `/api/models/${segment(modelId)}/versions`, {body, key, signal}), isModelVersion, "Новая версия модели");
  }

  async approveVersion(modelId: string, number: number, signal?: AbortSignal) {
    return expect(await this.request("POST", `/api/models/${segment(modelId)}/versions/${number}/approve`, { signal }), isModelVersion, "Версия");
  }

  async createCheck(modelId: string, number: number, body: CheckRequest, key: string, signal?: AbortSignal) {
    const payload: Record<string, unknown> = { property_ids: body.property_ids };
    if (body.explain !== undefined) payload.explain = body.explain;
    if (body.limits) payload.limits = body.limits;
    return expect(await this.request("POST", `/api/models/${segment(modelId)}/versions/${number}/checks`, { body: payload, key, signal }), isRun, "Запуск проверки");
  }

  async getCheck(runId: string, signal?: AbortSignal) {
    return expect(await this.request("GET", `/api/checks/${segment(runId)}`, { signal }), isCheckRun, "Результат проверки");
  }

  async listArtifacts(runId: string, signal?: AbortSignal) {
    return expectList(await this.request("GET", `/api/checks/${segment(runId)}/artifacts`, { signal }), isArtifactEntry, "Список файлов прогона");
  }

  artifactUrl(runId: string, name: string): string {
    // Encode each path segment but keep the separators the server expects.
    const path = name.split("/").map(segment).join("/");
    return `${this.base}/api/checks/${segment(runId)}/artifacts/${path}`;
  }

  async downloadArtifact(runId: string, name: string, signal?: AbortSignal) {
    const response = await this.send("GET", this.artifactUrl(runId, name).slice(this.base.length), { signal });
    if (!response.ok) throw await errorFrom(response);
    return response.blob();
  }

  private async send(method: string, path: string, options: RequestOptions): Promise<Response> {
    const headers: Record<string, string> = { ...(options.headers ?? {}) };
    if (options.body !== undefined && !(options.body instanceof FormData)) headers["Content-Type"] = "application/json";
    if (options.key) headers["Idempotency-Key"] = options.key;
    try {
      const send = path.startsWith("/api/") ? this.fetchWithSession : this.fetcher;
      return await send(`${this.base}${path}`, {
        method,
        headers,
        credentials: "include",
        body: options.body === undefined ? undefined : options.body instanceof FormData ? options.body : JSON.stringify(options.body),
        signal: options.signal,
      }, options.resumeRead);
    } catch (error) {
      if (options.signal?.aborted) throw new ApiError("aborted", "Запрос отменён");
      if (error instanceof ApiError) throw error;
      throw new ApiError("network", error instanceof Error ? error.message : "Сетевая ошибка");
    }
  }

  private async request(method: string, path: string, options: RequestOptions = {}): Promise<unknown> {
    const response = await this.send(method, path, options);
    if (!response.ok) throw await errorFrom(response);
    if (response.status === 204) return;
    try {
      return await response.json();
    } catch {
      if (options.signal?.aborted) throw new ApiError("aborted", "Запрос отменён");
      throw new ApiError("malformed", "не удалось прочитать JSON", { status: response.status });
    }
  }
}

async function errorFrom(response: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // A proxy error page or empty body: keep the status only.
  }
  const envelope = typeof body === "object" && body !== null ? (body as { error?: { code?: unknown; message?: unknown; details?: unknown } }).error : undefined;
  if (envelope && typeof envelope.code === "string") {
    return new ApiError("http", typeof envelope.message === "string" ? envelope.message : response.statusText, {
      status: response.status,
      code: envelope.code,
      details: Array.isArray(envelope.details) ? envelope.details : [],
    });
  }
  // Vite's proxy answers 502/504 when the backend is down: that is a lost connection.
  if (response.status === 502 || response.status === 504) {
    return new ApiError("network", `Сервер API недоступен (HTTP ${response.status})`, { status: response.status });
  }
  return new ApiError("http", response.statusText || "Ошибка сервера", { status: response.status });
}

export function detectCapabilities(doc: unknown): ApiCapabilities {
  const paths = (doc as { paths?: Record<string, unknown> })?.paths ?? {};
  const schemas = (doc as { components?: { schemas?: Record<string, { properties?: Record<string, unknown> }> } })?.components?.schemas ?? {};
  if (typeof paths !== "object" || !("/api/sessions" in paths)) {
    throw new ApiError("malformed", "OpenAPI сервера не содержит маршрутов Проверялки");
  }
  const checksPath = paths["/api/models/{model_id}/versions/{number}/checks"];
  return {
    adapter: "http",
    agent: "/api/sessions/{session_id}/messages" in paths,
    questionId: Boolean(schemas.MessageCreate?.properties && "question_id" in schemas.MessageCreate.properties),
    fileDialogue: Boolean(schemas.MessageCreate?.properties && "file_context" in schemas.MessageCreate.properties),
    customLimits: true,
    artifacts: "/api/checks/{run_id}/artifacts" in paths,
    checkDiscovery: typeof checksPath === "object" && checksPath !== null && "get" in checksPath,
    documents: "/api/sessions/{session_id}/documents" in paths,
    atomicDocumentUpload: "/api/sessions/from-document" in paths,
    dialogue: "/api/sessions/{session_id}/dialogue" in paths,
    explanations: "/api/checks/{run_id}/explanation" in paths,
    agentTrace: "/api/sessions/{session_id}/agent-runs" in paths,
    repositories: "/api/sessions/{session_id}/repositories" in paths,
    repositoryPlan: "/api/sessions/{session_id}/repositories/{snapshot_id}/selection" in paths,
    repositoryContent: "/api/sessions/{session_id}/repositories/{snapshot_id}/files/content" in paths,
    sourceProvenance: "/api/sessions/{session_id}/sources/{source_id}/provenance" in paths,
    sourceAttachments: Boolean(schemas.MessageCreate?.properties && "base_version_id" in schemas.MessageCreate.properties),
    gitConnections: "/api/connections" in paths,
    reviews: "/api/sessions/{session_id}/versions/{version_id}/reviews" in paths,
    coding: "/api/coding-sessions/{coding_session_id}" in paths,
    deleteSessions: "delete" in ((paths["/api/sessions/{session_id}"] ?? {}) as object),
    images: "/api/sessions/{session_id}/images/{source_id}/analyses/{analysis_id}/source" in paths &&
      "/api/sessions/{session_id}/sources/{source_id}/provenance" in paths,
  };
}
