import { useRef, type ReactNode } from "react";
import { useCore } from "../../app/core";
import type { ElementRef } from "../../app/workspace";
import type { WorkspaceViewProps } from "../../app/extensions";
import type { ModelIssue } from "../../api/types";
import { formatDomain } from "../../domain/expression";
import { PROPERTY_KIND } from "../../domain/status";
import { diffModels, sameJson, type ElementChange } from "../../domain/versionDiff";
import { Effect, Expr, Val } from "../Expr";
import { RequirementChips } from "../RequirementChips";
import { useHorizontalScrollCue } from "../ScrollCue";
import { ImageQuote } from "../images/ImageCitation";
import { RepositoryQuote } from "../repositories/RepositoryCitation";

function ScrollableTable({ children }: { children: ReactNode }) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const { canLeft, canRight } = useHorizontalScrollCue(wrapRef);
  return (
    <>
      <div className={`table-scroll${canLeft ? " is-scroll-left" : ""}${canRight ? " is-scroll-right" : ""}`}>
        <div className="table-wrap" ref={wrapRef}>
          {children}
        </div>
      </div>
      {canRight && <span className="table-scroll__hint" aria-hidden="true">Листайте таблицу вправо →</span>}
    </>
  );
}

const SECTION_LABEL: Record<ElementChange["section"], string> = {
  requirements: "Требование", variables: "Признак", transitions: "Действие", properties: "Правило",
};
const FIELD_LABEL: Record<string, string> = {
  guard: "условие", effects: "изменения", predicate: "условие", domain: "область", initial_value: "начальное значение",
  requirement_ids: "требования", name: "название", text: "текст", source_refs: "цитаты", kind: "тип", explanation: "пояснение",
};

function isSelected(selection: ElementRef | null, kind: ElementRef["kind"], id: string) {
  return selection !== null && selection.kind === kind && "id" in selection && selection.id === id;
}

const EMPTY_FIELD: Record<string, string> = {
  domain: "неизвестны возможные значения", initial_value: "неизвестно начальное значение",
  guard: "неизвестно, когда действие доступно", effects: "неизвестно, что меняет действие",
  predicate: "условие правила не записано", approval: "правило предложил агент, подтвердите его в чате",
};

type Named = { id: string; name: string }[];

/** Issues of one element in a single line, with its name in place of the technical path. */
function issueLines(issues: ModelIssue[], names: Named): string[] {
  const lines = new Map<string, string[]>();
  for (const issue of issues) {
    const [, id, field] = issue.path.split(".");
    const name = names.find((item) => item.id === id)?.name;
    const key = name ? `«${name}»` : "";
    lines.set(key, [...(lines.get(key) ?? []), (name && field && EMPTY_FIELD[field]) || issue.message]);
  }
  return [...lines].flatMap(([name, texts]) => name ? [`${name}: ${texts.join("; ")}`] : texts);
}

export function ModelIssues({ issues, missing, names = [] }: { issues: ModelIssue[]; missing: string[]; names?: Named }) {
  if (issues.length === 0 && missing.length === 0) return null;
  return (
    <section className="model-issues" aria-label="Почему модель не собрана">
      <h3>Модель не собрана</h3>
      {missing.length > 0 && (
        <>
          <p>Не хватает сведений:</p>
          <ul>{missing.map((m) => <li key={m}>{m}</li>)}</ul>
        </>
      )}
      {issues.length > 0 && (
        <ul className="issues">
          {issueLines(issues, names).map((line) => <li key={line}>{line}</li>)}
        </ul>
      )}
    </section>
  );
}

export function ModelView({ context }: WorkspaceViewProps) {
  const core = useCore();
  const { version, versions, requirements, selection } = context;
  if (!version) return null;
  const spec = version.spec;
  const parent = version.parent_id ? versions.find((v) => v.id === version.parent_id) : undefined;
  const changes = parent ? diffModels(parent.spec, spec) : [];
  const changedIds = new Set(changes.map((c) => `${c.section}:${c.id}`));
  const select = (element: ElementRef) => context.select(element);
  const req = (ids: string[]) => <RequirementChips ids={ids} index={requirements} onSelect={(id) => select({ kind: "requirement", id })} />;
  const dialogue = core.history?.dialogue;
  const latestAnalysis = dialogue?.analysis.behavior;
  const modelVersions = versions.filter((v) => v.model_id === version.model_id);
  const isLatestVersion = version.id === modelVersions[modelVersions.length - 1]?.id;
  const dialogueModel = core.workspace.dialogue?.model;
  const analyzing = isLatestVersion && core.workspace.activeAgentRun?.run?.state === "running"
    && latestAnalysis && !modelVersions.some((v) => sameJson(v.spec, latestAnalysis));
  const newerVersion = dialogueModel?.model_id === version.model_id && dialogueModel.number > version.number
    ? dialogueModel.number : null;

  return (
    <div className="view model-view">
      {parent && (
        <section className="diff" aria-label={`Изменения относительно версии ${parent.number}`}>
          <h3>Изменения относительно версии {parent.number}</h3>
          {changes.length === 0 ? (
            <p className="muted">Модель совпадает с версией {parent.number}.</p>
          ) : (
            <ul className="diff__list">
              {changes.map((c) => {
                const otherFields = c.fields.filter((f) => !(f === "effects" && c.effects) && !(f === "guard" && c.guard));
                const hasDetails = Boolean(c.effects || c.guard);
                return (
                  <li key={`${c.section}:${c.id}`} className={`diff__item diff__item--${c.change}`}>
                    <span className="diff__kind">{c.change === "added" ? "добавлено" : c.change === "removed" ? "удалено" : "изменено"}</span>
                    {SECTION_LABEL[c.section]} «{c.name}»
                    {c.guard && (
                      <span className="diff__guard">
                        {" "}условие <span className="diff__before">{c.guard.before}</span> → <span className="diff__after">{c.guard.after}</span>
                      </span>
                    )}
                    {c.effects && (
                      <span className="diff__effects">
                        {c.effects.added.map((l) => <span key={`+${l}`}> добавлено «{l}»</span>)}
                        {c.effects.removed.map((l) => <span key={`-${l}`}> убрано «{l}»</span>)}
                      </span>
                    )}
                    {otherFields.length > 0 && (
                      <span className="muted"> — {hasDetails ? "также " : ""}{otherFields.map((f) => FIELD_LABEL[f] ?? f).join(", ")}</span>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      )}
      {(analyzing || newerVersion !== null) && (
        <p className="warn-text" role="note">
          {newerVersion !== null ? `Агент предложил версию ${newerVersion}.` : "Агент уточняет модель."}
        </p>
      )}

      <section className="model-section" aria-labelledby="vars-title">
        <h3 id="vars-title">Признаки и начальное состояние</h3>
        <ScrollableTable>
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Признак</th>
                <th scope="col">Допустимые значения</th>
                <th scope="col">В начале</th>
                <th scope="col">Требования</th>
              </tr>
            </thead>
            <tbody>
              {spec.variables.map((v) => (
                <tr key={v.id} className={`${isSelected(selection.element, "variable", v.id) ? "is-selected" : ""}${changedIds.has(`variables:${v.id}`) ? " is-changed" : ""}`}>
                  <th scope="row">
                    <button type="button" className="link-button" onClick={() => select({ kind: "variable", id: v.id })}>{v.name}</button>
                  </th>
                  <td>{formatDomain(v.domain)}</td>
                  <td><Val value={v.initial_value} /></td>
                  <td>{req(v.requirement_ids)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </ScrollableTable>
      </section>

      <section className="model-section" aria-labelledby="transitions-title">
        <h3 id="transitions-title">Действия</h3>
        {spec.transitions.length === 0 ? <p className="muted">В модели нет действий.</p> : (
          <ScrollableTable>
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Действие</th>
                  <th scope="col">Когда возможно</th>
                  <th scope="col">Что станет</th>
                  <th scope="col">Требования</th>
                </tr>
              </thead>
              <tbody>
                {spec.transitions.map((t) => (
                  <tr key={t.id} className={`${isSelected(selection.element, "transition", t.id) ? "is-selected" : ""}${changedIds.has(`transitions:${t.id}`) ? " is-changed" : ""}`}>
                    <th scope="row">
                      <button type="button" className="link-button" onClick={() => select({ kind: "transition", id: t.id })}>{t.name}</button>
                    </th>
                    <td><Expr value={t.guard} /></td>
                    <td>
                      {t.effects.length === 0 ? <span className="muted">ничего не меняет</span> : (
                        <ul className="effects">
                          {t.effects.map((e) => <li key={e.variable}><Effect variable={e.variable} value={e.value} /></li>)}
                        </ul>
                      )}
                    </td>
                    <td>{req(t.requirement_ids)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </ScrollableTable>
        )}
      </section>

      <section className="model-section" aria-labelledby="props-title">
        <h3 id="props-title">Проверяемые правила</h3>
        {spec.properties.length === 0 ? <p className="muted">В модели нет проверяемых правил.</p> : (
          <ScrollableTable>
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Правило</th>
                  <th scope="col">Условие</th>
                  <th scope="col">Смысл</th>
                  <th scope="col">Требования</th>
                </tr>
              </thead>
              <tbody>
                {spec.properties.map((p) => (
                  <tr key={p.id} className={`${isSelected(selection.element, "property", p.id) ? "is-selected" : ""}${changedIds.has(`properties:${p.id}`) ? " is-changed" : ""}`}>
                    <th scope="row">
                      <button type="button" className="link-button" onClick={() => select({ kind: "property", id: p.id })}>{p.name}</button>
                      {p.origin === "proposal" && (
                        <span className={`tag ${p.approved_by ? "tag--confirmed" : "tag--proposal"}`}>
                          {p.approved_by ? "предложено, подтверждено" : "предложено агентом"}
                        </span>
                      )}
                    </th>
                    <td>{PROPERTY_KIND[p.kind].condition}: <Expr value={p.predicate} /></td>
                    <td>{p.explanation}
                      <details><summary>Откуда правило</summary>
                        {p.origin === "proposal" && <p>{p.approved_by ? "Предположение агента подтверждено:" : "Предположение агента — ожидает подтверждения"}</p>}
                        {p.approved_by && <q>{p.approved_by.quote}</q>}
                        {p.origin !== "proposal" && p.requirement_ids.flatMap(id => spec.requirements.find(r => r.id === id)?.source_refs ?? []).map((ref,i) =>
                          <p key={i}><ImageQuote citation={ref} fallback={<><RepositoryQuote citation={ref} source={spec.sources.find(source => source.id === ref.source_id)} /></>} /></p>)}
                        {p.origin !== "proposal" && p.requirement_ids.length === 0 && <p className="warn-text">Источник правила не указан</p>}
                      </details>
                    </td>
                    <td>{req(p.requirement_ids)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </ScrollableTable>
        )}
      </section>
    </div>
  );
}
