import type { CodingSessionView, CodingTurnEvent, ConformanceRunView, JudgeReportView, TestRun } from "../api/coding";

export interface CodingProgress {
  phase: "files" | "checks" | "judge" | "finishing";
  activity: string;
  hash?: string;
  files: string[];
  tests: TestRun[];
  checking: { purpose?: string; command?: string }[];
  comparing?: boolean;
  conformance?: Pick<ConformanceRunView, "counts" | "verdict">;
  verdict?: JudgeReportView["verdict"];
  judgeError?: CodingSessionView["judge_error"];
  repair?: string;
}

export const STARTING: CodingProgress = { phase: "files", activity: "Изучаю задачу", files: [], tests: [], checking: [] };

const ACTIVITY: Record<string, string> = {
  get_spec_summary: "Изучаю спецификацию", list_files: "Изучаю проект", read_file: "Читаю файлы",
  search_text: "Ищу в проекте", write_file: "Пишу код", delete_file: "Обновляю файлы",
  run_in_sandbox: "Запускаю команду", verify_conformance: "Сверяю код с моделью",
};

const isTest = (purpose?: string) => purpose === "unit_test" || purpose === "integration_test";
const isRun = (purpose?: string) => isTest(purpose) || purpose === "smoke";

// A write or a command can change the tree. Never carry earlier checks across that boundary.
function atTree(state: CodingProgress, hash?: string): CodingProgress {
  if (!hash || state.hash === hash) return state;
  return { ...state, hash, tests: [], conformance: undefined, verdict: undefined, judgeError: null };
}

export function advanceCoding(state: CodingProgress, event: CodingTurnEvent): CodingProgress {
  switch (event.type) {
    case "files_changed": {
      const { path, workspace_tree_hash } = event.data;
      const files = state.files.includes(path) ? state.files : [...state.files, path];
      return { ...atTree(state, workspace_tree_hash), files, phase: "files" };
    }
    case "tool_call": {
      const { tool, command, purpose } = event.data;
      if (tool === "run_in_sandbox" && isRun(purpose)) {
        return { ...state, phase: "checks", checking: [...state.checking, { command, purpose }],
          activity: purpose === "smoke" ? "Проверяю запуск проекта" : "Запускаю тесты" };
      }
      if (tool === "verify_conformance") {
        return { ...state, phase: "checks", comparing: true, activity: "Сверяю код с моделью" };
      }
      return { ...state, phase: "files", activity: ACTIVITY[tool] ?? "Работаю над задачей" };
    }
    case "tool_result": {
      const data = event.data;
      if (data.tool !== "run_in_sandbox") return state;
      const next = atTree(state, data.workspace_tree_hash);
      if (data.purpose && !isRun(data.purpose)) return next;
      const index = state.checking.findIndex(call => (!data.purpose || data.purpose === call.purpose)
        && (!data.command || data.command.startsWith(call.command ?? "")));
      const purpose = data.purpose ?? state.checking[index]?.purpose;
      const command = data.command ?? state.checking[index]?.command;
      const tests = purpose && isRun(purpose) && command && data.verification_status && data.exit_code != null
        ? [...next.tests, { purpose, command, check_key: data.check_key, sandbox_profile: data.sandbox_profile,
          verification_status: data.verification_status,
          exit_code: data.exit_code, parsed_tests: data.parsed_tests }]
        : next.tests;
      return { ...next, tests, checking: state.checking.filter((_, i) => i !== index), activity: "Анализирую результат" };
    }
    case "conformance_checked":
      return { ...atTree(state, event.data.workspace_tree_hash), comparing: false, conformance: event.data,
        activity: "Анализирую результат" };
    case "judge_started":
      return { ...state, phase: "judge", comparing: false, checking: [], verdict: undefined, judgeError: null, activity: "Проверяю код" };
    case "judge_finished":
      return { ...state, phase: "finishing", verdict: event.data.verdict, activity: "Сохраняю результат" };
    case "judge_failed":
      return { ...state, phase: "finishing", judgeError: event.data, activity: "Сохраняю результат" };
    case "repair_started": {
      const repair = `Попытка ${event.data.attempt} · ${event.data.reason === "judge" ? "После ревью" : "После проверок"}`;
      return { ...state, phase: "files", comparing: false, checking: [], repair, activity: repair };
    }
    case "turn_finished":
      return { ...state, phase: "finishing", activity: "Сохраняю результат" };
    default:
      return state;
  }
}

// The ledger groups equivalent commands by test target and runtime. Old events have no key.
export function projectTests(session: CodingSessionView, live?: CodingProgress) {
  const receipts = live?.tests ?? session.receipts.filter(r => !r.stale && r.workspace_tree_hash === session.workspace_tree_hash);
  const checks = [...new Map(receipts.filter(r => isRun(r.purpose)).map(r =>
    [r.check_key ?? JSON.stringify([r.purpose, r.sandbox_profile, r.command]), r])).values()];
  const runs = checks.filter(r => isTest(r.purpose));
  const smoke = checks.filter(r => r.purpose === "smoke");
  let passed = 0, failed = 0, skipped = 0;
  let error = false, unknown = false;
  for (const run of runs) {
    const counts = run.parsed_tests;
    passed += counts?.passed ?? 0;
    failed += counts?.failed ?? 0;
    skipped += counts?.skipped ?? 0;
    error ||= run.exit_code !== 0 || run.verification_status === "failed";
    unknown ||= run.verification_status !== "verified_empirically" || counts?.passed == null || counts.failed == null;
  }
  return { runs, smoke, passed, failed, skipped, error: error || failed > 0, unknown };
}
