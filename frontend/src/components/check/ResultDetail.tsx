import type { ElementRef, TraceFocus } from "../../app/workspace";
import type { ModelVersion, PropertyExplanation, VerificationNarrative, VerificationOutcome, VerificationResult } from "../../api/types";
import type { RequirementIndex } from "../../domain/requirements";
import { legacyConfigCollision } from "../../domain/checkHistory";
import { NEXT_STEP, PROPERTY_KIND, statusInfo, statusMeaning } from "../../domain/status";
import { sameJson } from "../../domain/versionDiff";
import { Expr } from "../Expr";
import { RequirementChips } from "../RequirementChips";
import { StatusBadge } from "../StatusBadge";
import { FactualExplanation, TraceView } from "./TraceView";
import { ImageQuote } from "../images/ImageCitation";

export interface Narrative {
  summary: string;
  property: PropertyExplanation;
  question: string | null;
}

/** An agent narrative applies only to the exact same report: same model hash, property and trace. */
export function findNarrative(outcomes: VerificationOutcome[], result: VerificationResult): Narrative | null {
  for (const outcome of [...outcomes].reverse()) {
    const narrative: VerificationNarrative | null = outcome.explanation;
    if (!narrative) continue;
    const match = outcome.report.results.find((r) => r.property_id === result.property_id);
    if (!match || match.spec_hash !== result.spec_hash || match.status !== result.status || !sameJson(match.trace, result.trace)) continue;
    const property = narrative.properties.find((p) => p.property_id === result.property_id);
    if (property) return { summary: narrative.summary, property, question: narrative.question };
  }
  return null;
}

const count = (value: number, one: string, few: string, many: string) => {
  const form = new Intl.PluralRules("ru-RU").select(value);
  return `${value.toLocaleString("ru-RU")} ${form === "one" ? one : form === "few" ? few : many}`;
};

/** The server message starts with the status code; the rest names the action and the value in words. */
function invalidReason(message: string): string {
  const text = message.replace(/^MODEL_INVALID:\s*/, "");
  return `${text.charAt(0).toUpperCase()}${text.slice(1)}${/[.!?]$/.test(text) ? "" : "."}`;
}

function howChecked(result: VerificationResult, unreliable: boolean): string[] {
  const { distinct_states: states, depth, elapsed_seconds: elapsed } = result.statistics;
  const { timeout_seconds: timeout, max_states: max } = result.limits;
  if (!result.executed) return ["Проверка не запускалась.", result.message];
  const lines = [unreliable
    ? "Показатели архивного запуска могут относиться к другому правилу."
    : "Программа TLC начинает с начального состояния, выполняет все разрешённые действия и в каждом новом состоянии проверяет правило."];
  if (states !== null && states !== undefined) {
    lines.push(`${!unreliable && statusInfo(result.status).conclusive && result.trace.length === 0 ? "Просмотрены все состояния процесса" : "Просмотрено состояний"}: ${states.toLocaleString("ru-RU")}.${
      depth ? ` Самое дальнее наступает через ${count(depth, "действие", "действия", "действий")}.` : ""}`);
  }
  if (!statusInfo(result.status).conclusive) {
    lines.push(`Ответ TLC: ${result.message}`, `Проверка останавливается через ${count(timeout, "секунду", "секунды", "секунд")} или на ${max.toLocaleString("ru-RU")} состояниях.`);
  }
  if (elapsed !== null && elapsed !== undefined) lines.push(`Время проверки: ${elapsed.toLocaleString("ru-RU", { maximumFractionDigits: 1 })} с.`);
  return lines;
}

interface Props {
  version: ModelVersion;
  result: VerificationResult;
  focus: TraceFocus | null;
  requirements: RequirementIndex | null;
  narrative: Narrative | null;
  onStep(index: number): void;
  onSelect(element: ElementRef): void;
}

export function ResultDetail({ version, result, focus, requirements, narrative, onStep, onSelect }: Props) {
  const property = version.spec.properties.find((p) => p.id === result.property_id);
  const info = statusInfo(result.status);
  const unreliable = legacyConfigCollision(result, version);
  // A successful run can have no trace-derived references. The property still has its own source links.
  const related = result.related_requirements.length ? result.related_requirements
    : result.version_id === version.id && result.spec_hash === version.spec_hash ? property?.requirement_ids ?? [] : [];

  return (
    <article className="result" aria-labelledby={`result-${result.property_id}`}>
      <header className="result__header">
        <div>
          <h3 id={`result-${result.property_id}`} className="result__title">
            <button type="button" className="link-button" onClick={() => onSelect({ kind: "property", id: result.property_id })}>
              {property?.name ?? result.property_id}
            </button>
          </h3>
          {!property && <p className="result__kind">Такого правила в этой версии нет</p>}
        </div>
        <StatusBadge status={result.status} unreliable={unreliable} />
      </header>

      {property && (
        <p className="result__predicate">
          <span className="muted">{PROPERTY_KIND[property.kind].condition}</span> <Expr value={property.predicate} />
        </p>
      )}

      {unreliable ? <div className="verdict verdict--incomplete">
        <p>В архивном отчёте — «{info.label}». TLC мог проверить другое правило. Откройте более новый отчёт или запустите проверку снова.</p>
      </div> : <div className={`verdict verdict--${info.tone}`}>
        <p>{statusMeaning(result.status, property?.kind)}</p>
        {result.status === "MODEL_INVALID" && <p>{invalidReason(result.message)}</p>}
        {!info.conclusive && NEXT_STEP[result.status] && <p className="verdict__next">{NEXT_STEP[result.status]}</p>}
      </div>}

      {result.mode === "test" && <p className="warn-text">Результат получен тестовой заглушкой без запуска TLC.</p>}

      {focus && focus.steps.length > 0 && (
        <TraceView focus={focus} model={version.spec} requirements={requirements} onStep={onStep} onSelect={onSelect} />
      )}

      {!unreliable && focus && focus.role !== "none" && (
        <section className="result__section" aria-label="Как получен результат">
          <h4>{focus.role === "witness" ? "Путь к цели" : focus.role === "unreachable" ? "Почему цель недостижима" : "Как возникло нарушение"}</h4>
          <FactualExplanation focus={focus} requirements={requirements} />
        </section>
      )}

      {!unreliable && narrative && (
        <section className="result__section narrative" aria-label="Объяснение агента">
          <h4>Объяснение агента</h4>
          <p>{narrative.property.explanation}</p>
          {narrative.property.steps.length > 0 && (
            <ol className="narrative__steps">
              {narrative.property.steps.map((s) => <li key={s.number} value={s.number}>{s.explanation}</li>)}
            </ol>
          )}
          {narrative.property.hypotheses.map((h) => (
            <p key={h} className="hypothesis"><span className="tag tag--hypothesis">Гипотеза</span>{h}</p>
          ))}
          {narrative.question && <p className="narrative__question">{narrative.question}</p>}
        </section>
      )}

      <section className="result__section">
        <h4>Связанные требования</h4>
        {related.length === 0 ? (
          <p className="muted">Связанных требований нет.</p>
        ) : (
          <ul className="req-list">
            {related.map((id) => {
              const requirement = requirements?.byId.get(id);
              const singleQuote = requirement?.source_refs.length === 1 && requirement.source_refs[0]?.quote === requirement.text
                ? requirement.source_refs[0] : undefined;
              return (
                <li key={id}>
                  <RequirementChips ids={[id]} index={requirements} onSelect={(rid) => onSelect({ kind: "requirement", id: rid })} />
                  {singleQuote
                    ? <ImageQuote citation={singleQuote} fallback={<span>{singleQuote.quote}</span>} />
                    : <>
                      <span>{requirement ? requirement.text : <span className="warn-text">нет в каталоге требований этой версии</span>}</span>
                      {requirement?.source_refs.map(ref => <ImageQuote key={`${ref.source_id}:${ref.start}`} citation={ref} fallback={false} />)}
                    </>}
                </li>
              );
            })}
          </ul>
        )}
      </section>

      <details className="result__section result__meta">
        <summary>Как проверялось</summary>
        {howChecked(result, unreliable).map((line) => <p key={line}>{line}</p>)}
      </details>
    </article>
  );
}

