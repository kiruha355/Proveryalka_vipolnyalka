import { createContext, useContext } from "react";
import type { ApiCapabilities, ProveryalkaApi } from "../api/api";
import type { FileContextRef, ModelVersion, Property, Session, VerificationResult } from "../api/types";
import type { RequirementIndex } from "../domain/requirements";
import type { TraceRole } from "../domain/status";
import type { StepView } from "../domain/trace";
import type { CheckRunView } from "../state/types";

/** What the inspector shows and what feature views highlight. */
export type ElementRef =
  | { kind: "variable"; id: string }
  | { kind: "transition"; id: string }
  | { kind: "property"; id: string }
  | { kind: "requirement"; id: string }
  /** One value of an enum/boolean variable, e.g. a process stage status=Cancelled. */
  | { kind: "value"; variable: string; value: string | number | boolean };

export interface TraceTarget {
  checkRunId: string;
  propertyId: string;
  /** Index into the trace (0 = initial state). */
  step: number;
}

export interface WorkspaceSelection {
  /** Selected immutable model version; checks and tables always refer to it. */
  versionId: string | null;
  element: ElementRef | null;
  trace: TraceTarget | null;
}

/** A trace resolved against the version it was checked on. */
export interface TraceFocus {
  check: CheckRunView;
  result: VerificationResult;
  property: Property | undefined;
  role: TraceRole;
  steps: StepView[];
  /** Current step index (selection.trace.step, clamped). */
  step: number;
  /** Step that violates the property / reaches the target, if any. */
  focus: number | null;
}

export interface WorkspaceLocation {
  modelId?: string;
  version?: number;
  view?: string;
  check?: string;
  property?: string;
  step?: number;
}

export interface WorkspaceContextValue {
  api: ProveryalkaApi;
  capabilities: ApiCapabilities;
  session: Session;
  snapshotId?: string;
  codingSessionId?: string;
  selectCodingSession?(id: string): void;
  openCodingProject?(snapshotId: string): Promise<void>;
  openRepository?(): void;
  codingChatHost?: HTMLElement | null;
  openCodingChat?(): void;
  /** All versions of all models of the session, ordered by model then number. */
  versions: ModelVersion[];
  version: ModelVersion | null;
  /** Requirement labels/lookup for the selected version. */
  requirements: RequirementIndex | null;
  /** Check runs of the selected version, newest first. Results of other versions never appear here. */
  checks: CheckRunView[];
  /** Per-rule reports for the graph, including each originating check. */
  propertyResults?: ReadonlyMap<string, { runId: string; result: VerificationResult }>;
  trace: TraceFocus | null;
  selection: WorkspaceSelection;
  /** Applied edits for the active graph inspector. The selected version stays immutable. */
  setGraphDraft?(spec: ModelVersion["spec"] | null, formOpen?: boolean): void;
  select(element: ElementRef | null): void;
  focusTrace(target: Omit<TraceTarget, "step"> & { step?: number } | null, options?: { preservePane?: boolean }): void;
  setTraceStep(step: number): void;
  createVersion?(modelId: string, body: {spec: ModelVersion["spec"]; parent_id?: string | null}, key: string, select?: boolean): Promise<ModelVersion>;
  /** Согласует выбранную версию для создания кода; отказ сервера приходит исключением. */
  approveVersion?(): Promise<void>;
  /** The coding API has already confirmed approval of this version. */
  recordApproval?(): void;
  selectVersion(versionId: string, created?: Pick<ModelVersion, "id" | "number" | "model_id">): void;
  discussFile?(ref: FileContextRef): void;
  openGeneratedFile?(ref: FileContextRef): void;
  openView(viewId: string): void;
  openLocation(target: WorkspaceLocation): void;
}

export const WorkspaceContext = createContext<WorkspaceContextValue | null>(null);

export function useWorkspace(): WorkspaceContextValue {
  const value = useContext(WorkspaceContext);
  if (!value) throw new Error("useWorkspace() must be used inside the session workspace");
  return value;
}
