import { useState } from "react";
import type { ReactNode } from "react";
import type {
  BehavioralModel,
  Transition,
  Value,
} from "../../contracts/model";
import { formatExpression, formatValue } from "../../dsl/expression-text";
import { readableCondition, readableEffects, requirementLabel } from "../../dsl/readable";
import { cx } from "../../ui/cx";
import { CloseIcon, CopyIcon, PencilIcon } from "../../ui/icons";
import { formatEffects } from "../draft";
import type { GraphSelection } from "../flow-elements";
import type { StateProjection } from "../projection";
import { pathTo } from "../reachable";
import type { Reachability } from "../reachable";
import type { AnalyzedStep, TraceAnalysis } from "../trace";

function RequirementList({
  model,
  ids,
  onSelect,
}: {
  model: BehavioralModel;
  ids: string[];
  onSelect?: ((id: string) => void) | undefined;
}) {
  if (ids.length === 0) return null;
  return (
    <ul className="pv-reqs">
      {ids.map((id) => {
        const requirement = model.requirements.find((item) => item.id === id);
        return (
          <li key={id}>
            {onSelect ? (
              <button
                type="button"
                className="pv-req-code"
                onClick={() => onSelect(id)}
              >
                {requirementLabel(model, id)}
              </button>
            ) : (
              <span className="pv-req-code">{requirementLabel(model, id)}</span>
            )}
            <span className="pv-req-text">
              {requirement?.text ?? "Требования нет в этой версии"}
              {requirement && (
                <small className="pv-muted">
                  {requirement.source_refs.map((ref, i) => (
                    <span key={i}>
                      {ref.quote ? ` «${ref.quote}»` : ""}
                    </span>
                  ))}
                </small>
              )}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="pv-row">
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function stageName(projection: StateProjection, id: string): string {
  return projection.nodes.find((node) => node.id === id)?.label ?? id;
}

function join(names: string[]): string {
  return names.map((name) => `«${name}»`).join(", затем ");
}

/** Состояние на схеме: как в него попасть и что из него можно сделать. */
export function NodeInspector({
  model,
  projection,
  reach,
  nodeId,
  onSelect,
  onClose,
  editSlot,
}: {
  model: BehavioralModel;
  projection: StateProjection;
  reach: Reachability | null;
  nodeId: string;
  onSelect: (selection: GraphSelection) => void;
  onClose: () => void;
  editSlot?: ReactNode;
}) {
  const node = projection.nodes.find((item) => item.id === nodeId);
  if (!node) return null;
  const byId = new Map(model.transitions.map((transition) => [transition.id, transition]));
  const nameOf = (id: string) => byId.get(id)?.name ?? id;
  const outgoing = projection.edges.filter((edge) => edge.source === nodeId);
  const path = reach && !node.outOfDomain ? pathTo(reach, node.values) : null;
  const sources = [...new Set(projection.edges
    .filter((edge) => edge.target === nodeId && !edge.selfLoop)
    .map((edge) => nameOf(edge.transitionId)))];
  return (
    <section className="pv-inspector__card" aria-label={`Состояние ${node.label}`}>
      <header className="pv-inspector__head">
        <h3>{node.initial ? "Начало процесса" : node.rows.length ? "Выбранное состояние" : node.label}</h3>
        <button
          type="button"
          className="pv-icon-button"
          onClick={onClose}
          aria-label="Закрыть"
        >
          <CloseIcon />
        </button>
      </header>
      {node.outOfDomain ? (
        <p className="pv-state-text">
          Действие записывает значение, которого нет в списке допустимых. Такую модель проверка отклонит.
        </p>
      ) : (
        <dl className="pv-rows">
          {!node.initial && (
            <Row label="Как сюда попасть">
              {path ? join(path.map(nameOf)) : sources.map((name) => `«${name}»`).join(" или ") || "Никак"}
            </Row>
          )}
          <Row label="Что можно сделать">
            {outgoing.length === 0 ? "Ничего, процесс закончен" : (
              <ul className="pv-actions">
                {outgoing.map((edge) => {
                  const transition = byId.get(edge.transitionId);
                  const idle = edge.selfLoop && projection.hiddenVariables.length === 0;
                  return (
                    <li key={edge.id}>
                      <button
                        type="button"
                        className="pv-link-button"
                        onClick={() =>
                          onSelect({ kind: "transition", transitionId: edge.transitionId, edgeId: edge.id })
                        }
                      >
                        {nameOf(edge.transitionId)}
                      </button>
                      {idle
                        ? ", состояние не изменится"
                        : transition && `. Станет: ${readableEffects(model, transition.effects).join(", ") || "без изменений"}`}
                      {edge.guardResidual && `. Нужно: ${readableCondition(model, edge.guardResidual)}`}
                    </li>
                  );
                })}
              </ul>
            )}
          </Row>
        </dl>
      )}
      {editSlot}
    </section>
  );
}

export function TransitionInspector({
  model,
  projection,
  transition,
  edgeId,
  trace,
  onClose,
  onEdit,
  onRequirementSelect,
}: {
  model: BehavioralModel;
  projection: StateProjection | null;
  transition: Transition;
  edgeId: string | null;
  trace: TraceAnalysis | null;
  onClose: () => void;
  onEdit?: (() => void) | undefined;
  onRequirementSelect?: ((id: string) => void) | undefined;
}) {
  const edge =
    edgeId && projection
      ? (projection.edges.find((item) => item.id === edgeId) ?? null)
      : null;
  const usedAt =
    trace?.steps
      .filter((step) => step.transitionId === transition.id)
      .map((step) => step.index) ?? [];
  const neverEnabled =
    projection?.neverEnabled.includes(transition.id) ?? false;
  return (
    <section
      className="pv-inspector__card"
      aria-label={`Переход ${transition.name}`}
    >
      <header className="pv-inspector__head">
        <h3>
          Переход «{transition.name}»{" "}
          <span className="pv-muted pv-mono">{transition.id}</span>
        </h3>
        {onEdit && (
          <button
            type="button"
            className="pv-button pv-button--quiet"
            onClick={onEdit}
          >
            <PencilIcon /> Изменить
          </button>
        )}
        <button
          type="button"
          className="pv-icon-button"
          onClick={onClose}
          aria-label="Закрыть"
        >
          <CloseIcon />
        </button>
      </header>
      <dl className="pv-rows">
        <Row label="Условие">
          <code className="pv-code-block">
            {formatExpression(transition.guard)}
          </code>
        </Row>
        {edge && projection && (
          <Row label="Эта стрелка">
            <span>
              {stageName(projection, edge.source)} →{" "}
              {edge.selfLoop
                ? "тот же этап"
                : stageName(projection, edge.target)}
              {edge.guardResidual ? (
                <>
                  , только если{" "}
                  <code>{formatExpression(edge.guardResidual)}</code>
                </>
              ) : (
                ", условие выполнено на этом этапе"
              )}
              {Object.keys(edge.effectResiduals).length > 0 && (
                <>
                  ; этап вычисляется:{" "}
                  <code>
                    {Object.entries(edge.effectResiduals)
                      .map(
                        ([variable, value]) =>
                          `${variable} := ${formatExpression(value)}`,
                      )
                      .join("; ")}
                  </code>
                </>
              )}
            </span>
          </Row>
        )}
        {neverEnabled && (
          <Row label="На графе">
            Условие ложно на каждом этапе текущей проекции, поэтому стрелки нет.
          </Row>
        )}
        <Row label="Эффекты">
          <code className="pv-code-block">
            {formatEffects(transition.effects)}
          </code>
        </Row>
        <Row label="Требования">
          <RequirementList
            model={model}
            ids={transition.requirement_ids}
            onSelect={onRequirementSelect}
          />
        </Row>
        {usedAt.length > 0 && (
          <Row label="В трассе">шаг {usedAt.join(", ")}</Row>
        )}
      </dl>
    </section>
  );
}

function valueText(value: Value | undefined): string {
  return value === undefined ? "—" : formatValue(value);
}

export function StepState({
  model,
  analysis,
  step,
  total,
}: {
  model: BehavioralModel;
  analysis: TraceAnalysis;
  step: AnalyzedStep;
  total: number;
}) {
  const [copied, setCopied] = useState(false);
  const names = new Map(
    model.transitions.map((transition) => [transition.id, transition.name]),
  );
  const property = analysis.property;
  const isFocus = analysis.focusIndex === step.index;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(step.state, null, 2));
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch {
      setCopied(false);
    }
  };
  return (
    <section
      className={cx(
        "pv-inspector__card",
        "pv-step",
        isFocus && analysis.role !== "witness" && "is-violation",
      )}
      aria-label="Состояние на шаге трассы"
    >
      <header className="pv-inspector__head">
        <h3>
          {step.index === 0
            ? "Начальное состояние"
            : `Шаг ${step.index}: ${step.transitionName ?? step.transitionId}`}
          <span className="pv-muted">
            {" "}
            · {step.index} из {total}
          </span>
        </h3>
        <button
          type="button"
          className="pv-icon-button"
          onClick={copy}
          aria-label="Скопировать состояние как JSON"
          title="Скопировать JSON"
        >
          <CopyIcon />
        </button>
        <span className="pv-visually-hidden" aria-live="polite">
          {copied ? "Скопировано" : ""}
        </span>
      </header>
      <table className="pv-state-table">
        <thead>
          <tr>
            <th scope="col">Переменная</th>
            <th scope="col">Значение</th>
          </tr>
        </thead>
        <tbody>
          {model.variables.map((variable) => {
            const change = step.changed[variable.id];
            return (
              <tr key={variable.id} className={cx(change && "is-changed")}>
                <th scope="row">
                  <code>{variable.id}</code>{" "}
                  <span className="pv-muted">{variable.name}</span>
                </th>
                <td>
                  <code>{valueText(step.state[variable.id])}</code>
                  {change && (
                    <span className="pv-was">
                      было {formatValue(change[0])}
                    </span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {!step.replay.ok && (
        <p className="pv-alert" role="alert">
          Шаг не согласуется с моделью версии: {step.replay.message}
        </p>
      )}
      <dl className="pv-rows">
        {property && step.predicate !== null && (
          <Row
            label={
              property.kind === "invariant"
                ? "Инвариант"
                : property.kind === "reachable"
                  ? "Цель"
                  : property.kind === "forbidden_state"
                    ? "Запрещено"
                    : "Допустимый конец"
            }
          >
            <code>{formatExpression(property.predicate)}</code> ={" "}
            <code>{String(step.predicate)}</code>
            {isFocus && analysis.role === "counterexample" && (
              <strong className="pv-violation-text"> — нарушение</strong>
            )}
            {isFocus && analysis.role === "witness" && (
              <strong> — цель достигнута</strong>
            )}
          </Row>
        )}
        <Row label="Разрешены">
          {step.enabled.length === 0 ? (
            <span
              className={cx(
                analysis.role === "deadlock" && isFocus && "pv-violation-text",
              )}
            >
              ни один переход
            </span>
          ) : (
            step.enabled.map((id) => names.get(id) ?? id).join(", ")
          )}
        </Row>
      </dl>
    </section>
  );
}
