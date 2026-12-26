import { useEffect, useState } from "react";
import type { CodingApi, CodingSessionView, CodingTurnEvent, ConformanceRunView } from "../../api/coding";
import { useWorkspace } from "../../app/workspace";
import type { BehavioralModel } from "../../api/types";
import { formatValue } from "../../domain/expression";
import { ErrorNotice, QuietStatus } from "../Notice";
import { RequirementChips } from "../RequirementChips";

type Attempt = Extract<CodingTurnEvent, {type: "conformance_checked"}>["data"];
type RunSummary = Pick<ConformanceRunView, "counts" | "verdict">;

// Older runs counted planned cases even when the driver never produced usable answers.
export function hasComparison(run: RunSummary) {
  return run.verdict !== "execution_error" && run.verdict !== "incompatible_driver" && !!run.counts.total_cases;
}

export function Coverage({ run }: { run: RunSummary }) {
  const { counts, verdict } = run;
  if (!hasComparison(run)) return <p className="warn-text">
    Сверку не удалось завершить.
    {verdict === "execution_error" && " Драйвер завершился с ошибкой."}
    {verdict === "incompatible_driver" && " Ответ драйвера не соответствует протоколу сверки."}
  </p>;
  return <>
    {verdict === "partial" && <p className="warn-text">Сверка неполная. Совпадение подтверждено только для проверенных случаев.</p>}
    {counts.exploration_exhaustive === 0 && <p className="warn-text">Обход модели достиг лимита. Часть состояний или переходов могла остаться вне набора.</p>}
    {Object.entries({
      static: "Переходы в наборе",
      regressions: "Регрессии в наборе",
      tlc_traces: "Трассы TLC в наборе",
    }).map(([key, label]) => {
      const available = counts[key + "_available"];
      const included = counts[key + "_total"] ?? 0;
      return available ? <p key={key} className={included < available ? "warn-text" : "muted"}>
        {label} · {included} из {available}
      </p> : null;
    })}
  </>;
}

export function stateText(spec: BehavioralModel, state: unknown) {
  if (!state || typeof state !== "object") return "Нет состояния";
  return Object.entries(state).map(([id, value]) => {
    const name = spec.variables.find(v => v.id === id)?.name ?? `Лишнее поле «${id}»`;
    return `${name} · ${typeof value === "object" ? JSON.stringify(value) : formatValue(value)}`;
  }).join(", ");
}

function outcomeText(spec: BehavioralModel, result: unknown) {
  if (!result || typeof result !== "object") return "Нет ответа";
  if ("status" in result && result.status === "applied" && "next" in result) return stateText(spec, result.next);
  if ("code" in result) {
    switch (result.code) {
      case "INVALID_STATE": return "Отказ · недопустимое состояние";
      case "EFFECT_OUT_OF_DOMAIN": return "Отказ · выход за границы";
      case "TRANSITION_NOT_ENABLED": return "Отказ · действие запрещено";
      case "UNKNOWN_TRANSITION": return "Отказ · неизвестное действие";
    }
  }
  return JSON.stringify(result);
}

export function Comparison({ spec, action, item, mismatch = false }: {
  spec: BehavioralModel; action: string; item: ConformanceRunView["differences"][number]; mismatch?: boolean;
}) {
  const separate = mismatch || !!item.actual;
  return <dl className="coding-comparison">
    <dt>До действия</dt><dd>{stateText(spec, item.state)}</dd>
    <dt>Действие</dt><dd>{action}</dd>
    <dt>{separate ? "Модель" : "Модель и код"}</dt><dd>{outcomeText(spec, item.expected)}</dd>
    {separate && <><dt>Код</dt><dd className={mismatch ? "warn-text" : "coding-match"}>{outcomeText(spec, item.actual)}</dd></>}
  </dl>;
}

export function Differences({ run }: { run: ConformanceRunView }) {
  const { requirements, select, version } = useWorkspace();
  return run.differences.map((d, index) => {
    const action = version?.spec.transitions.find(t => t.id === d.transition)?.name;
    const compare = action && version && d.state != null;
    const hasData = d.state != null || d.expected != null || d.actual != null;
    const message = d.message || d.case_id || "Расхождение";
    if (!hasData && !d.requirement_ids?.length) {
      return <p key={d.case_id ?? index} className="warn-text">{message}</p>;
    }
    return <details key={d.case_id ?? index} className="coding-difference"
      onToggle={e => { if (e.currentTarget.open) e.currentTarget.scrollIntoView({ block: "nearest" }); }}>
      <summary className="warn-text">{compare ? `${action} · расхождение с моделью` : message}</summary>
      {compare && <Comparison spec={version.spec} action={action} item={d} mismatch />}
      {d.requirement_ids?.length ? <RequirementChips ids={d.requirement_ids} index={requirements}
        onSelect={id => select({ kind: "requirement", id })} /> : null}
      {hasData && <details open={!compare}>
        <summary>Данные проверки</summary>
        {d.state != null && <><strong>Исходное состояние</strong><pre>{JSON.stringify(d.state, null, 2)}</pre></>}
        {d.expected != null && <><strong>Ожидалось</strong><pre>{JSON.stringify(d.expected, null, 2)}</pre></>}
        {d.actual != null && <><strong>Получено</strong><pre>{JSON.stringify(d.actual, null, 2)}</pre></>}
      </details>}
    </details>;
  });
}

function PreviousRun({ api, attempt, number }: { api: CodingApi; attempt: Attempt; number: number }) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<ConformanceRunView>();
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    if (!open || result) return;
    const ac = new AbortController();
    setError(null);
    api.getConformance(attempt.conformance_run_id, ac.signal).then(data => {
      if (ac.signal.aborted) return;
      if (data.workspace_tree_hash !== attempt.workspace_tree_hash) throw new Error("Сверка относится к другому коду.");
      setResult(data);
    }).catch(err => { if (!ac.signal.aborted) setError(err); });
    return () => ac.abort();
  }, [api, attempt, open, result]);
  const run = result ?? attempt;
  const { passed_cases, total_cases } = run.counts;
  const compared = hasComparison(run);
  return <details onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>Попытка {number} · {run.verdict === "partial" && "Частично · "}{compared ? `${passed_cases} из ${total_cases}` : "Нет итога"} · {attempt.workspace_tree_hash.slice(0, 8)}</summary>
    <Coverage run={run} />
    {error != null ? <ErrorNotice error={error} title="Отчёт недоступен" />
      : result ? result.differences.length ? <Differences run={result} /> : compared && <p>В отчёте нет расхождений.</p>
      : <QuietStatus busy>Загрузка отчёта</QuietStatus>}
  </details>;
}

// Reuse the saved event stream. No extra model run, and heavy reports load only on demand.
export function CodingAttempts({ api, session }: {api: CodingApi; session: CodingSessionView}) {
  const [previous, setPrevious] = useState<Attempt[]>([]);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const latest = session.turns.at(-1);
  const turn = latest?.turn_id;
  const lastRun = latest?.conformance_run_id;
  const id = session.coding_session_id;
  const current = session.latest_conformance?.conformance_run_id;
  useEffect(() => {
    if (!turn || lastRun !== current || !current) return;
    setFailed(false);
    const ac = new AbortController();
    const attempts: Attempt[] = [];
    async function read(turnId: string) {
      for await (const event of api.streamTurnEvents(id, turnId, 0, ac.signal)) {
        if (event.type === "conformance_checked") {
          if (event.data.conformance_run_id === current) break;
          if (event.data.conformance_run_id) attempts.push(event.data);
        }
      }
      if (!ac.signal.aborted) setPrevious(attempts);
    }
    void read(turn).catch(() => { if (!ac.signal.aborted) setFailed(true); });
    return () => ac.abort();
  }, [api, current, turn, lastRun, id, retry]);
  if (failed) return <p className="muted">История попыток недоступна.{" "}
    <button type="button" className="link-button" onClick={() => setRetry(n => n + 1)}>Повторить</button>
  </p>;
  if (!previous.length) return null;
  return <div className="coding-attempts">
    <strong>Ранее в этом задании</strong>
    {previous.map((attempt, i) => <PreviousRun key={attempt.conformance_run_id} api={api} attempt={attempt} number={i + 1} />)}
  </div>;
}
