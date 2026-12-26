import { useState, type ReactNode } from "react";
import type { CodingApi, CodingSessionView, ConformanceRunView, JudgeReportView, MatchedScenario } from "../../api/coding";
import { describeCode } from "../../api/errors";
import type { WorkspaceContextValue } from "../../app/workspace";
import { projectTests, type CodingProgress } from "../../domain/codingProgress";
import { formatValue } from "../../domain/expression";
import { unlinkedRequirementIds } from "../../domain/requirements";
import { statusInfo } from "../../domain/status";
import { Alert, Check, Chevron, ChevronRight, Close } from "../icons";
import { RequirementChips } from "../RequirementChips";
import { CodingDiff } from "./CodingDiff";
import { CodingAttempts, Comparison, Coverage, Differences, hasComparison, stateText } from "./CodingAttempts";

const VERDICTS = {
  PASS: "Одобрено", PASS_WITH_LIMITATIONS: "С ограничениями",
  CHANGES_REQUESTED: "Нужны правки", REJECTED_CHEATING: "Подмена проверок",
};
const AUDIT: Record<string, string> = {
  tests_untampered: "Целостность тестов", driver_calls_real_code: "Запуск кода проекта",
  no_hardcoded_oracle: "Нет подстановки ответов", receipts_match_claims: "Достоверность отчёта",
  env_limits_honest: "Ограничения среды",
};
const BUCKETS: Record<string, string> = {
  static: "Переходы модели", dynamic: "Дополнительные случаи", invalid_states: "Недопустимые состояния",
  regressions: "Регрессии", traces: "Последовательности действий",
};
const plurals = new Intl.PluralRules("ru-RU");

export function fileCount(count: number) {
  const form = plurals.select(count);
  return `${count} ${form === "one" ? "файл" : form === "few" ? "файла" : "файлов"}`;
}

function CaseBreakdown({ counts }: { counts: Record<string, number> }) {
  const groups = Object.entries(BUCKETS).map(([key, label]) => ({
    label, passed: counts[key + "_passed"] ?? 0, total: counts[key + "_total"] ?? 0,
  })).filter(group => group.total > 0);
  // The initial state is included in the oracle's totals but has no separate bucket.
  const otherCases = groups.reduce((sum, group) => sum + group.total, 0);
  if (counts.total_cases === otherCases + 1 && counts.passed_cases != null) {
    const passed = counts.passed_cases - groups.reduce((sum, group) => sum + group.passed, 0);
    groups.unshift({ label: "Начальное состояние", passed, total: 1 });
  }
  return groups.map(({ label, passed, total }) => (
    <div className="coding-step__pair" key={label}>
      <span>{label}</span><span className={passed < total ? "warn-text" : ""}>{passed} / {total}</span>
    </div>
  ));
}

type Tone = "idle" | "busy" | "pass" | "fail" | "warn";
const STATES = { idle: "Нет результата", busy: "В работе", pass: "Успешно", fail: "Ошибка", warn: "Есть ограничения" };

function Step({ label, tone, score, state = STATES[tone], children }: {
  label: string; tone: Tone; score: string; state?: string; children?: ReactNode;
}) {
  const [opened, setOpened] = useState(false);
  const content = <>
    <span className="coding-step__icon" aria-hidden="true">
      {tone === "busy" ? <span className="spinner" /> : tone === "pass" ? <Check size={15} strokeWidth={2.5} />
        : tone === "fail" ? <Close size={15} strokeWidth={2.5} /> : tone === "warn" ? <Alert size={18} /> : null}
    </span>
    <span className="coding-step__label" aria-hidden="true">{label}</span>
    <span className="coding-step__score" aria-live="polite" aria-atomic="true">
      <span className="visually-hidden">{label} · {state !== score && `${state} `}</span>{score}
    </span>
    {children && <ChevronRight className="coding-step__arrow" size={16} />}
  </>;
  return children ? (
    <details className="coding-step" data-state={tone} onToggle={event => { if (event.currentTarget.open) setOpened(true); }}>
      <summary className="coding-step__row">{content}</summary>
      <div className="coding-step__detail">{opened && children}</div>
    </details>
  ) : <div className="coding-step" data-state={tone}><div className="coding-step__row">{content}</div></div>;
}

function RuleDetails({ context, session }: { context: WorkspaceContextValue; session: CodingSessionView }) {
  const spec = context.version!.spec;
  return session.tlc_summary?.properties.map(rule => {
    const property = spec.properties.find(p => p.id === rule.property_id);
    const check = context.checks.find(c => c.runId === rule.check_run_id);
    const result = check?.results?.find(r => r.property_id === rule.property_id && r.spec_hash === session.model_ref.spec_hash);
    const reachable = rule.kind === "reachable";
    const verdict = rule.status === "PROPERTY_HOLDS" ? reachable ? "Цель достижима" : "Нарушений нет"
      : rule.status === "PROPERTY_VIOLATED" && reachable ? "Цель недостижима"
      : rule.status ? statusInfo(rule.status).label : "Не проверено";
    const steps = result?.trace.flatMap(step => step.transition_id
      ? [spec.transitions.find(t => t.id === step.transition_id)?.name ?? step.transition_id] : []);
    return <div key={rule.property_id} className="coding-rule">
      <div className="coding-step__pair">
        <strong>{property?.name || rule.property_id}</strong>
        <span className={rule.status === "PROPERTY_VIOLATED" ? "warn-text" : ""}>{verdict}</span>
      </div>
      {property?.explanation && <p>{property.explanation}</p>}
      {steps?.length ? <p>{steps.join(" → ")}</p>
        : result?.statistics.distinct_states != null && <p>Проверено состояний · {result.statistics.distinct_states}</p>}
      <div className="coding-step__pair">
        {property?.requirement_ids.length ? <RequirementChips ids={property.requirement_ids} index={context.requirements}
          onSelect={id => context.select({ kind: "requirement", id })} /> : null}
        {rule.check_run_id && <button className="text-link" type="button" onClick={() =>
          context.openLocation({view: "check", check: rule.check_run_id!, property: rule.property_id, step: undefined})}>
          Открыть отчёт TLC
        </button>}
      </div>
    </div>;
  });
}

function TestNames({ output }: { output: string }) {
  // Extract only recorded test names. Some reporters provide counts only.
  const tests = [...output.matchAll(/^(ok|not ok|✔|✖|✓|×)\s+(?:\d+\s+-\s+)?(.+)$/gm)];
  if (!tests.length) {
    // In verbose unittest output the result can follow a docstring on the next line.
    const cases = [...output.matchAll(/^(test\w*) \(([^\r\n]+)\)(?:\r?\n[^\r\n]*)? \.\.\. (ok|FAIL|ERROR|skipped.*|expected failure|unexpected success)$/gm)];
    return cases.length ? <ul className="coding-tests">{cases.map(([, name, path, status], i) => <li key={i}>
      {status === "ok" ? <Check size={16}/> : status?.startsWith("skipped") || status === "expected failure"
        ? "—" : <Close size={16} className="coding-tests__fail"/>}
      <span title={path}>{name}</span>
    </li>)}</ul> : null;
  }
  return <ul className="coding-tests">{tests.map(([, marker, name], i) => <li key={i}>
    {/# (skip|todo)/i.test(name!) ? "—" :
      marker === "not ok" || marker === "✖" || marker === "×" ? <Close size={16} className="coding-tests__fail"/> : <Check size={16}/>}
    <span>{name}</span>
  </li>)}</ul>;
}

function Scenarios({ run, context }: { run: ConformanceRunView; context: WorkspaceContextValue }) {
  const spec = context.version?.spec;
  if (!spec || (run.verdict !== "matches" && run.verdict !== "partial") || !run.scenarios?.length) return null;
  return <div className="coding-scenarios">
    {run.scenarios.filter(item => item.featured).map(item => {
      const action = spec.transitions.find(t => t.id === item.transition)?.name ?? item.transition;
      const refused = item.expected.status === "rejected";
      return <details key={item.case_id} className="coding-scenario"
        onToggle={e => { if (e.currentTarget.open) e.currentTarget.scrollIntoView({ block: "nearest" }); }}>
        <summary>
          <Check size={16} aria-hidden="true" />
          <span>{item.title || `${stateText(spec, item.state)} → ${action}`}</span>
          <span className="coding-scenario__status">{refused ? "Запрет соблюдён" : "Выполнено"}</span>
          <ChevronRight size={15} aria-hidden="true" />
        </summary>
        <Comparison spec={spec} action={action} item={item} />
      </details>;
    })}
  </div>;
}

function TransitionTable({ run, context }: { run: ConformanceRunView; context: WorkspaceContextValue }) {
  const [selected, setSelected] = useState("");
  const spec = context.version?.spec;
  const cases = run.scenarios?.filter(c => c.actual) ?? [];
  if (!spec || !cases.length) return <Scenarios run={run} context={context} />;
  const states = new Map<string, MatchedScenario[]>();
  for (const item of cases) {
    const key = JSON.stringify(item.state);
    if (!states.has(key)) states.set(key, []);
    states.get(key)!.push(item);
  }
  const current = selected || states.keys().next().value!;
  const rows = states.get(current) ?? [];
  function outcome(item: MatchedScenario, result: MatchedScenario["expected"]) {
    if (result.status === "rejected") return result.code === "EFFECT_OUT_OF_DOMAIN" ? "Вне границ" : "Отказ";
    const changes = Object.entries(result.next ?? {}).filter(([key, value]) => value !== item.state[key]);
    return changes.map(([key, value]) => `${key} → ${formatValue(value)}`).join(", ") || "Без изменений";
  }
  return <div className="coding-transitions">
    <div className="coding-session-picker">
      <select aria-label="Состояние до действия" value={current} onChange={event => setSelected(event.target.value)}>
        {[...states].map(([key, group]) => <option key={key} value={key}>{stateText(spec, group[0]!.state)}</option>)}
      </select>
      <Chevron size={16} aria-hidden="true"/>
    </div>
    <table aria-label="Действия в выбранном состоянии">
      <thead><tr><th>Действие</th><th>Модель</th><th>Код</th></tr></thead>
      <tbody>{rows.map(item => <tr key={item.case_id}>
        <th scope="row">{spec.transitions.find(t => t.id === item.transition)?.name ?? item.transition}</th>
        <td>{outcome(item, item.expected)}</td>
        <td className="coding-match">{outcome(item, item.actual!)}</td>
      </tr>)}</tbody>
    </table>
  </div>;
}

function Review({ report, run, context }: {
  report: JudgeReportView; run: ConformanceRunView | null; context: WorkspaceContextValue;
}) {
  const checks = Object.entries(report.anti_cheat_checks);
  const passed = checks.filter(([, check]) => check.status === "pass").length;
  const failed = checks.some(([, check]) => check.status === "fail");
  return <>
    {run && <div className="coding-step__pair">
      <strong>Соответствие модели</strong>
      <strong className={run.verdict === "matches" ? "coding-match" : "warn-text"}>
        {hasComparison(run) ? `${run.counts.passed_cases} / ${run.counts.total_cases}` : "Ошибка"}
      </strong>
    </div>}
    {run && <Coverage run={run} />}
    {run && <Scenarios run={run} context={context} />}
    {run && !!run.differences.length && <Differences run={run} />}
    {report.findings.map((item, index) => (
      <div key={index}>
        <strong>{{blocker: "Блокирует", major: "Важно", minor: "Замечание"}[item.severity]}</strong> · <code>{item.file}:{item.start_line}</code> · {item.mechanism}
        <p>{item.recommendation}</p>
      </div>
    ))}
    <details className="coding-audit" open={failed}>
      <summary>Достоверность проверки <span className={failed ? "warn-text" : ""}>{passed} / {checks.length}</span></summary>
      {checks.map(([name, check]) => (
        <details key={name}>
          <summary>{AUDIT[name] ?? name} · <span className={check.status === "fail" ? "warn-text" : ""}>
            {check.status === "pass" ? "Пройдено" : check.status === "fail" ? "Ошибка" : "Не применимо"}
          </span></summary>
          <p>{check.evidence}</p>
        </details>
      ))}
    </details>
    <details>
      <summary>Заключение CodeJudge · {report.model_label?.split(":").at(-1)}</summary>
      <p>{report.summary}</p>
    </details>
  </>;
}

interface Props {
  api: CodingApi;
  session: CodingSessionView;
  context: WorkspaceContextValue;
  live?: CodingProgress;
}

export function CodingChecks({ api, session, context, live }: Props) {
  const { diff_stat: diff, verification_summary: summary, tlc_summary: tlc } = session;
  const files = live?.files ?? diff.changed_files;
  const ruleState = tlc?.state ?? summary.tlc_state;
  const rules = tlc?.properties ?? [];
  const unlinked = unlinkedRequirementIds(context.version!.spec);
  const held = rules.filter(p => p.status === "PROPERTY_HOLDS").length;
  const tests = projectTests(session, live);
  const total = tests.passed + tests.failed + tests.skipped;
  const checking = live?.checking.some(c => c.purpose !== "smoke");
  const starting = live?.checking.some(c => c.purpose === "smoke");
  const startFailed = tests.smoke.some(r => r.verification_status === "failed");
  const checked = !live && (session.turns.length > 0 || session.receipts.length > 0);
  const issues = checked ? summary.runtime_issues : undefined;
  const testIssue = issues?.tests ?? issues?.environment;
  const testsIncomplete = !live && total > 0 && summary.tests_passed === false;
  const launchIssue = issues ? issues.launch ?? issues.environment : checked && summary.missing_runtime_checks?.join(", ");
  const started = tests.smoke.length > 0 && tests.smoke.every(r => r.verification_status === "verified_empirically");
  const unavailable = !live && session.sandbox_capabilities?.available === false;
  const saved = session.latest_conformance;
  const stale = !live && (summary.conformance_verdict === "stale" || !!saved && saved.workspace_tree_hash !== session.workspace_tree_hash);
  const run = live ? live.conformance : stale ? null : saved;
  const counts = run && hasComparison(run) ? run.counts : null;
  const review = session.latest_judge;
  const report = !live && !stale && review?.verified_summary.workspace_tree_hash === session.workspace_tree_hash
    && review.conformance_run_id === (saved?.conformance_run_id ?? null) ? review : null;
  const verdict = live ? live.verdict : report?.verdict;
  const judgeError = live ? live.judgeError : session.judge_error;
  const waiting = live || !session.turns.length ? "Ожидает" : "Нет запуска";
  const latest = session.turns.at(-1);
  const interrupted = !live && (latest?.status === "failed" || latest?.status === "cancelled");

  return (
    <section className="card coding-checks" aria-label="Ход работы и проверки">
      <Step label="Изменения в проекте"
        tone={live?.phase === "files" ? "busy" : interrupted ? "warn" : files.length ? "pass" : "idle"}
        score={files.length ? fileCount(files.length) : live ? "В работе" : "Нет изменений"}>
        {files.length > 0 && <>
          {live ? files.map(file => <code key={file}>{file}</code>)
            : <CodingDiff key={session.workspace_tree_hash} api={api} session={session} />}
        </>}
      </Step>
      <Step label="Правила модели · TLC"
        tone={ruleState === "holds" ? "pass" : ruleState === "violated" ? "fail" : ruleState === "not_checked" ? "idle" : "warn"}
        score={ruleState === "not_checked" ? "Не проверены" : rules.length ? `${held} / ${rules.length}`
          : ruleState === "holds" ? "Выполнены" : ruleState === "violated" ? "Нарушены" : "Нет вывода"}>
        {rules.length > 0 && <RuleDetails context={context} session={session} />}
      </Step>
      {unlinked.length > 0 && <Step label="Требования без связи с моделью" tone="warn"
        score={`${unlinked.length} из ${context.version!.spec.requirements.length}`}>
        <p>Проверка модели не охватывает эти требования.</p>
        <RequirementChips ids={unlinked} index={context.requirements}
          onSelect={id => context.select({ kind: "requirement", id })} />
      </Step>}
      <Step label="Тесты проекта"
        tone={checking ? "busy" : tests.error ? "fail"
          : unavailable || testIssue || testsIncomplete || tests.unknown || tests.skipped ? "warn" : total ? "pass" : "idle"}
        score={checking ? "Запуск…" : tests.error ? "Ошибка" : unavailable ? "Недоступны"
          : testIssue ? "Не все среды" : tests.unknown || testsIncomplete ? "Не подтверждены" : tests.skipped ? `Пропущено · ${tests.skipped}`
          : tests.runs.length > 1 ? `Запусков · ${tests.runs.length}` : total ? `${tests.passed} / ${total}` : waiting}>
        {(tests.runs.length > 0 || unavailable || testIssue) && <>
          {unavailable && <p>Запустить код для проверки не удалось.</p>}
          {testIssue && <p className="warn-text">Не подтверждено · {testIssue}</p>}
          {tests.runs.map(({ command, sandbox_profile, parsed_tests: parsed, exit_code, stderr_excerpt, stdout_excerpt }, index) => (
            <div key={index}>
              {sandbox_profile && <p className="muted">{sandbox_profile}</p>}
              <code>{command}</code>
              <p>{parsed ? `Прошли ${parsed.passed ?? "—"} · Ошибок ${parsed.failed ?? "—"} · Пропущено ${parsed.skipped ?? "—"}`
                : "Число тестов не подтверждено"}{exit_code !== 0 && ` · Код выхода ${exit_code}`}</p>
              {(stdout_excerpt || stderr_excerpt) && <TestNames output={[stdout_excerpt, stderr_excerpt].join("\n")} />}
              {(stdout_excerpt || stderr_excerpt) && <details>
                <summary>Вывод тестов</summary>
                <pre tabIndex={0}>{[stdout_excerpt, stderr_excerpt].filter(Boolean).join("\n")}</pre>
              </details>}
            </div>
          ))}
        </>}
      </Step>
      {(session.snapshot_id || starting || tests.smoke.length > 0 || launchIssue) && (
        <Step label="Запуск проекта"
          tone={starting ? "busy" : startFailed ? "fail" : launchIssue ? "warn" : started ? "pass" : live || !session.turns.length ? "idle" : "warn"}
          score={starting ? "Проверяю…" : startFailed ? "Ошибка" : launchIssue ? "Не все среды" : started ? "Успешно" : unavailable ? "Недоступен" : waiting}>
          {(launchIssue || tests.smoke.length > 0) && <>
            {launchIssue && <p className="warn-text">Не подтверждено · {launchIssue}</p>}
            {tests.smoke.map((run, i) => <div key={i}>
              {run.sandbox_profile && <p className="muted">{run.sandbox_profile}</p>}
              <code>{run.command}</code>
              <p>Код выхода · {run.exit_code}</p>
              {(run.stdout_excerpt || run.stderr_excerpt) &&
                <pre tabIndex={0}>{[run.stdout_excerpt, run.stderr_excerpt].filter(Boolean).join("\n")}</pre>}
            </div>)}
          </>}
        </Step>
      )}
      <Step label="Соответствие модели"
        tone={live?.comparing ? "busy" : stale ? "warn" : !run ? "idle" : run.verdict === "matches" ? "pass" : run.verdict === "partial" ? "warn" : "fail"}
        state={!live?.comparing && run?.verdict === "mismatch" ? "Есть расхождения" : undefined}
        score={live?.comparing ? "Сверяю…" : run?.verdict === "partial" ? "Частично"
          : counts ? `${counts.passed_cases} / ${counts.total_cases}`
          : run ? "Ошибка" : stale ? "Нужна новая сверка" : waiting}>
        {stale ? <p className="warn-text">
          {summary.conformance_stale_reason === "oracle_changed" ? "Обновилась спецификация или правила сверки."
            : summary.conformance_stale_reason === "workspace_changed" ? "Код проекта изменился." : "Результат устарел."}
          {" "}Повторите сверку проекта и ревью.
        </p> : run && <>
          <Coverage run={run} />
          {!live && saved && <p className="muted">Проект агента {saved.workspace_tree_hash.slice(0, 8)} · модель v{session.model_ref.version_number}</p>}
          {counts && !live && saved && <TransitionTable key={saved.conformance_run_id} run={saved} context={context} />}
          {counts && (!live && saved?.scenarios?.length ? <details>
            <summary>Результаты по типам проверок</summary>
            <CaseBreakdown counts={counts} />
          </details> : <CaseBreakdown counts={counts} />)}
          {!live && saved && <>
            <Differences run={saved} />
            <CodingAttempts key={saved.conformance_run_id} api={api} session={session} />
          </>}
        </>}
      </Step>
      <Step label="Ревью кода · CodeJudge"
        tone={live?.phase === "judge" ? "busy" : judgeError ? "fail" : !verdict ? "idle"
          : verdict === "PASS" ? "pass" : verdict === "PASS_WITH_LIMITATIONS" ? "warn" : "fail"}
        score={live?.phase === "judge" ? "Проверяю…" : judgeError ? "Ошибка" : verdict ? VERDICTS[verdict]
          : session.auto_judge ? waiting : "Нет запуска"}>
        {judgeError ? <p>{describeCode(judgeError.code) ?? judgeError.message}</p>
          : report && <Review report={report} run={saved} context={context} />}
      </Step>
      {!live && session.limitations.length > 0 && (
        <Step label="Ограничения проверки" tone="warn" score={String(session.limitations.length)}>
          {session.limitations.map(lim => <p key={lim.limitation_id}>{lim.reason}</p>)}
        </Step>
      )}
    </section>
  );
}
