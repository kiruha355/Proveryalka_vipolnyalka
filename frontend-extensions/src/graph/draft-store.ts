import type { BehavioralModel, ModelVersion } from "../contracts/model";

type GraphEdits = {
  spec: BehavioralModel;
  revision: number;
  pendingTransition?: string;
  entry?: { value: string; nodeId?: string; projection: string[] };
};
export type GraphDraft = GraphEdits & { base: ModelVersion };
type StoredDraft = Omit<GraphEdits, "spec"> & Pick<BehavioralModel, "variables" | "transitions">;

export type TransitionForm = {
  transitionId: string;
  revision: number;
  name: string;
  requirementIds: string[];
  guardText: string;
  rows: { key: number; variable: string; text: string }[];
  nextKey: number;
};

// Черновики в разных вкладках независимы. Тексты источников остаются на сервере.
const prefix = "proveryalka:graph:v1:";
const fallback = new Map<string, string>();
type DraftOwner = { id: string; ownerId?: string };
let warningScope: string | null = "";

function draftScope(api: DraftOwner, sessionId?: string) {
  return JSON.stringify([api.id, api.ownerId, ...(sessionId ? [sessionId] : [])]).slice(0, -1) + ",";
}

function matchesScope(key: string, scope: string) {
  return key.startsWith(prefix + scope) || key.startsWith(prefix + "form:" + scope);
}

function read<T>(key: string): T | undefined {
  try {
    const raw = fallback.get(key) ?? sessionStorage.getItem(key);
    if (raw) return JSON.parse(raw) as T;
  } catch {
    // Недоступное хранилище или повреждённая запись.
  }
}

function warnBeforeUnload(event: BeforeUnloadEvent) {
  event.preventDefault();
  event.returnValue = true;
}

function updateWarning() {
  const scope = warningScope;
  if (scope !== null && [...fallback.keys()].some(key => matchesScope(key, scope)))
    window.addEventListener("beforeunload", warnBeforeUnload);
  else window.removeEventListener("beforeunload", warnBeforeUnload);
}

// Смена аккаунта при повторном входе не должна удалять чужой черновик.
export function setGraphDraftOwner(api: DraftOwner | null) {
  warningScope = api ? draftScope(api) : null;
  updateWarning();
}

function write(key: string, value: StoredDraft | TransitionForm | null) {
  const raw = value && JSON.stringify(value);
  fallback.delete(key);
  try {
    if (raw) sessionStorage.setItem(key, raw);
    else sessionStorage.removeItem(key);
  } catch {
    if (raw) fallback.set(key, raw);
  }
  updateWarning();
}

export function loadGraphDraft(key: string | null, base: ModelVersion | null): GraphDraft | null {
  const edits = key ? read<StoredDraft>(prefix + key) : undefined;
  if (!base || !edits || !Array.isArray(edits.variables) || !Array.isArray(edits.transitions)) return null;
  const { variables, transitions, revision, pendingTransition, entry } = edits;
  return { base, spec: { ...base.spec, variables, transitions }, revision, pendingTransition, entry };
}

function storedEdits({ spec, revision, pendingTransition, entry }: GraphEdits): StoredDraft {
  return { variables: spec.variables, transitions: spec.transitions, revision, pendingTransition, entry };
}

export function saveGraphDraft(key: string | null, edits: GraphEdits) {
  if (key) write(prefix + key, storedEdits(edits));
}

export function deleteGraphDraft(key: string | null, submitted?: GraphEdits) {
  if (!key) return;
  if (submitted) {
    const saved = read<StoredDraft>(prefix + key);
    if (JSON.stringify(saved) !== JSON.stringify(storedEdits(submitted)) ||
        loadTransitionForm(key, submitted.revision)) return;
  }
  write(prefix + key, null);
  saveTransitionForm(key, null);
}

export function clearGraphDrafts(api?: DraftOwner, sessionId?: string) {
  const keys = new Set(fallback.keys());
  try {
    for (const key of Object.keys(sessionStorage)) keys.add(key);
  } catch {
    // Если хранилище недоступно, всё равно очищаем резерв в памяти.
  }
  const scope = api ? draftScope(api, sessionId) : "";
  for (const key of keys) {
    if (matchesScope(key, scope)) write(key, null);
  }
}

export function loadTransitionForm(key: string | null, revision: number | undefined) {
  const form = key ? read<TransitionForm>(prefix + "form:" + key) : undefined;
  return form?.revision === revision ? form : undefined;
}

export function saveTransitionForm(key: string | null, form: TransitionForm | null) {
  if (key) write(prefix + "form:" + key, form);
}
