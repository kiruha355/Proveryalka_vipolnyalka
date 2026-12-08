import type { BehavioralModel } from "../../contracts/model";
import { readableCondition, readableEffects, requirementLabel } from "../../dsl/readable";
import { cx } from "../../ui/cx";
import type { GraphSelection } from "../flow-elements";
import type { TraceAnalysis } from "../trace";

/**
 * Действия модели в порядке DSL. Подходит для чтения с клавиатуры и экранного
 * диктора и для моделей, где схема перегружена.
 */
export function TransitionTable({
  model,
  idle,
  selection,
  trace,
  onSelect,
}: {
  model: BehavioralModel;
  /** Действия, которые ни разу не выполняются. */
  idle: Set<string>;
  selection: GraphSelection | null;
  trace: TraceAnalysis | null;
  onSelect: (selection: GraphSelection) => void;
}) {
  const texts = new Map(model.requirements.map((item) => [item.id, item.text]));
  return (
    <div className="pv-table-wrap">
      <table className="pv-table">
        <caption className="pv-visually-hidden">Действия модели {model.name}</caption>
        <thead>
          <tr>
            <th scope="col">Действие</th>
            <th scope="col">Когда возможно</th>
            <th scope="col">Что станет</th>
            <th scope="col">Требования</th>
            {trace && <th scope="col">Шаг примера</th>}
          </tr>
        </thead>
        <tbody>
          {model.transitions.map((transition) => {
            const selected =
              selection?.kind === "transition" &&
              selection.transitionId === transition.id;
            const steps =
              trace?.steps
                .filter((step) => step.transitionId === transition.id)
                .map((step) => step.index) ?? [];
            return (
              <tr
                key={transition.id}
                className={cx(selected && "is-selected", steps.length > 0 && "is-trace")}
                aria-selected={selected}
              >
                <th scope="row">
                  <button
                    type="button"
                    className="pv-table__select"
                    onClick={() =>
                      onSelect({ kind: "transition", transitionId: transition.id, edgeId: null })
                    }
                  >
                    {transition.name}
                  </button>
                </th>
                <td>
                  {readableCondition(model, transition.guard)}
                  {idle.has(transition.id) && (
                    <p className="pv-violation-text">Это условие никогда не наступает.</p>
                  )}
                </td>
                <td>
                  {readableEffects(model, transition.effects).map((line) => <p key={line}>{line}</p>)}
                </td>
                <td>
                  {transition.requirement_ids.map((id) => (
                    <p key={id}>{requirementLabel(model, id)}. {texts.get(id) ?? "Требования нет в этой версии"}</p>
                  ))}
                </td>
                {trace && <td>{steps.join(", ")}</td>}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
