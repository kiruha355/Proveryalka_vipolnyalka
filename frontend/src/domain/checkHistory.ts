import type { ModelVersion, VerificationResult } from "../api/types";
import type { CheckRunView } from "../state/types";
import { RUN_STATE, summarizeResults, type CheckSummary } from "./status";

/** Never attach a report from another version, even if its model hash matches. */
export function boundResults(check: CheckRunView, versionId: string, specHash: string) {
  const results = check.results ?? [];
  const own = results.filter((r) => r.version_id === versionId && r.spec_hash === specHash);
  return { own, foreign: results.length - own.length };
}

/** Before compiler v3, case-insensitive volumes could mix the two TLC configs. */
export function legacyConfigCollision(result: VerificationResult, version: ModelVersion) {
  const engine = result.engine;
  return engine?.name === "TLC" && [null, undefined, "1", "2"].includes(engine.compiler_version) &&
    version.spec.properties.some(p => p.id !== result.property_id && p.id.toLowerCase() === result.property_id.toLowerCase());
}

export const RECHECK: CheckSummary = { tone: "incomplete", label: "Нужна перепроверка" };

/** The chat card and the run picker describe this run, even while its report is loading. */
export function checkSummary(check: CheckRunView, version: ModelVersion,
  results = boundResults(check, version.id, version.spec_hash).own): CheckSummary {
  const state = check.run?.state;
  if (state && state !== "completed") {
    return { label: RUN_STATE[state], tone: state === "failed" ? "error" : state === "cancelled" ? "none" : "pending" };
  }
  if (check.resultsError != null) return { label: "Ошибка", tone: "error" };
  if (!state || (!results.length && check.resultsLoading)) return { label: "Загрузка", tone: "pending" };
  if (!results.length) return { label: "Нет результатов", tone: "none" };
  const usable = results.filter(r => !legacyConfigCollision(r, version));
  const summary = summarizeResults(usable, version.spec.properties.length);
  return usable.length < results.length && summary.tone !== "violated" ? RECHECK : summary;
}

/** Newest first. A technical stop does not supersede proof on an immutable version. */
export function latestByProperty(checks: CheckRunView[], version: ModelVersion) {
  const latest = new Map<string, { runId: string; result: VerificationResult; afterStop: boolean }>();
  for (const check of checks) {
    if (check.versionId !== version.id || check.run?.state !== "completed") continue;
    for (const result of boundResults(check, version.id, version.spec_hash).own) {
      if (legacyConfigCollision(result, version)) continue;
      const current = latest.get(result.property_id)?.result;
      if (current?.conclusive || current?.status === "MODEL_INVALID") continue;
      if (!current || result.conclusive || result.status === "MODEL_INVALID") {
        latest.set(result.property_id, { runId: check.runId, result, afterStop: Boolean(current) });
      }
    }
  }
  return latest;
}
