import type { CodingApi } from "./coding";
import type { ReviewApi } from "./reviews";
import type {
  AgentRunTracePage, ArtifactEntry, FileContextRef, DocumentSource, DialogueView, CheckRequest, CheckRun, Model, ModelVersion, ReadyInfo, Run, RunEvent, Session, SessionDetail, SourceRef,
} from "./types";
import type { ImageAnalysis, ImageAnalysisRecord, ImageProvenance, ImageRegion, ImageSource } from "./images";

import type { GitConnectionsApi, RepositoryApi } from "./repositories";

export interface ApiCapabilities {
  /** "demo" data comes from recorded fixtures; never a live LLM or TLC. */
  adapter: "http" | "demo";
  /** Messages reach the analyst agent. */
  agent: boolean;
  /** MessageCreate accepts question_id (addressed answer to one clarification). */
  questionId: boolean;
  /** Checks accept limits other than the defaults. */
  customLimits: boolean;
  /** Diagnostic files of a check can be listed and downloaded. */
  artifacts: boolean;
  /** Check runs of a version can be discovered from the server. */
  checkDiscovery: boolean;
  /** File upload with server-side text extraction. */
  documents: boolean;
  atomicDocumentUpload?: boolean;
  dialogue?: boolean;
  explanations?: boolean;
  fileDialogue?: boolean;
  agentTrace?: boolean;
  images?: boolean;
  repositories?: boolean;
  repositoryPlan?: boolean;
  repositoryContent?: boolean;
  sourceProvenance?: boolean;
  reviews?: boolean;
  deleteSessions?: boolean;
  sourceAttachments?: boolean;
  gitConnections?: boolean;
  coding?: boolean;
}

export type CheckVersion = Pick<ModelVersion, "id" | "model_id" | "number">;

export interface MessageBody {
  file_context?: FileContextRef;
  text?: string;
  source_id?: string;
  base_version_id?: string;
  question_id?: string;
}

/**
 * Transport-neutral client used by the UI. HttpApi talks to the FastAPI
 * backend; DemoApi serves recorded fixtures. Components never call fetch.
 */
export interface ProveryalkaApi {
  /** Identifies the source of workspace data. */
  readonly id: string;
  /** Server account owning the workspace. Local and demo clients are anonymous. */
  readonly ownerId?: string;
  readonly repositories?: RepositoryApi;
  readonly gitConnections?: GitConnectionsApi;
  /** Only when capabilities().reviews is true. */
  readonly reviews?: ReviewApi;
  /** Only when capabilities().coding is true. */
  readonly coding?: CodingApi;
  capabilities(signal?: AbortSignal): Promise<ApiCapabilities>;
  ready(signal?: AbortSignal): Promise<ReadyInfo>;

  listSessions(signal?: AbortSignal): Promise<Session[]>;
  createSession(body: { title: string }, key: string, signal?: AbortSignal): Promise<Session>;
  createSessionFromDocument?(title: string, file: File, key: string, signal?: AbortSignal): Promise<Session>;
  getSession(sessionId: string, signal?: AbortSignal): Promise<SessionDetail>;
  /** Only when capabilities().deleteSessions is true. */
  deleteSession?(sessionId: string): Promise<void>;
  sendMessage(sessionId: string, body: MessageBody, key: string, signal?: AbortSignal): Promise<Run>;

  getDialogue?(sessionId: string, signal?: AbortSignal): Promise<DialogueView>;
  retryPending?(sessionId: string, key: string, signal?: AbortSignal): Promise<Run>;
  discardPending?(sessionId: string, signal?: AbortSignal): Promise<DialogueView>;
  retryExplanation?(runId: string, key: string, signal?: AbortSignal): Promise<Run>;

  getRun(runId: string, signal?: AbortSignal): Promise<Run>;
  /** Paginated persisted public traces, newest first. Only when agentTrace is advertised. */
  listAgentRuns?(sessionId: string, before?: number | null, signal?: AbortSignal): Promise<AgentRunTracePage>;
  cancelRun(runId: string, signal?: AbortSignal): Promise<Run>;
  /** Replays events with event_id > after, then follows the live stream until the server closes it. */
  streamEvents(runId: string, after: number, signal: AbortSignal): AsyncIterable<RunEvent>;

  listModels(sessionId: string, signal?: AbortSignal): Promise<Model[]>;
  listVersions(modelId: string, signal?: AbortSignal): Promise<ModelVersion[]>;
  getVersion?(modelId: string, number: number, signal?: AbortSignal): Promise<ModelVersion>;
  createVersion?(modelId: string, body: {spec: ModelVersion["spec"]; parent_id?: string | null}, key: string, signal?: AbortSignal): Promise<ModelVersion>;
  approveVersion(modelId: string, number: number, signal?: AbortSignal): Promise<ModelVersion>;

  createCheck(modelId: string, number: number, body: CheckRequest, key: string, signal?: AbortSignal): Promise<Run>;
  getCheck(runId: string, signal?: AbortSignal): Promise<CheckRun>;
  listArtifacts(runId: string, signal?: AbortSignal): Promise<ArtifactEntry[]>;
  artifactUrl(runId: string, name: string): string;
  downloadArtifact?(runId: string, name: string, signal?: AbortSignal): Promise<Blob>;
  /** Only when capabilities().checkDiscovery is true. */
  listCheckRuns?(version: CheckVersion, signal?: AbortSignal): Promise<string[]>;
  /** Only when capabilities().documents is true. HTTP extraction errors reject with their API code. */
  uploadDocument?(sessionId: string, file: File, key: string, signal?: AbortSignal): Promise<DocumentSource>;
  uploadImage?(sessionId: string, file: File, key: string, signal?: AbortSignal): Promise<ImageSource>;
  listImages?(sessionId: string, signal?: AbortSignal): Promise<ImageSource[]>;
  getImageContentUrl?(sessionId: string, sourceId: string): string;
  analyzeImage?(sessionId: string, sourceId: string, region: ImageRegion | null, key: string, signal?: AbortSignal): Promise<ImageAnalysis>;
  listImageAnalyses?(sessionId: string, sourceId: string, signal?: AbortSignal): Promise<ImageAnalysisRecord[]>;
  useImageAnalysisInDialogue?(sessionId: string, sourceId: string, analysisId: string, key: string, signal?: AbortSignal, options?: { text?: string; questionId?: string | null; baseVersionId?: string | null }): Promise<Run>;
  getImageProvenance?(sessionId: string, ref: Pick<SourceRef, "source_id" | "start" | "end">, signal?: AbortSignal): Promise<ImageProvenance | null>;
}

export function newKey(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) return crypto.randomUUID();
  return `k_${Date.now().toString(36)}_${Math.random().toString(36).slice(2)}`;
}
