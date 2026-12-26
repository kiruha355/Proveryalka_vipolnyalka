import { checkArchivePath } from "./safe-path";
import { ApiError, describeApiError, isApiError, readJson, type HttpOptions } from "../api/http";
import { VERIFICATION_STATES } from "./contract";
import type {
  CodegenStatus,
  ComparisonRequest,
  Generation,
  GenerationOptions,
  Publication,
  PublicationRequest,
  RepositorySnapshot,
  Specification,
  TestRun,
  VerificationState,
  VersionRef,
} from "./contract";

/**
 * Клиент генерации проекта и песочницы тестов по
 * codegen-integration-contract.md (маршруты /api/codegen/*, /api/generations/*,
 * /api/test-runs/*). Компоненты #49 работают только через этот интерфейс.
 */

export type CodegenAvailability =
  | { available: true; status: CodegenStatus }
  | { available: false; reason: string };

export type ArchiveDownload = {
  bytes: Uint8Array;
  fileName: string | null;
  codeHash: string | null;
};

export interface ComparisonProvider {
  listSnapshots(sessionId: string, signal?: AbortSignal): Promise<RepositorySnapshot[]>;
  list(generationId: string, signal?: AbortSignal): Promise<TestRun[]>;
  start(generationId: string, body: ComparisonRequest, key: string): Promise<TestRun>;
}

export interface CodegenProvider {
  /** Подпись источника, если это не живой сервер (например, «Запись прогона генератора»). */
  readonly label: string | null;
  status(signal?: AbortSignal): Promise<CodegenAvailability>;
  listGenerations(
    version: Pick<VersionRef, "model_id" | "number">,
    signal?: AbortSignal,
    onVerificationState?: (state: VerificationState | null) => void,
  ): Promise<Generation[]>;
  getGeneration(
    generationId: string,
    signal?: AbortSignal,
  ): Promise<Generation>;
  readFile(
    generationId: string,
    path: string,
    signal?: AbortSignal,
  ): Promise<{ bytes: Uint8Array; sha256Header: string | null }>;
  downloadArchive(
    generationId: string,
    signal?: AbortSignal,
  ): Promise<ArchiveDownload>;
  createGeneration(
    version: Pick<VersionRef, "model_id" | "number">,
    options: GenerationOptions,
    key: string,
    signal?: AbortSignal,
  ): Promise<Generation>;
  listTestRuns(generationId: string, signal?: AbortSignal): Promise<TestRun[]>;
  getTestRun(testRunId: string, signal?: AbortSignal): Promise<TestRun>;
  startTestRun(
    generationId: string,
    key: string,
    signal?: AbortSignal,
  ): Promise<TestRun>;
  cancelTestRun(testRunId: string, signal?: AbortSignal): Promise<TestRun>;
  getTestLog(testRunId: string, signal?: AbortSignal): Promise<string>;
  readonly comparisons?: ComparisonProvider;
  /** Нет у записи прогона: она хранит только проект на Python. */
  getSpecification?(
    version: Pick<VersionRef, "model_id" | "number">,
    signal?: AbortSignal,
  ): Promise<Specification>;
  publish?(
    version: Pick<VersionRef, "model_id" | "number">,
    body: PublicationRequest,
    key: string,
  ): Promise<Publication>;
}

/** Кодирует каждый сегмент пути отдельно, сохраняя «/». */
export function encodePathSegments(path: string): string {
  return path.split("/").map(encodeURIComponent).join("/");
}

/** Имя файла из Content-Disposition (только для подписи сохранения). */
export function dispositionFileName(header: string | null): string | null {
  if (!header) return null;
  const star = /filename\*=UTF-8''([^;]+)/i.exec(header);
  const plain =
    /filename="([^"]+)"/i.exec(header) ?? /filename=([^;]+)/i.exec(header);
  const raw = star?.[1] ?? plain?.[1];
  if (!raw) return null;
  let name: string;
  try {
    name = decodeURIComponent(raw.trim());
  } catch {
    name = raw.trim();
  }
  // Только последний сегмент и без управляющих символов: имя не должно задавать путь.
  const last = name.split(/[\\/]/).pop() ?? "";
  const clean = last.replace(/[\u0000-\u001f\u007f]/g, "").trim();
  return clean && clean !== "." && clean !== ".." ? clean : null;
}

export type CodegenHttpOptions = HttpOptions & {
  label?: string | null;
};

export function createCodegenProvider(
  options: CodegenHttpOptions = {},
): CodegenProvider {
  const base = (options.baseUrl ?? "").replace(/\/+$/, "");
  const doFetch =
    options.fetch ??
    ((...args: Parameters<typeof fetch>) => globalThis.fetch(...args));
  const get = (path: string, signal?: AbortSignal) =>
    doFetch(`${base}${path}`, {
      credentials: "include",
      headers: { Accept: "application/json" },
      signal: signal ?? null,
    });
  const post = (
    path: string,
    body: unknown,
    key: string | null,
    signal?: AbortSignal,
  ) => {
    const csrf = options.getCsrfToken?.();
    return doFetch(`${base}${path}`, {
      method: "POST",
      credentials: "include",
      headers: {
        Accept: "application/json",
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        ...(key ? { "Idempotency-Key": key } : {}),
        ...(csrf ? { "X-CSRF-Token": csrf } : {}),
      },
      body: body === undefined ? null : JSON.stringify(body),
      signal: signal ?? null,
    });
  };
  const versionPath = (ref: Pick<VersionRef, "model_id" | "number">) =>
    `/api/models/${encodeURIComponent(ref.model_id)}/versions/${encodeURIComponent(String(ref.number))}`;
  const version = (ref: Pick<VersionRef, "model_id" | "number">) =>
    `${versionPath(ref)}/generations`;
  const generation = (id: string) =>
    `/api/generations/${encodeURIComponent(id)}`;
  const testRun = (id: string) => `/api/test-runs/${encodeURIComponent(id)}`;
  const comparisons = (id: string) => `${generation(id)}/comparisons`;

  return {
    label: options.label ?? null,
    async status(signal) {
      let response: Response;
      try {
        response = await get("/api/codegen/status", signal);
      } catch (error) {
        if (signal?.aborted || isApiError(error)) throw error;
        return { available: false, reason: "Нет связи с сервером генерации" };
      }
      if (response.status === 404) {
        return {
          available: false,
          reason:
            "На сервере не подключён модуль генерации (нет /api/codegen/status)",
        };
      }
      return {
        available: true,
        status: await readJson<CodegenStatus>(response, options.onAuthError),
      };
    },
    async listGenerations(ref, signal, onVerificationState) {
      const response = await get(version(ref), signal);
      const generations = await readJson<Generation[]>(response, options.onAuthError);
      const state = response.headers.get("X-TLC-Verification-State");
      onVerificationState?.(VERIFICATION_STATES.find((candidate) => candidate === state) ?? null);
      return generations;
    },
    async getGeneration(id, signal) {
      return readJson<Generation>(
        await get(generation(id), signal),
        options.onAuthError,
      );
    },
    async readFile(id, path, signal) {
      const checked = checkArchivePath(path);
      if (!checked.ok) throw new Error(checked.reason);
      const response = await doFetch(
        `${base}${generation(id)}/files/${encodePathSegments(path)}`,
        { credentials: "include", signal: signal ?? null },
      );
      if (!response.ok) await readJson(response, options.onAuthError);
      return {
        bytes: new Uint8Array(await response.arrayBuffer()),
        sha256Header: response.headers.get("X-Content-SHA256"),
      };
    },
    async downloadArchive(id, signal) {
      const response = await doFetch(`${base}${generation(id)}/archive`, {
        credentials: "include",
        signal: signal ?? null,
      });
      if (!response.ok) await readJson(response, options.onAuthError);
      return {
        bytes: new Uint8Array(await response.arrayBuffer()),
        fileName: dispositionFileName(
          response.headers.get("Content-Disposition"),
        ),
        codeHash: response.headers.get("X-Code-Hash"),
      };
    },
    async createGeneration(ref, { allowUnverified, target, technicalConditions, applicationMode }, key, signal) {
      return readJson<Generation>(
        await post(
          version(ref),
          {
            ...(allowUnverified ? { allow_unverified: true } : {}),
            ...(target === undefined ? {} : { target }),
            ...(technicalConditions === undefined ? {} : { technical_conditions: technicalConditions }),
            ...(applicationMode === undefined ? {} : { application_mode: applicationMode }),
          },
          key,
          signal,
        ),
        options.onAuthError,
      );
    },
    async listTestRuns(id, signal) {
      return readJson<TestRun[]>(
        await get(`${generation(id)}/test-runs`, signal),
        options.onAuthError,
      );
    },
    async getTestRun(id, signal) {
      return readJson<TestRun>(
        await get(testRun(id), signal),
        options.onAuthError,
      );
    },
    async startTestRun(id, key, signal) {
      return readJson<TestRun>(
        await post(`${generation(id)}/test-runs`, {}, key, signal),
        options.onAuthError,
      );
    },
    async cancelTestRun(id, signal) {
      return readJson<TestRun>(
        await post(`${testRun(id)}/cancel`, undefined, null, signal),
        options.onAuthError,
      );
    },
    async getTestLog(id, signal) {
      const response = await doFetch(`${base}${testRun(id)}/log`, {
        credentials: "include",
        signal: signal ?? null,
      });
      if (!response.ok) await readJson(response, options.onAuthError);
      return response.text();
    },
    async getSpecification(ref, signal) {
      return readJson<Specification>(
        await get(`${versionPath(ref)}/specification`, signal),
        options.onAuthError,
      );
    },
    async publish(ref, body, key) {
      // 403 здесь означает отказ GitHub или GitLab, вход в Проверялку остаётся в силе.
      const response = await post(`${versionPath(ref)}/publications`, body, key);
      const saved = await readJson<Publication>(response);
      if (saved?.branch !== body.branch
        || ![saved.directory, saved.commit_sha].every((value) => typeof value === "string" && value.trim())
        || ![saved.branch_url, saved.review_url].every((url) => typeof url === "string" && url.startsWith("https://")))
        throw new ApiError(response.status, "INVALID_RESPONSE", "Сервер не подтвердил запись файлов.");
      return saved;
    },
    comparisons: {
      async listSnapshots(sessionId, signal) {
        const path = `/api/sessions/${encodeURIComponent(sessionId)}/repositories`;
        const snapshots: RepositorySnapshot[] = [];
        const limit = 100;
        for (let offset = 0; ; offset += limit) {
          const page = await readJson<RepositorySnapshot[]>(
            await get(`${path}?limit=${limit}&offset=${offset}`, signal),
            options.onAuthError,
          );
          snapshots.push(...page);
          if (page.length < limit) return snapshots;
        }
      },
      async list(id, signal) {
        return readJson<TestRun[]>(await get(comparisons(id), signal), options.onAuthError);
      },
      async start(id, body, key) {
        return readJson<TestRun>(await post(comparisons(id), body, key), options.onAuthError);
      },
    },
  };
}

const isDetail = (value: unknown) => value !== null && typeof value === "object";

/** Детали ответа 409 VERIFICATION_REQUIRED: статусы свойств, из-за которых нужна явная отметка. */
export function verificationDetails(error: unknown): Array<{
  property_id: string;
  status: string | null;
  check_run_id: string | null;
}> | null {
  if (!isApiError(error) || error.code !== "VERIFICATION_REQUIRED")
    return null;
  return error.details.filter(isDetail).map((detail) => ({
    property_id: String(detail.property_id ?? ""),
    status: typeof detail.status === "string" ? detail.status : null,
    check_run_id:
      typeof detail.check_run_id === "string" ? detail.check_run_id : null,
  }));
}

export function approvalErrorMessage(error: unknown): string {
  if (!isApiError(error)) return "Не удалось согласовать модель. Проверьте подключение и повторите попытку.";
  if (error.code === "STORAGE_UNAVAILABLE") return "Хранилище недоступно. Повторите попытку позже.";
  if (error.status >= 500) return "Не удалось согласовать модель. Сервер временно недоступен.";
  const { title, details } = describeApiError(error);
  return [title, ...details].join("\n");
}

export function codegenErrorMessage(error: unknown): string {
  if (!isApiError(error))
    return "Нет связи с сервером генерации. Повторите попытку.";
  if (error.status === 401 || error.code === "CSRF_INVALID") return describeApiError(error).title;
  const details = error.details.filter(isDetail).map(({ path, reason, message }) => {
    const field = Array.isArray(path) ? path.join(".") : path;
    return [field, reason ?? message].filter(Boolean).join(": ");
  });
  return [error.message, ...details.filter(Boolean)].join("\n");
}

/** Сбрасываем ключ при явном отказе. При потере ответа сервер мог уже выполнить POST. */
export function shouldResetActionKey(error: unknown): boolean {
  return isApiError(error) && error.status >= 400 && error.status < 500
    && ![401, 408, 429].includes(error.status) && error.code !== "CSRF_INVALID";
}

/** Новый ключ идемпотентности на каждое осознанное действие (контракт генератора). */
export function newActionKey(prefix: string): string {
  const random =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  return `${prefix}-${random}`.slice(0, 128);
}
