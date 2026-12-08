import type { BehavioralModel, Expression, Transition, Value } from "../contracts/model";
import { domainContains, evaluate } from "../dsl/evaluate";
import type { State } from "../dsl/evaluate";

/**
 * Перебор состояний из начального по тем же правилам, что и у TLC: условие и
 * одновременные присваивания. Нужен, чтобы схема показывала только то, что
 * может произойти. Вердикт по правилам по-прежнему даёт проверка.
 */

export const MAX_STATES = 3000;

export type ReachableStep = {
  transitionId: string;
  from: number;
  /** null — присваивание вывело переменную за её область. */
  to: number | null;
};

export type Reachability = {
  states: State[];
  steps: ReachableStep[];
  /** Шаг, которым состояние найдено впервые; у начального null. */
  parent: Array<ReachableStep | null>;
};

/** null — состояний больше предела или модель не вычисляется. */
export function exploreModel(
  model: BehavioralModel,
  limit = MAX_STATES,
): Reachability | null {
  const key = (state: State) =>
    JSON.stringify(model.variables.map((variable) => state[variable.id]));
  const initial: State = Object.fromEntries(
    model.variables.map((variable) => [variable.id, variable.initial_value]),
  );
  const states = [initial];
  const parent: Array<ReachableStep | null> = [null];
  const seen = new Map([[key(initial), 0]]);
  const steps: ReachableStep[] = [];
  try {
    for (let from = 0; from < states.length; from += 1) {
      const state = states[from]!;
      for (const transition of model.transitions) {
        if (evaluate(transition.guard, state) !== true) continue;
        const next: State = { ...state };
        for (const effect of transition.effects)
          next[effect.variable] = evaluate(effect.value, state);
        if (model.variables.some((v) => !domainContains(v.domain, next[v.id]!))) {
          steps.push({ transitionId: transition.id, from, to: null });
          continue;
        }
        const id = key(next);
        let to = seen.get(id);
        const step: ReachableStep = { transitionId: transition.id, from, to: to ?? states.length };
        if (to === undefined) {
          if (states.length >= limit) return null;
          to = states.length;
          seen.set(id, to);
          states.push(next);
          parent.push(step);
        }
        steps.push(step);
      }
    }
  } catch {
    return null;
  }
  return { states, steps, parent };
}

/** Кратчайшая последовательность действий до состояния, подходящего под values. */
export function pathTo(
  reach: Reachability,
  values: Record<string, Value>,
): string[] | null {
  let index = reach.states.findIndex((state) =>
    Object.entries(values).every(([id, value]) => state[id] === value),
  );
  if (index < 0) return null;
  const path: string[] = [];
  for (let step = reach.parent[index]; step; step = reach.parent[index]) {
    path.unshift(step.transitionId);
    index = step.from;
  }
  return path;
}

function conjuncts(expression: Expression): Expression[] {
  return expression.kind === "binary" && expression.op === "and"
    ? [...conjuncts(expression.left), ...conjuncts(expression.right)]
    : [expression];
}

/** Действия, которые ни разу не выполняются, и части их условий, которые не наступают никогда. */
export function idleActions(
  model: BehavioralModel,
  reach: Reachability,
): Array<{ transition: Transition; missing: Expression[] }> {
  const fired = new Set(reach.steps.map((step) => step.transitionId));
  return model.transitions
    .filter((transition) => !fired.has(transition.id))
    .map((transition) => ({
      transition,
      missing: conjuncts(transition.guard).filter((part) =>
        reach.states.every((state) => evaluate(part, state) !== true),
      ),
    }));
}
