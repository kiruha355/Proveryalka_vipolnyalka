import type { CheckRunView } from "../state/types";
import type { PropertyKind, RunState, VerificationResult, VerificationStatus } from "../api/types";

export type StatusTone = "holds" | "violated" | "invalid" | "incomplete" | "error";

export interface StatusInfo {
  label: string;
  /** One line that tells what the status allows the reader to conclude. */
  meaning: string;
  tone: StatusTone;
  conclusive: boolean;
}

// Wording follows STATUS_TEXT in proveryalka.agent.verification.
export const STATUS: Record<VerificationStatus, StatusInfo> = {
  PROPERTY_HOLDS: {
    label: "Выполняется",
    meaning: "Правило выполняется во всех состояниях, в которые может прийти процесс.",
    tone: "holds",
    conclusive: true,
  },
  PROPERTY_VIOLATED: {
    label: "Нарушено",
    meaning: "Найдена последовательность действий, после которой правило нарушено.",
    tone: "violated",
    conclusive: true,
  },
  MODEL_INVALID: {
    label: "Не проверено",
    meaning: "Модель не позволила закончить проверку, поэтому вывода о правиле нет.",
    tone: "invalid",
    conclusive: false,
  },
  TIMEOUT: {
    label: "Время истекло",
    meaning: "Проверка не успела перебрать все состояния, поэтому вывода о правиле нет.",
    tone: "incomplete",
    conclusive: false,
  },
  STATE_LIMIT_REACHED: {
    label: "Лимит состояний",
    meaning: "Состояний больше, чем проверка успевает перебрать, поэтому вывода о правиле нет.",
    tone: "incomplete",
    conclusive: false,
  },
  ENGINE_ERROR: {
    label: "Сбой проверки",
    meaning: "Проверка прервалась из-за сбоя, вывода о правиле нет.",
    tone: "error",
    conclusive: false,
  },
};

export const NEXT_STEP: Partial<Record<VerificationStatus, string>> = {
  MODEL_INVALID: "Если рядом есть нарушенные правила, исправьте сначала их. Иначе опишите агенту, когда это действие запрещено.",
  TIMEOUT: "Попросите агента сократить число значений в модели.",
  STATE_LIMIT_REACHED: "Попросите агента сократить число значений в модели.",
  ENGINE_ERROR: "Запустите проверку заново. Если сбой повторится, проверьте Java на сервере.",
};

const KIND_MEANING: Partial<Record<PropertyKind, Partial<Record<VerificationStatus, string>>>> = {
  reachable: {
    PROPERTY_HOLDS: "Найдена последовательность действий, которая приводит к цели.",
    PROPERTY_VIOLATED: "Перебраны все состояния процесса, ни одно из них не соответствует цели.",
  },
  deadlock_free: {
    PROPERTY_HOLDS: "Из каждого состояния есть разрешённое действие, или остановка в нём допустима.",
    PROPERTY_VIOLATED: "Найдено состояние, где останавливаться нельзя, а разрешённых действий нет.",
  },
};

/** Status meaning for a property kind: reachable and deadlock_free read differently from invariants. */
export function statusMeaning(status: string, kind: PropertyKind | undefined): string {
  return (kind && KIND_MEANING[kind]?.[status as VerificationStatus]) ?? statusInfo(status).meaning;
}

export function statusInfo(status: string): StatusInfo {
  return STATUS[status as VerificationStatus] ?? {
    label: status,
    meaning: "Неизвестный статус ответа сервера; результат не интерпретируется.",
    tone: "error",
    conclusive: false,
  };
}

export const PROPERTY_KIND: Record<PropertyKind, { label: string; meaning: string; condition: string }> = {
  invariant: { label: "Инвариант", meaning: "Условие выполняется в каждом состоянии процесса.", condition: "Всегда" },
  forbidden_state: { label: "Запрещённое состояние", meaning: "Состояние с этим условием никогда не наступает.", condition: "Запрещено" },
  reachable: { label: "Достижимость", meaning: "К состоянию с этим условием можно прийти.", condition: "Должно быть возможно" },
  deadlock_free: { label: "Без тупиков", meaning: "Остановиться можно только в состояниях с этим условием.", condition: "Остановка допустима" },
};

export type TraceRole = "counterexample" | "witness" | "unreachable" | "none";

/** What the result's trace proves, per the checker contract. */
export function traceRole(result: VerificationResult, kind: PropertyKind | undefined): TraceRole {
  if (result.status === "PROPERTY_VIOLATED") {
    if (result.trace.length > 0) return "counterexample";
    if (kind === "reachable") return "unreachable";
    return "none";
  }
  if (result.status === "PROPERTY_HOLDS" && result.trace.length > 0) return "witness";
  return "none";
}

export const RUN_STATE: Record<RunState, string> = {
  queued: "В очереди",
  running: "Выполняется",
  cancelling: "Останавливается",
  cancelled: "Остановлено",
  completed: "Завершено",
  failed: "Сбой",
};

export interface CheckSummary {
  tone: StatusTone | "pending" | "none";
  label: string;
}

/** One label for the workspace header; incomplete results are never shown as success. */
export function summarizeResults(results: VerificationResult[]): CheckSummary {
  if (results.length === 0) return { tone: "none", label: "Не проверялась" };
  const violated = results.filter((r) => r.status === "PROPERTY_VIOLATED").length;
  const holds = results.filter((r) => r.status === "PROPERTY_HOLDS").length;
  const rest = results.length - violated - holds;
  if (violated > 0) return { tone: "violated", label: violated === 1 ? "Найдено нарушение" : `Нарушений: ${violated}` };
  if (rest > 0) {
    const invalid = results.some((r) => r.status === "MODEL_INVALID");
    return { tone: invalid ? "invalid" : "incomplete", label: invalid ? "Проверены не все правила" : "Проверка не завершена" };
  }
  return { tone: "holds", label: holds === 1 ? "Правило выполняется" : `Выполняются все ${holds}` };
}

/** Results whose version or model hash differ from the selected version are not shown as its results. */
export function boundResults(check: CheckRunView, versionId: string, specHash: string): { own: VerificationResult[]; foreign: number } {
  const results = check.results ?? [];
  const own = results.filter((r) => r.version_id === versionId && r.spec_hash === specHash);
  return { own, foreign: results.length - own.length };
}
