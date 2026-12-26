import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import type { ApiCapabilities, ProveryalkaApi } from "../api/api";
import { newKey } from "../api/api";
import { ApiError, isAbort, requiresSignIn } from "../api/errors";
import type {
  AgentRunTrace, CheckLimits, FileContextRef, DialogueView, ExplanationView, DocumentSource, ModelVersion, Question, Run, RunEvent, SessionDetail, VerificationResult,
} from "../api/types";
import { DEFAULT_LIMITS, isTerminal } from "../api/types";
import { useAccountResume } from "../app/AuthGate";
import { parseHistory, publicHistory, type ParsedHistory } from "../domain/dialogue";
import { loadLocal, updateLocal, type AgentRunRecord, type CheckRunRecord, type Outbox } from "./persist";
import { mergeEvents, RunTracker, type StreamStatus } from "./runTracker";
import type { AgentRunView, CheckRunView, Loadable, ModelGroup, RunFailure } from "./types";

// ---------------------------------------------------------------- reducer

interface RunsState {
  agent: Record<string, AgentRunView>;
  agentOrder: string[];
  checks: Record<string, CheckRunView>;
  checkOrder: string[];
}

type Action =
  | { type: "agent/add"; view: AgentRunView }
  | { type: "agent/snapshots"; traces: AgentRunTrace[]; older: boolean }
  | { type: "agent/events"; runId: string; events: RunEvent[] }
  | { type: "agent/stream"; runId: string; stream: StreamStatus }
  | { type: "agent/run"; run: Run }
  | { type: "agent/cancel"; runId: string; requested: boolean; error?: unknown }
  | { type: "check/add"; view: CheckRunView }
  | { type: "check/order"; versionId: string; runIds: string[] }
  | { type: "check/events"; runId: string; events: RunEvent[] }
  | { type: "check/stream"; runId: string; stream: StreamStatus }
  | { type: "check/run"; run: Run }
  | { type: "check/loading"; runId: string }
  | { type: "check/results"; runId: string; results: VerificationResult[] | null; error: unknown | null; run?: Run; startedAt?: string | null; afterEntryId?: string }
  | { type: "check/explanation"; runId: string; explanation: ExplanationView }
  | { type: "check/artifacts"; runId: string; artifacts: CheckRunView["artifacts"] }
  | { type: "check/cancel"; runId: string; requested: boolean; error?: unknown };

const INITIAL: RunsState = { agent: {}, agentOrder: [], checks: {}, checkOrder: [] };

function failureOf(events: RunEvent[]): RunFailure | null {
  const error = [...events].reverse().find((e) => e.type === "error");
  if (!error) return null;
  return { code: String(error.data.code ?? "ERROR"), message: String(error.data.message ?? "") };
}

function mergeRun(current: Run | null, incoming: Run): Run {
  return current && isTerminal(current.state) && !isTerminal(incoming.state) ? current : incoming;
}

function applyAgentEvents(view: AgentRunView, events: RunEvent[]): AgentRunView {
  const merged = mergeEvents(view.events, events);
  if (merged === view.events) return view;
  const fresh = merged.slice(view.events.length);
  let { delta, questions, proposed } = view;
  let run = view.run;
  for (const event of fresh) {
    if (event.type === "activity" && run?.state === "queued" && typeof event.data.phase === "string" && event.data.phase !== "queued") {
      run = {...run, state: "running"};
    }
    if (event.type === "message_delta" && typeof event.data.text === "string") delta += event.data.text;
    if (event.type === "clarification_requested") {
      const question = event.data as unknown as Question;
      if (!questions.some((q) => q.id === question.id)) questions = [...questions, question];
    }
    if (event.type === "model_proposed") {
      proposed = [...proposed, event.data as unknown as AgentRunView["proposed"][number]];
    }
    if (event.type === "run_finished" && run && typeof event.data.state === "string") {
      run = { ...run, state: event.data.state as Run["state"] };
    }
  }
  return { ...view, events: merged, delta, questions, proposed, run, failure: failureOf(merged) ?? view.failure };
}

function reducer(state: RunsState, action: Action): RunsState {
  switch (action.type) {
    case "agent/add":
      if (state.agent[action.view.runId]) return state;
      return { ...state, agent: { ...state.agent, [action.view.runId]: action.view }, agentOrder: [...state.agentOrder, action.view.runId] };
    case "agent/snapshots": {
      const agent = {...state.agent};
      const incoming = [...action.traces].reverse();
      for (const trace of incoming) {
        const runId = trace.run.run_id;
        const existing = agent[runId] ?? agentView({runId, text: "", questionId: null, startedAt: trace.created_at ?? ""}, trace.run.session_id);
        // An older HTTP snapshot must not undo a terminal SSE event.
        const run = mergeRun(existing.run, trace.run);
        agent[runId] = applyAgentEvents({...existing, trace, run,
          stream: isTerminal(run.state) ? {kind: "closed"} : existing.stream,
          failure: run.error_code ? existing.failure ?? {code: run.error_code, message: ""} : existing.failure}, trace.events);
      }
      const newIds = incoming.map(trace => trace.run.run_id).filter(id => !state.agentOrder.includes(id));
      return {...state, agent, agentOrder: action.older ? [...newIds, ...state.agentOrder] : [...state.agentOrder, ...newIds]};
    }
    case "agent/events": {
      const view = state.agent[action.runId];
      if (!view) return state;
      const next = applyAgentEvents(view, action.events);
      return next === view ? state : { ...state, agent: { ...state.agent, [action.runId]: next } };
    }
    case "agent/stream": {
      const view = state.agent[action.runId];
      return view ? { ...state, agent: { ...state.agent, [action.runId]: { ...view, stream: action.stream } } } : state;
    }
    case "agent/run": {
      const view = state.agent[action.run.run_id];
      if (!view) return state;
      const run = mergeRun(view.run, action.run);
      const failure = run.error_code ? (view.failure ?? { code: run.error_code, message: "" }) : view.failure;
      return { ...state, agent: { ...state.agent, [action.run.run_id]: { ...view, run, failure } } };
    }
    case "agent/cancel": {
      const view = state.agent[action.runId];
      // The run ended while the cancel request was in flight: its failure no longer matters.
      if (view?.run && isTerminal(view.run.state)) return state;
      return view ? { ...state, agent: { ...state.agent, [action.runId]: { ...view, cancelRequested: action.requested, cancelError: action.error } } } : state;
    }
    case "check/add":
      if (state.checks[action.view.runId]) return state;
      return { ...state, checks: { ...state.checks, [action.view.runId]: action.view }, checkOrder: [...state.checkOrder, action.view.runId] };
    case "check/order": {
      // The server lists runs in creation order. Keep any local runs started
      // after that snapshot at the end, preserving other versions' slots.
      const versionRuns = new Set(action.runIds);
      for (const id of state.checkOrder) {
        if (state.checks[id]?.versionId === action.versionId) versionRuns.add(id);
      }
      const ordered = [...versionRuns];
      let index = 0;
      const checkOrder = state.checkOrder.map(id => versionRuns.has(id) ? ordered[index++]! : id);
      return checkOrder.every((id, index) => id === state.checkOrder[index]) ? state : { ...state, checkOrder };
    }
    case "check/events": {
      const view = state.checks[action.runId];
      if (!view) return state;
      const failure = failureOf(action.events);
      const startedAt = action.events.find(event => event.type === "check_started")?.created_at ?? view.startedAt;
      const final = action.events.find((event) => event.type === "run_finished");
      const run = view.run && final && typeof final.data.state === "string"
        ? { ...view.run, state: final.data.state as Run["state"] }
        : view.run;
      return { ...state, checks: { ...state.checks, [action.runId]: { ...view, run, startedAt, failure: failure ?? view.failure } } };
    }
    case "check/stream": {
      const view = state.checks[action.runId];
      return view ? { ...state, checks: { ...state.checks, [action.runId]: { ...view, stream: action.stream } } } : state;
    }
    case "check/run": {
      const view = state.checks[action.run.run_id];
      if (!view) return state;
      const run = mergeRun(view.run, action.run);
      const failure = run.error_code && !view.failure ? { code: run.error_code, message: "" } : view.failure;
      return { ...state, checks: { ...state.checks, [action.run.run_id]: { ...view, run, failure } } };
    }
    case "check/loading": {
      const view = state.checks[action.runId];
      return view ? { ...state, checks: { ...state.checks, [action.runId]: { ...view, resultsLoading: true, resultsError: null } } } : state;
    }
    case "check/results": {
      const view = state.checks[action.runId];
      if (!view) return state;
      const run = action.run ? mergeRun(view.run, action.run) : view.run;
      const next: CheckRunView = {
        ...view,
        versionId: action.run?.version_id ?? view.versionId,
        startedAt: action.startedAt ?? view.startedAt,
        results: action.results ?? view.results,
        resultsLoading: false,
        resultsError: action.error,
        run,
        afterEntryId: action.afterEntryId ?? view.afterEntryId,
      };
      if (run?.error_code && !next.failure) next.failure = { code: run.error_code, message: "" };
      return { ...state, checks: { ...state.checks, [action.runId]: next } };
    }
    case "check/explanation": {
      const view = state.checks[action.runId];
      const current = view?.explanation;
      // The report may already be ready when the last stream event is lost.
      if (action.explanation.error_code === "CONNECTION_LOST"
        && (current?.run_id !== action.explanation.run_id || !["queued", "running"].includes(current.state))) return state;
      return view ? {...state, checks: {...state.checks, [action.runId]: {...view, explanation: action.explanation}}} : state;
    }
    case "check/artifacts": {
      const view = state.checks[action.runId];
      return view ? { ...state, checks: { ...state.checks, [action.runId]: { ...view, artifacts: action.artifacts } } } : state;
    }
    case "check/cancel": {
      const view = state.checks[action.runId];
      return view ? { ...state, checks: { ...state.checks, [action.runId]: { ...view, cancelRequested: action.requested, cancelError: action.error ?? null } } } : state;
    }
  }
}

function agentView(record: AgentRunRecord, sessionId: string): AgentRunView {
  const known = record.state && isTerminal(record.state as Run["state"]);
  return {
    runId: record.runId, text: record.text, questionId: record.questionId, startedAt: record.startedAt,
    run: known
      ? { run_id: record.runId, session_id: sessionId, state: record.state as Run["state"], version_id: null, error_code: record.errorCode ?? null }
      : null, events: [], stream: { kind: "connecting" }, delta: "", questions: [], proposed: [],
    failure: record.errorCode ? { code: record.errorCode, message: "" } : null, cancelRequested: false,
  };
}

function checkView(record: Pick<CheckRunView, "runId" | "versionId" | "startedAt">): CheckRunView {
  return {
    ...record, run: null, results: null, resultsLoading: false, resultsError: null, stream: { kind: "connecting" }, failure: null,
    artifacts: { data: null, error: null, loading: false }, cancelRequested: false, cancelError: null,
  };
}

// ---------------------------------------------------------------- hook

export interface SendState {
  sending: boolean;
  /** An unsent message kept with its idempotency key for a safe retry. */
  outbox: Outbox | null;
  error: unknown | null;
}

export interface CheckStartState {
  starting: boolean;
  failure?: { versionId: string; error: unknown; retryable: boolean };
}

export interface UploadState {
  uploading: string | null;
  error: unknown | null;
  retry: (() => void) | null;
  documents: DocumentSource[];
  selectedId?: string | null;
}

export interface SessionWorkspace {
  detail: Loadable<SessionDetail>;
  dialogue: DialogueView | null;
  discardPending(): Promise<void>;
  analyzeDocument(document: DocumentSource, baseVersionId?: string): Promise<boolean>;
  registerAgentRun(run: Run, text: string): void;
  useImageAnalysis(sourceId: string, analysisId: string, label: string, options?: { text?: string; questionId?: string | null; baseVersionId?: string | null; draftRevision?: number }): Promise<boolean>;
  retryExplanation(runId: string): Promise<void>;
  history: ParsedHistory | null;
  models: Loadable<ModelGroup[]>;
  versions: ModelVersion[];
  agentRuns: AgentRunView[];
  agentTraceHistory: {loading: boolean; error: unknown | null; nextCursor: number | null};
  loadOlderAgentRuns(): void;
  reloadAgentRuns(): void;
  activeAgentRun: AgentRunView | null;
  /** Latest finished agent run, for the failure/cancel line under the pending message. */
  lastAgentRun: AgentRunView | null;
  checks: CheckRunView[];
  checkLists: Record<string, Loadable<string[]>>;
  discoverChecks(version: ModelVersion): Promise<void>;
  send: SendState;
  sendMessage(text: string, questionId: string | null, fileContext?: FileContextRef | null, draftRevision?: number, baseVersionId?: string, sourceId?: string): Promise<boolean>;
  retryOutbox(): Promise<boolean>;
  discardOutbox(): void;
  retryPending(): Promise<boolean>;
  cancelAgent(): Promise<void>;
  checkStart: CheckStartState;
  startCheck(version: ModelVersion, propertyIds: string[] | null, limits: CheckLimits): Promise<string | null>;
  cancelCheck(runId: string): Promise<void>;
  fetchCheck(runId: string): void;
  ensureCheck(runId: string): void;
  reconnect(runId: string): void;
  /** Отказ сервера приходит исключением. */
  approve(version: ModelVersion): Promise<void>;
  recordApproval(version: ModelVersion): void;
  watchApproval(version: ModelVersion | null): (() => void) | undefined;
  reloadDetail(): void;
  reloadModels(): Promise<void>;
  loadArtifacts(runId: string): void;
  upload: UploadState;
  selectDocument(id: string | null): void;
  uploadDocument(file: File): Promise<DocumentSource | null>;
}

export interface SessionWorkspaceOptions {
  api: ProveryalkaApi;
  capabilities: ApiCapabilities;
  sessionId: string;
  onModelProposed?: (proposal: { model_id: string; version_id: string; number: number }) => void;
}

export function useSessionWorkspace({ api, capabilities, sessionId, onModelProposed }: SessionWorkspaceOptions): SessionWorkspace {
  const [runs, dispatch] = useReducer(reducer, INITIAL);
  const runsRef = useRef(runs);
  runsRef.current = runs;
  const [detail, setDetail] = useState<Loadable<SessionDetail>>({ data: null, error: null, loading: true });
  const [dialogue, setDialogue] = useState<DialogueView | null>(null);
  const [agentTraceHistory, setAgentTraceHistory] = useState({loading: false, error: null as unknown | null, nextCursor: null as number | null});
  const [models, setModels] = useState<Loadable<ModelGroup[]>>({ data: null, error: null, loading: true });
  const [send, setSend] = useState<SendState>(() => ({ sending: false, outbox: loadLocal(api, sessionId).outbox, error: null }));
  const [checkStart, setCheckStart] = useState<CheckStartState>({ starting: false });
  const [checkLists, setCheckLists] = useState<SessionWorkspace["checkLists"]>({});
  const [upload, setUpload] = useState<UploadState>(() => ({
    uploading: null, error: null, retry: null, documents: [], selectedId: loadLocal(api, sessionId).draftDocumentId,
  }));
  const selectDocument = useCallback((id: string | null) => {
    updateLocal(api, sessionId, local => ({ ...local, draftDocumentId: id }));
    setUpload(previous => ({ ...previous, selectedId: id }));
  }, [api, sessionId]);

  const root = useRef<AbortController>(new AbortController());
  const trackers = useRef(new Map<string, RunTracker>());
  const knownChecksRef = useRef(new Set<string>());
  const checkListSeq = useRef(new Map<string, number>());
  const sendingRef = useRef(false);
  const startingRef = useRef(false);
  const checkRetryKeys = useRef(new Map<string, string>());
  const uploadingRef = useRef(false);
  const explainingRef = useRef(new Set<string>());
  const detailSeq = useRef(0);
  const modelsSeq = useRef(0);
  const agentTraceSeq = useRef(0);
  const proposedRef = useRef(onModelProposed);
  proposedRef.current = onModelProposed;
  const addCheckRef = useRef<(record: Parameters<typeof checkView>[0]) => void>(() => undefined);
  const trackRef = useRef<(kind: "agent" | "check", runId: string) => void>(() => undefined);

  // ---- loading

  const loadAgentRunPage = useCallback((before: number | null, older: boolean) => {
    if (!capabilities.agentTrace || !api.listAgentRuns) return;
    const seq = ++agentTraceSeq.current;
    const signal = root.current.signal;
    setAgentTraceHistory(value => ({...value, loading: true, error: null}));
    api.listAgentRuns(sessionId, before, signal).then(page => {
      if (signal.aborted || seq !== agentTraceSeq.current) return;
      dispatch({type: "agent/snapshots", traces: page.runs, older});
      setAgentTraceHistory({loading: false, error: null, nextCursor: page.next_cursor});
    }, error => {
      if (!isAbort(error) && !signal.aborted && seq === agentTraceSeq.current) setAgentTraceHistory(value => ({...value, loading: false, error}));
    });
  }, [api, capabilities.agentTrace, sessionId]);
  const reloadAgentRuns = useCallback(() => loadAgentRunPage(null, false), [loadAgentRunPage]);
  const loadOlderAgentRuns = useCallback(() => {
    if (!agentTraceHistory.loading && agentTraceHistory.nextCursor !== null) loadAgentRunPage(agentTraceHistory.nextCursor, true);
  }, [agentTraceHistory.loading, agentTraceHistory.nextCursor, loadAgentRunPage]);

  const reloadDetail = useCallback(() => {
    const seq = ++detailSeq.current;
    setDetail((d) => ({ ...d, loading: true }));
    const signal = root.current.signal;
    Promise.all([api.getSession(sessionId, signal), capabilities.dialogue && api.getDialogue ? api.getDialogue(sessionId, signal) : Promise.resolve(null)]).then(
      ([data, publicView]) => {
        if (signal.aborted || seq !== detailSeq.current) return;
        setDetail({ data, error: null, loading: false }); setDialogue(publicView);
        setUpload(u => ({...u, documents: (data.documents ?? []).map(d => ({id: d.source_id, session_id: sessionId,
          filename: d.filename, media_type: d.media_type, size: d.size_bytes, status: "extracted" as const,
          text: data.sources.find(source => source.id === d.source_id)?.text ?? null, error: null, skipped: d.skipped}))}));
      },
      (error: unknown) => { if (!isAbort(error) && seq === detailSeq.current) setDetail((d) => ({ data: d.data, error, loading: false })); },
    );
  }, [api, sessionId, capabilities.dialogue]);

  const loadCheckList = useCallback(async (version: ModelVersion) => {
    if (!capabilities.checkDiscovery || !api.listCheckRuns) return;
    const signal = root.current.signal;
    const id = version.id;
    const sequence = (checkListSeq.current.get(id) ?? 0) + 1;
    checkListSeq.current.set(id, sequence);
    const current = () => !signal.aborted && checkListSeq.current.get(id) === sequence;
    setCheckLists((lists) => ({ ...lists, [id]: { data: lists[id]?.data ?? null, error: null, loading: true } }));
    try {
      const ids = await api.listCheckRuns(version, signal);
      return { id, ids, current };
    } catch (error) {
      if (!isAbort(error) && current()) {
        setCheckLists((lists) => ({ ...lists, [id]: { data: lists[id]?.data ?? null, error, loading: false } }));
      }
    }
  }, [api, capabilities.checkDiscovery]);

  const discoverChecks = useCallback(async (...versions: ModelVersion[]) => {
    // Start the reads together but insert history in version order, independent of network timing.
    for (const request of versions.map(loadCheckList)) {
      const result = await request;
      if (!result?.current()) continue;
      const { id, ids } = result;
      for (const runId of ids) addCheckRef.current({ runId, versionId: id, startedAt: null });
      if (ids.length) dispatch({ type: "check/order", versionId: id, runIds: ids });
      setCheckLists((lists) => ({ ...lists, [id]: { data: ids, error: null, loading: false } }));
    }
  }, [loadCheckList]);

  const loadModels = useCallback((resuming?: SessionWorkspace["checkLists"]) => {
    const seq = ++modelsSeq.current;
    setModels((m) => ({ ...m, loading: true }));
    const signal = root.current.signal;
    return (async () => {
      const list = await api.listModels(sessionId, signal);
      const groups = await Promise.all(list.map(async (model) => ({ model, versions: await api.listVersions(model.id, signal) })));
      return groups;
    })().then(
      (groups) => {
        if (signal.aborted || seq !== modelsSeq.current) return;
        setModels({ data: groups, error: null, loading: false });
        const versions = groups.flatMap(group => group.versions).filter(v => !resuming?.[v.id]?.loading);
        // Leave connections available for chat and the active event stream.
        void (async () => {
          for (let i = 0; i < versions.length; i += 3) {
            if (signal.aborted || seq !== modelsSeq.current) return;
            await discoverChecks(...versions.slice(i, i + 3));
          }
        })();
      },
      (error: unknown) => { if (!isAbort(error) && seq === modelsSeq.current) setModels((m) => ({ data: m.data, error, loading: false })); },
    );
  }, [api, sessionId, discoverChecks]);
  const reloadModels = useCallback(() => loadModels(), [loadModels]);
  const versions = useMemo(() => (models.data ?? []).flatMap((g) => g.versions), [models.data]);

  // ---- run tracking

  const checkRequestSeq = useRef(new Map<string, number>());
  const fetchCheckRef = useRef<(id: string) => void>(() => undefined);
  const followExplanation = useCallback((checkId: string, explanation?: ExplanationView) => {
    if (!explanation) return;
    const id = explanation.run_id;
    const active = ["queued", "running"].includes(explanation.state);
    const existing = id ? trackers.current.get(id) : undefined;
    const lost = () => dispatch({type: "check/explanation", runId: checkId,
      explanation: {...explanation, error_code: "CONNECTION_LOST"}});
    // A stale read after run_finished cannot restart the stream. Allow a manual refresh.
    if (active && existing?.done) return lost();
    dispatch({type: "check/explanation", runId: checkId, explanation});
    if (!active || !id || root.current.signal.aborted) return;
    if (existing) return existing.reconnect();
    const tracker = new RunTracker({api, runId: id,
      onStatus: status => { if (status.kind === "lost") lost(); },
      onEvent: event => { if (event.type === "run_finished" || event.type === "explanation_ready") fetchCheckRef.current(checkId); },
    });
    trackers.current.set(id, tracker); tracker.start();
  }, [api]);

  const loadArtifacts = useCallback((runId: string) => {
    if (!capabilities.artifacts) return;
    dispatch({ type: "check/artifacts", runId, artifacts: { data: null, error: null, loading: true } });
    api.listArtifacts(runId, root.current.signal).then(
      (data) => dispatch({ type: "check/artifacts", runId, artifacts: { data, error: null, loading: false } }),
      (error: unknown) => { if (!isAbort(error)) dispatch({ type: "check/artifacts", runId, artifacts: { data: null, error, loading: false } }); },
    );
  }, [api, capabilities.artifacts]);

  const fetchCheck = useCallback((runId: string) => {
    const sequence = (checkRequestSeq.current.get(runId) ?? 0) + 1;
    checkRequestSeq.current.set(runId, sequence);
    const signal = root.current.signal;
    dispatch({ type: "check/loading", runId });
    api.getCheck(runId, signal)
      .then((check) => {
        if (signal.aborted || checkRequestSeq.current.get(runId) !== sequence) return;
        if (check.run.session_id !== sessionId || check.run.run_id !== runId) {
          throw new Error("Отчёт относится к другой сессии или проверке.");
        }
        if (!check.run.version_id) throw new Error("Сервер вернул проверку без версии модели.");
        dispatch({ type: "check/results", runId, results: check.results, error: null, run: check.run,
          startedAt: check.started_at, afterEntryId: check.after_entry_id });
        followExplanation(runId, check.explanation);
        if (!isTerminal(check.run.state)) trackRef.current("check", runId);
        else dispatch({ type: "check/stream", runId, stream: { kind: "closed" } });
      })
      .catch((error: unknown) => {
        if (isAbort(error) || signal.aborted || checkRequestSeq.current.get(runId) !== sequence) return;
        dispatch({ type: "check/results", runId, results: null, error });
      });
  }, [api, followExplanation, sessionId]);
  fetchCheckRef.current = fetchCheck;

  const refreshRun = useCallback(async (runId: string, kind: "agent" | "check") => {
    try {
      const run = await api.getRun(runId, root.current.signal);
      dispatch({ type: kind === "agent" ? "agent/run" : "check/run", run });
      return run;
    } catch {
      return null;
    }
  }, [api]);

  const persistAgentOutcome = useCallback((runId: string, run: Run | null) => {
    if (!run) return;
    updateLocal(api, sessionId, (local) => ({
      ...local,
      agentRuns: local.agentRuns.map((r) => (r.runId === runId ? { ...r, state: run.state, errorCode: run.error_code } : r)),
    }));
  }, [api, sessionId]);

  const track = useCallback((kind: "agent" | "check", runId: string) => {
    if (trackers.current.has(runId) || root.current.signal.aborted) return;
    const tracker = new RunTracker({
      api,
      runId,
      onStatus: (stream) => dispatch({ type: kind === "agent" ? "agent/stream" : "check/stream", runId, stream }),
      onEvent: (event) => {
        if (kind === "agent") {
          dispatch({ type: "agent/events", runId, events: [event] });
          if (event.type === "model_proposed") {
            reloadModels();
            proposedRef.current?.(event.data as { model_id: string; version_id: string; number: number });
          }
          if (event.type === "run_finished") {
            void refreshRun(runId, "agent").then((run) => persistAgentOutcome(runId, run));
            reloadDetail();
            reloadModels();
            reloadAgentRuns();
          }
        } else {
          dispatch({ type: "check/events", runId, events: [event] });
          if (event.type === "check_finished") fetchCheck(runId);
          if (event.type === "run_finished") {
            fetchCheck(runId);
            void refreshRun(runId, "check");
          }
        }
      },
    });
    trackers.current.set(runId, tracker);
    tracker.start();
  }, [api, fetchCheck, persistAgentOutcome, refreshRun, reloadDetail, reloadModels, reloadAgentRuns]);
  trackRef.current = track;

  const addCheck = useCallback((record: Parameters<typeof checkView>[0]) => {
    if (knownChecksRef.current.has(record.runId) || runsRef.current.checks[record.runId]) return;
    knownChecksRef.current.add(record.runId);
    dispatch({ type: "check/add", view: checkView(record) });
    fetchCheck(record.runId);
  }, [fetchCheck]);
  addCheckRef.current = addCheck;

  const ensureCheck = useCallback((runId: string) => {
    addCheck({ runId, versionId: null, startedAt: null });
  }, [addCheck]);

  // ---- mount / unmount

  useEffect(() => {
    root.current = new AbortController();
    const map = trackers.current;
    reloadDetail();
    reloadModels();
    reloadAgentRuns();
    const local = loadLocal(api, sessionId);
    const latest = local.agentRuns[local.agentRuns.length - 1];
    if (latest) {
      dispatch({ type: "agent/add", view: agentView(latest, sessionId) });
      if (!latest.state || !isTerminal(latest.state as Run["state"])) {
        void refreshRun(latest.runId, "agent").then((run) => {
          if (root.current.signal.aborted) return;
          if (!run) {
            dispatch({ type: "agent/stream", runId: latest.runId, stream: { kind: "lost", error: new ApiError("network", "Состояние запуска неизвестно") } });
          } else if (!isTerminal(run.state)) {
            track("agent", latest.runId);
          } else {
            dispatch({ type: "agent/stream", runId: latest.runId, stream: { kind: "closed" } });
            persistAgentOutcome(latest.runId, run);
          }
        });
      } else {
        dispatch({ type: "agent/stream", runId: latest.runId, stream: { kind: "closed" } });
      }
    }
    for (const record of local.checkRuns) addCheck(record);
    return () => {
      root.current.abort();
      for (const tracker of map.values()) tracker.stop();
      map.clear();
      knownChecksRef.current.clear();
    };
    // Mount-only: the owning component is keyed by session id.
  }, []);

  // Reads already in progress continue with the same account in HttpApi.
  useAccountResume(() => {
    if (!detail.loading) reloadDetail();
    if (!models.loading) void loadModels(checkLists);
    if (!agentTraceHistory.loading) reloadAgentRuns();
  });

  useEffect(() => {
    for (const view of Object.values(runs.agent)) {
      if (view.trace && view.run && !isTerminal(view.run.state)) track("agent", view.runId);
    }
  }, [runs.agent, track]);

  useEffect(() => {
    const pending = dialogue?.pending;
    if (!pending?.run_id || !pending.run_state || isTerminal(pending.run_state) || runsRef.current.agent[pending.run_id]) return;
    const record = {runId: pending.run_id, text: pending.text, questionId: pending.question_id, startedAt: ""};
    dispatch({type: "agent/add", view: {...agentView(record, sessionId), run: {run_id: pending.run_id,
      session_id: sessionId, state: pending.run_state, version_id: null, error_code: null}}});
    track("agent", pending.run_id);
  }, [dialogue, sessionId, track]);

  // ---- sending

  const registerAgentRun = useCallback((run: Run, text: string, questionId: string | null = null, clearOutbox = false) => {
    if (root.current.signal.aborted) return;
    // Applying a review again can replay the original queued acknowledgement.
    // Open its saved proposal without restarting the completed stream.
    const known = runsRef.current.agent[run.run_id];
    if (!clearOutbox && known?.run?.state === "completed") {
      const proposal = known.proposed.at(-1);
      if (proposal) {
        if (!versions.some(v => v.id === proposal.version_id)) void reloadModels();
        return proposedRef.current?.(proposal);
      }
    }
    const record: AgentRunRecord = { runId: run.run_id, text, questionId, startedAt: new Date().toISOString() };
    updateLocal(api, sessionId, (local) => ({
      ...local,
      outbox: clearOutbox ? null : local.outbox,
      agentRuns: local.agentRuns.some(r => r.runId === run.run_id) ? local.agentRuns : [...local.agentRuns, record],
    }));
    dispatch({ type: "agent/add", view: { ...agentView(record, sessionId), run } });
    if (isTerminal(run.state)) void refreshRun(run.run_id, "agent");
    track("agent", run.run_id);
  }, [api, refreshRun, reloadModels, sessionId, track, versions]);

  const dispatchSend = useCallback(async (outbox: Outbox): Promise<boolean> => {
    if (sendingRef.current) return false;
    sendingRef.current = true;
    updateLocal(api, sessionId, (local) => ({ ...local, outbox }));
    setSend({ sending: true, outbox, error: null });
    try {
      const signal = root.current.signal;
      let run: Run;
      if (outbox.imageAnalysis) {
        if (!api.useImageAnalysisInDialogue) throw new ApiError("unsupported", "Сервер не поддерживает разбор изображений в диалоге.");
        const { sourceId, analysisId, withText } = outbox.imageAnalysis;
        run = withText || outbox.baseVersionId
          ? await api.useImageAnalysisInDialogue(sessionId, sourceId, analysisId, outbox.key, signal, {
              text: withText ? outbox.text : undefined,
              questionId: outbox.questionId,
              baseVersionId: outbox.baseVersionId ?? null,
            })
          : await api.useImageAnalysisInDialogue(sessionId, sourceId, analysisId, outbox.key, signal);
      } else {
        const body = outbox.fileContext
          ? {text: outbox.text, file_context: {generation_id:outbox.fileContext.generation_id, version_id:outbox.fileContext.version_id, path:outbox.fileContext.path, sha256:outbox.fileContext.sha256}}
          : outbox.sourceId && outbox.sourceOnly
            ? {source_id: outbox.sourceId, ...(outbox.baseVersionId ? { base_version_id: outbox.baseVersionId } : {})}
            : {
                text: outbox.text,
                ...(outbox.sourceId ? { source_id: outbox.sourceId } : {}),
                ...(outbox.questionId ? { question_id: outbox.questionId } : {}),
                ...(outbox.baseVersionId ? { base_version_id: outbox.baseVersionId } : {}),
              };
        run = outbox.pendingRetry && api.retryPending
          ? await api.retryPending(sessionId, outbox.key, signal)
          : await api.sendMessage(sessionId, body, outbox.key, signal);
      }
      if (root.current.signal.aborted) return false;
      registerAgentRun(run, outbox.text, outbox.questionId, true);
      // Move the accepted attachment from the draft to its pending message immediately.
      if (outbox.sourceId || outbox.imageAnalysis) reloadDetail();
      setSend({ sending: false, outbox: null, error: null });
      return true;
    } catch (error) {
      if (isAbort(error)) return false;
      const keep = error instanceof ApiError && (error.retryable || requiresSignIn(error));
      const kept = keep ? { ...outbox, autoSend: false } : null;
      updateLocal(api, sessionId, (local) => ({ ...local, outbox: kept }));
      setSend({ sending: false, outbox: kept, error });
      return false;
    } finally {
      sendingRef.current = false;
    }
  }, [api, registerAgentRun, reloadDetail, sessionId]);

  const sendMessage = useCallback((text: string, questionId: string | null, fileContext: FileContextRef | null = null, draftRevision?: number, baseVersionId?: string, sourceId?: string) => {
    const current = send.outbox;
    if (current && (current.text !== text || current.questionId !== questionId || JSON.stringify(current.fileContext ?? null) !== JSON.stringify(fileContext)
      || current.baseVersionId !== baseVersionId || (current.sourceId ?? undefined) !== sourceId || Boolean(current.sourceOnly))) return Promise.resolve(false);
    // Same text and target as the unsent message: reuse its key so a lost response cannot duplicate the run.
    const outbox = current && current.text === text && current.questionId === questionId && (current.sourceId ?? undefined) === sourceId
      ? current
      : { text, questionId, fileContext, draftRevision, baseVersionId, sourceId, key: newKey() };
    return dispatchSend(outbox);
  }, [dispatchSend, send.outbox]);

  const retryOutbox = useCallback(() => (send.outbox ? dispatchSend(send.outbox) : Promise.resolve(false)), [dispatchSend, send.outbox]);

  const discardOutbox = useCallback(() => {
    updateLocal(api, sessionId, (local) => ({ ...local, outbox: null }));
    setSend({ sending: false, outbox: null, error: null });
    // The server may have accepted the command before its response was lost.
    reloadDetail();
    reloadAgentRuns();
    void reloadModels();
  }, [api, sessionId, reloadDetail, reloadAgentRuns, reloadModels]);

  // Message composed before the session existed (new chat): send it once.
  // Deferred so a StrictMode mount/unmount/mount cycle schedules one request.
  useEffect(() => {
    const timer = setTimeout(() => {
      const local = loadLocal(api, sessionId);
      if (local.outbox?.autoSend) void dispatchSend(local.outbox);
    }, 0);
    return () => clearTimeout(timer);
  }, []);

  const history = useMemo(() => detail.data ? (capabilities.dialogue ? (dialogue ? publicHistory(dialogue, detail.data) : null) : parseHistory(detail.data.messages)) : null, [detail.data, dialogue, capabilities.dialogue]);

  const retryPending = useCallback(() => {
    const pending = history?.pending;
    if (!pending || send.outbox) return Promise.resolve(false);
    // The server resumes an unfinished turn only for the same text and a new key.
    return dispatchSend({ text: pending.text, questionId: pending.questionId, key: newKey(), pendingRetry: capabilities.dialogue });
  }, [dispatchSend, history?.pending, capabilities.dialogue, send.outbox]);

  const discardPending = useCallback(async () => {
    if (!api.discardPending) return;
    try { setDialogue(await api.discardPending(sessionId, root.current.signal)); reloadDetail(); }
    catch (error) { if (!isAbort(error)) setSend(s => ({...s, error})); }
  }, [api, sessionId, reloadDetail]);
  const analyzeDocument = useCallback((document: DocumentSource, baseVersionId?: string) =>
    dispatchSend({text: document.text ?? document.filename,
      questionId: null, sourceId: document.id, sourceOnly: true, baseVersionId, key: newKey()}), [dispatchSend]);
  const useImageAnalysis = useCallback((
    sourceId: string,
    analysisId: string,
    label: string,
    options?: { text?: string; questionId?: string | null; baseVersionId?: string | null; draftRevision?: number },
  ) => {
    if (!api.useImageAnalysisInDialogue || send.outbox) return Promise.resolve(false);
    const text = options?.text?.trim() ?? "";
    return dispatchSend({
      text: text || label,
      questionId: text ? (options?.questionId ?? null) : null,
      baseVersionId: options?.baseVersionId ?? undefined,
      draftRevision: text ? options?.draftRevision : undefined,
      imageAnalysis: { sourceId, analysisId, withText: Boolean(text) },
      key: newKey(),
    });
  }, [api, dispatchSend, send.outbox]);
  // Both POSTs can be committed before their response is lost. Only an
  // unresolved request with the same target and body reuses its key.
  const submitCheckCommand = useCallback(async (scope: string, send: (key: string) => Promise<Run>) => {
    const keys = checkRetryKeys.current;
    const key = keys.get(scope) ?? newKey();
    keys.delete(scope);
    try {
      return await send(key);
    } catch (error) {
      if (error instanceof ApiError && (error.retryable || requiresSignIn(error))) keys.set(scope, key);
      throw error;
    }
  }, []);

  const retryExplanation = useCallback(async (runId: string) => {
    if (!api.retryExplanation || explainingRef.current.has(runId)) return;
    explainingRef.current.add(runId);
    try {
      const run = await submitCheckCommand(`explain:${runId}`, key => api.retryExplanation!(runId, key, root.current.signal));
      // Replaying the same POST returns the original queued acknowledgement.
      if (trackers.current.get(run.run_id)?.done) return fetchCheck(runId);
      followExplanation(runId, {state: "queued", run_id: run.run_id, error_code: null, narrative: null});
    } catch (error) {
      if (error instanceof ApiError && error.status === 409
        && (error.code === "EXPLANATION_ACTIVE" || error.code === "EXPLANATION_READY")) {
        fetchCheck(runId);
      } else if (!isAbort(error)) {
        dispatch({type: "check/explanation", runId, explanation: {state: "failed", run_id: null,
          error_code: error instanceof ApiError ? error.code ?? error.message : String(error), narrative: null}});
      }
    } finally { explainingRef.current.delete(runId); }
  }, [api, fetchCheck, followExplanation, submitCheckCommand]);

  const agentRuns = runs.agentOrder.map((id) => runs.agent[id]).filter((v): v is AgentRunView => Boolean(v)).sort((a, b) => {
    const left = a.trace?.created_at ?? a.startedAt;
    const right = b.trace?.created_at ?? b.startedAt;
    return left && right ? left.localeCompare(right) : 0;
  });
  const activeAgentRun = [...agentRuns].reverse().find((v) => !v.run || !isTerminal(v.run.state)) ?? null;
  const lastAgentRun = agentRuns[agentRuns.length - 1] ?? null;

  const cancelAgent = useCallback(async () => {
    const view = activeAgentRun;
    if (!view) return;
    dispatch({ type: "agent/cancel", runId: view.runId, requested: true });
    try {
      const run = await api.cancelRun(view.runId, root.current.signal);
      dispatch({ type: "agent/run", run });
    } catch (error) {
      if (!isAbort(error)) {
        dispatch({ type: "agent/cancel", runId: view.runId, requested: false, error });
      }
    }
  }, [activeAgentRun, api]);

  // ---- checks

  const startCheck = useCallback(async (version: ModelVersion, propertyIds: string[] | null, limits: CheckLimits) => {
    if (startingRef.current) return null;
    startingRef.current = true;
    const custom = limits.timeout_seconds !== DEFAULT_LIMITS.timeout_seconds || limits.max_states !== DEFAULT_LIMITS.max_states || limits.max_depth !== DEFAULT_LIMITS.max_depth;
    const body = { property_ids: propertyIds, ...(custom ? { limits } : {}), ...(capabilities.explanations ? {explain: true} : {}) };
    const scope = JSON.stringify([version.id, body]);
    setCheckStart({ starting: true });
    try {
      const signal = root.current.signal;
      const run = await submitCheckCommand(scope, key => api.createCheck(version.model_id, version.number, body, key, signal));
      if (signal.aborted) return null;
      const record: CheckRunRecord = {
        runId: run.run_id, versionId: version.id, modelId: version.model_id, number: version.number,
        propertyIds, startedAt: new Date().toISOString(),
      };
      updateLocal(api, sessionId, (local) => ({
        ...local, checkRuns: local.checkRuns.some((r) => r.runId === run.run_id) ? local.checkRuns : [...local.checkRuns, record],
      }));
      knownChecksRef.current.add(run.run_id);
      dispatch({ type: "check/add", view: { ...checkView(record), run, results: [] } });
      // History can finish loading before a POST replay. A completed check
      // can still emit explanation_queued before its final stream event.
      const known = runsRef.current.checks[run.run_id];
      if (!known?.run || !isTerminal(known.run.state)
        || (body.explain && known.run.state === "completed" && !known.explanation?.run_id)) {
        track("check", run.run_id);
      }
      setCheckStart({ starting: false });
      return run.run_id;
    } catch (error) {
      if (isAbort(error)) return null;
      setCheckStart({ starting: false, failure: { versionId: version.id, error, retryable: checkRetryKeys.current.has(scope) } });
      return null;
    } finally {
      startingRef.current = false;
    }
  }, [api, sessionId, track, capabilities.explanations, submitCheckCommand]);

  const cancelCheck = useCallback(async (runId: string) => {
    dispatch({ type: "check/cancel", runId, requested: true });
    try {
      const run = await api.cancelRun(runId, root.current.signal);
      dispatch({ type: "check/run", run });
    } catch (error) {
      if (!isAbort(error)) {
        dispatch({ type: "check/cancel", runId, requested: false, error });
      }
    }
  }, [api]);

  const reconnect = useCallback((runId: string) => {
    const tracker = trackers.current.get(runId);
    if (tracker) tracker.reconnect();
    else track(runs.agent[runId] ? "agent" : "check", runId);
  }, [runs.agent, track]);

  const recordApproval = useCallback((version: ModelVersion) => {
    setModels((m) => (m.data ? {
      ...m,
      data: m.data.map((g) => ({ ...g, versions: g.versions.map(v =>
        v.id === version.id && v.spec_hash === version.spec_hash && !v.approved ? { ...v, approved: true } : v) })),
    } : m));
  }, []);

  const approve = useCallback(async (version: ModelVersion) => {
    const updated = await api.approveVersion(version.model_id, version.number, root.current.signal);
    if (updated.approved) recordApproval(updated);
  }, [api, recordApproval]);

  const previousVersion = useRef<string | null>(null);
  const watchApproval = useCallback((version: ModelVersion | null) => {
    if (!version) return;
    const switched = previousVersion.current !== null && previousVersion.current !== version.id;
    if (!switched || version.approved || !api.getVersion) previousVersion.current = version.id;
    if (version.approved || !api.getVersion) return;
    const controller = new AbortController();
    let pending = false;
    const refresh = async () => {
      if (document.hidden || pending) return;
      pending = true;
      try {
        const fresh = await api.getVersion!(version.model_id, version.number, controller.signal);
        if (controller.signal.aborted || fresh.id !== version.id) return;
        previousVersion.current = version.id;
        if (fresh.approved) recordApproval(fresh);
      } catch {
        // Keep the draft and try again on the next focus.
      } finally {
        pending = false;
      }
    };
    if (switched) void refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      controller.abort();
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [api, recordApproval]);

  const uploadDocument = useCallback(async function attempt(file: File, key = newKey()) {
    if (!capabilities.documents || !api.uploadDocument || uploadingRef.current) return null;
    uploadingRef.current = true;
    setUpload((u) => ({ ...u, uploading: file.name, error: null, retry: null }));
    try {
      const document = await api.uploadDocument(sessionId, file, key, root.current.signal);
      if (root.current.signal.aborted) return null;
      selectDocument(document.id);
      setUpload((u) => ({ ...u, uploading: null, error: null, retry: null, documents: [...u.documents.filter((d) => d.id !== document.id), document] }));
      reloadDetail();
      return document;
    } catch (error) {
      if (!isAbort(error)) {
        const retry = error instanceof ApiError && (error.retryable || requiresSignIn(error))
          ? () => { void attempt(file, key); }
          : null;
        setUpload((u) => ({ ...u, uploading: null, error, retry }));
      }
      return null;
    }
    finally { uploadingRef.current = false; }
  }, [api, capabilities.documents, reloadDetail, sessionId, selectDocument]);

  const checks = runs.checkOrder.map((id) => runs.checks[id]).filter((v): v is CheckRunView => Boolean(v)).reverse();

  return {
    detail, dialogue, discardPending, analyzeDocument, useImageAnalysis, retryExplanation, history, models, versions, agentRuns, agentTraceHistory, loadOlderAgentRuns, reloadAgentRuns, activeAgentRun, lastAgentRun, checks, checkLists, discoverChecks,
    send, sendMessage, retryOutbox, discardOutbox, retryPending, cancelAgent, registerAgentRun,
    checkStart, startCheck, cancelCheck, fetchCheck, ensureCheck, reconnect, approve, recordApproval, watchApproval,
    reloadDetail, reloadModels, loadArtifacts, upload, uploadDocument, selectDocument,
  };
}
