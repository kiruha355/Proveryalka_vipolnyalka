import type { ReactNode } from "react";
import type { WorkspaceContextValue } from "../../app/workspace";
import type { DialogueState, ModelVersion, Question, VerificationResult } from "../../api/types";
import { DIALOGUE_STATUS } from "../../domain/dialogue";
import { indexRequirements, unlinkedRequirementIds } from "../../domain/requirements";
import { statusInfo, traceRole } from "../../domain/status";
import { buildSteps, focusIndex, guardFacts } from "../../domain/trace";
import { formatValue, variablesOf } from "../../domain/expression";
import { readableCondition } from "../../domain/readable";
import { sameJson } from "../../domain/versionDiff";
import type { CheckRunView } from "../../state/types";
import { boundResults, checkSummary, legacyConfigCollision, RECHECK } from "../../domain/checkHistory";
import { QuestionStatusTag } from "../views/RequirementsView";
import { ErrorNotice } from "../Notice";
import { Alert, Check, ChevronRight, Stop } from "../icons";

export function UserBubble({ text, time, children }: { text: ReactNode; time?: string | null; children?: ReactNode }) {
  return (
    <li className="msg msg--user">
      <div className="msg__bubble">
        <div className="msg__text">{text}</div>
        {time && <span className="msg__time">{time}</span>}
      </div>
      {children}
    </li>
  );
}

export function AgentBlock({ children, report, time, author = "Агент" }: { children: ReactNode; report?: boolean; time?: string | null; author?: string }) {
  return (
    <li className={`msg msg--agent${report ? " msg--report" : ""}`}>
      <div className="msg__card">
        {!report && <span className="conversation-author">{author}</span>}
        {children}
        {time && <span className="msg__time">{time}</span>}
      </div>
    </li>
  );
}

export function clock(value: string | null | undefined): string | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
}

interface QuestionProps {
  question: Question;
  active: boolean;
  canAnswer: boolean;
  onAnswer(question: Question, prefill: string | null): void;
}

export function assumptionReply(question: Question, confirmed: boolean) {
  return `${confirmed ? "Да, верно" : "Нет, это неверно"}: ${question.assumption}`;
}

export function QuestionCard({ question, active, canAnswer, onAnswer }: QuestionProps) {
  const open = question.status === "open";
  return (
    <div className={`question question--${question.kind}${active ? " is-active" : ""}`}
      data-question-open={open ? "true" : undefined}>
      <p className="question__text">{question.text}</p>
      <p className="question__reason">{question.reason}</p>
      {question.kind === "assumption" && question.assumption && (
        <p className="question__assumption">Предположение агента: {question.assumption}</p>
      )}
      {!open && <QuestionStatusTag status={question.status} />}
      {open && canAnswer && (
        question.kind === "assumption" && question.assumption ? (
          <div className="answer-chips" role="group" aria-label="Ответ на предположение">
            <button type="button" className="answer-chip" onClick={() => onAnswer(question, assumptionReply(question, true))}>Подтверждаю</button>
            <button type="button" className="answer-chip" onClick={() => onAnswer(question, assumptionReply(question, false))}>Это неверно</button>
            <button type="button" className="answer-chip answer-chip--plain" onClick={() => onAnswer(question, null)}>Ответить своими словами</button>
          </div>
        ) : (
          <button type="button" className="button button--small button--ghost" onClick={() => onAnswer(question, null)}>Ответить</button>
        )
      )}
    </div>
  );
}

interface AnalysisProps {
  state: DialogueState;
  isLatest: boolean;
  time: string | null;
  versions: ModelVersion[];
  context: WorkspaceContextValue;
  replyQuestionId: string | null;
  canAnswer: boolean;
  onAnswer(question: Question, prefill: string | null): void;
}

export function AnalysisEntry({ state, isLatest, time, versions, context, replyQuestionId, canAnswer, onAnswer }: AnalysisProps) {
  const analysis = state.analysis;
  const version = analysis.behavior ? versions.find((v) => sameJson(v.spec, analysis.behavior)) : undefined;
  const open = state.questions.filter((q) => q.status === "open");
  const model = analysis.behavior;
  return (
    <AgentBlock time={time}>
      {analysis.subject && <p className="msg__lead">{analysis.subject}</p>}
      <p className={`dialogue-status dialogue-status--${state.status}`}>{DIALOGUE_STATUS[state.status]}</p>
      {analysis.assumptions.length > 0 && <p className="small">Предположений, ждущих решения: {analysis.assumptions.length}</p>}
      {!model && analysis.model_issues.length > 0 && (
        <p className="small warn-text">Модель не собрана: {analysis.model_issues.length} замечани{analysis.model_issues.length === 1 ? "е" : "й"}</p>
      )}
      {isLatest && open.length > 0 && (
        <div className="questions">
          {open.map((q) => (
            <QuestionCard key={q.id} question={q} active={q.id === replyQuestionId} canAnswer={canAnswer} onAnswer={onAnswer} />
          ))}
        </div>
      )}
      <div className="msg__links">
        {version ? (
          <button
            type="button"
            className="text-link"
            onClick={() => context.openLocation({
              modelId: version.model_id,
              version: version.number,
              view: "model",
              ...(version.id !== context.version?.id
                ? { check: undefined, property: undefined, step: undefined }
                : {}),
            })}
          >
            Открыть модель · версия {version.number}
          </button>
        ) : model && isLatest ? (
          <span className="muted small">Версия модели загружается</span>
        ) : null}
        <button type="button" className="text-link" onClick={() => context.openView("requirements")}>Требования и цитаты</button>
      </div>
    </AgentBlock>
  );
}

interface CheckCardProps {
  check: CheckRunView;
  version: ModelVersion;
  /** Model name, when the session has several models. */
  modelName?: string;
  context: WorkspaceContextValue;
  onCancel(): void;
}

const plurals = new Intl.PluralRules("ru-RU");
function counted(n: number, one: string, few: string, many: string) {
  const form = plurals.select(n);
  return `${n} ${form === "one" ? one : form === "few" ? few : many}`;
}

function coverage(result: VerificationResult) {
  if (result.status !== "PROPERTY_HOLDS") return statusInfo(result.status).label;
  if (result.trace.length > 0) {
    const n = result.trace.length - 1;
    return n === 0 ? "Цель достигнута в начале" : `Путь за ${counted(n, "шаг", "шага", "шагов")}`;
  }
  const n = result.statistics.distinct_states;
  return n ? counted(n, "состояние", "состояния", "состояний") : "Подтверждено";
}

/** A counterexample belongs to the historical model even after the active version changes. */
function Counterexample({ version, result }: { version: ModelVersion; result: VerificationResult }) {
  const property = version.spec.properties.find(p => p.id === result.property_id);
  const name = (id: string) => version.spec.variables.find(v => v.id === id)?.name ?? id;
  const steps = buildSteps(result, version.spec, property);
  const index = focusIndex(steps, property, traceRole(result, property?.kind)) ?? steps.length - 1;
  const end = steps[index]!;
  const relevant = variablesOf(property?.predicate);
  const changes = end.changes.filter(c => relevant.has(c.variable)).map(c =>
    `${name(c.variable)} ${formatValue(c.before)} → ${formatValue(c.after)}`);
  const transition = end.transition?.name ?? end.transitionId ?? "без названия";
  return <>
    <p className="msg__lead">{property?.name ?? result.property_id}</p>
    <span className="msg__facts">
      {index === 0 ? "Нарушение в начальном состоянии" : `Шаг ${index} · ${transition}`}
    </span>
    {changes.length > 0 && <p className="conversation-delta">{changes.join(" · ")}</p>}
    {index > 0 && <details className="conversation-disclosure">
      <summary>Как возникло нарушение</summary>
      <ol className="conversation-steps">
        {steps.slice(1, index + 1).map(s => <li key={s.number}>{s.transition?.name ?? s.transitionId}</li>)}
      </ol>
      {end.transition && <div className="conversation-reason">
        <span>Условие действия «{transition}»</span>
        <strong>{readableCondition(end.transition.guard, name)}</strong>
        {guardFacts(steps, index).map(f => <span key={f.variable}>
          {name(f.variable)} — {formatValue(f.value)}
          {f.keptBy.length > 0 && <> после «{f.keptBy.map(s => s.transition?.name ?? s.transitionId).join("», «")}»</>}
        </span>)}
      </div>}
    </details>}
  </>;
}

/** Chat links always restore the report and the matching version together. */
export function CheckCard({ check, version, modelName, context, onCancel }: CheckCardProps) {
  const bound = boundResults(check, version.id, version.spec_hash);
  const results = bound.own;
  const total = version.spec.properties.length;
  const summary = checkSummary(check, version, results);
  const running = summary.tone === "pending";
  const unlinked = unlinkedRequirementIds(version.spec);
  const violated = results.find(r => r.status === "PROPERTY_VIOLATED" && r.trace.length > 0 && !legacyConfigCollision(r, version));
  const first = violated ?? results.find(r => r.status !== "PROPERTY_HOLDS") ?? results[0];
  const title = `Проверка ${modelName ? "«" + modelName + "» · " : ""}версии ${version.number}`;
  const show = (propertyId: string) => context.openLocation({
    modelId: version.model_id, version: version.number, check: check.runId,
    property: propertyId, step: undefined, view: "check",
  });
  const resultRows = <ul className="conversation-properties">
    {results.map(r => {
      const legacy = legacyConfigCollision(r, version);
      const tone = legacy ? RECHECK.tone : statusInfo(r.status).tone;
      return <li key={r.property_id}>
        <button type="button" className="conversation-result" data-tone={tone} onClick={() => show(r.property_id)}>
          {tone === "holds" ? <Check size={16}/> : <Alert size={16}/>}
          <span>{version.spec.properties.find(p => p.id === r.property_id)?.name ?? r.property_id}
            <small>{legacy ? RECHECK.label : coverage(r)}</small>
          </span>
          <ChevronRight size={16}/>
        </button>
      </li>;
    })}
  </ul>;
  const failed = check.failure || check.run?.state === "failed" || check.run?.state === "cancelled";
  return (
    <AgentBlock report time={clock(check.startedAt)}>
      <div className="conversation-verdict">
        <span>{title}</span>
        {first && !running && !failed && <strong data-tone={summary.tone}>
          {summary.tone === "holds" ? `Подтверждено ${total} из ${total}` : summary.label}
        </strong>}
      </div>
      {running && (
        <p className="quiet" role="status">
          <span className="spinner" aria-hidden="true" />
          {summary.label}
          {check.run && (check.run.state === "queued" || check.run.state === "running") && (
            <button type="button" className="button button--small button--ghost" onClick={onCancel} disabled={check.cancelRequested}>
              <Stop size={13} /> Остановить
            </button>
          )}
        </p>
      )}
      {running && check.cancelError != null && <ErrorNotice error={check.cancelError} title="Не удалось остановить проверку" />}
      {failed && <p className="small">{check.failure?.code === "CANCELLED" || check.run?.state === "cancelled" ?
        "Проверка остановлена" : check.failure?.message || "Проверка не выполнена"}</p>}
      {check.resultsError != null && <ErrorNotice error={check.resultsError} title="Отчёт не загружен" />}
      {!first && !running && !failed && check.resultsError == null && !bound.foreign &&
        <p className="quiet">{check.resultsLoading ? "Загрузка результатов…" : "Нет результатов для этой версии"}</p>}
      {bound.foreign > 0 && <p className="warn-text">Часть данных относится к другой версии и скрыта.</p>}
      {results.some(r => r.mode === "test") && <p className="warn-text">Тестовые данные без запуска TLC.</p>}
      {first && !running && <>
        {unlinked.length > 0 && (
          <p className="small tone--incomplete">Требования без связи с моделью — {unlinked.length} из {version.spec.requirements.length}. Проверка их не охватывает.</p>
        )}
        {violated && <Counterexample result={violated} version={version}/>}
        {violated || results.length > 4
          ? <details className="conversation-disclosure"><summary>{results.length < total ? "Правила запуска" : "Все правила"} · {results.length}</summary>{resultRows}</details>
          : resultRows}
        <div className="msg__links">
          <button type="button" className="text-link" onClick={() => show(first.property_id)}>
            {violated ? "Показать сценарий" : "Открыть результаты"} <ChevronRight size={16}/>
          </button>
        </div>
      </>}
    </AgentBlock>
  );
}

export function requirementIndexFor(version: ModelVersion | null) {
  return version ? indexRequirements(version.spec.requirements, version.spec.sources) : null;
}
