import type { BehavioralModel, Expression, Transition, Value } from "../api/types";
import { evaluate } from "./expression";

const MAX_STATES = 3000;

const conjuncts = (expression: Expression): Expression[] =>
  expression.kind === "binary" && expression.op === "and"
    ? [...conjuncts(expression.left), ...conjuncts(expression.right)]
    : [expression];

/**
 * Действия, которые не выполняются ни в одном состоянии процесса, и части их
 * условий, которые не наступают никогда. Правило над такой моделью может
 * выполняться только потому, что действия в ней не происходит.
 * Пустой список и тогда, когда модель слишком велика для перебора в браузере.
 */
export function idleActions(model: BehavioralModel): { transition: Transition; missing: Expression[] }[] {
  const key = (state: Record<string, Value>) => JSON.stringify(model.variables.map((v) => state[v.id]));
  const initial = Object.fromEntries(model.variables.map((v) => [v.id, v.initial_value]));
  const states: Record<string, Value>[] = [initial];
  const seen = new Set([key(initial)]);
  const fired = new Set<string>();
  try {
    for (const state of states) {
      for (const transition of model.transitions) {
        if (evaluate(transition.guard, state) !== true) continue;
        fired.add(transition.id);
        const next = { ...state };
        for (const effect of transition.effects) next[effect.variable] = evaluate(effect.value, state);
        if (seen.has(key(next))) continue;
        if (states.length >= MAX_STATES) return [];
        seen.add(key(next));
        states.push(next);
      }
    }
    return model.transitions.filter((t) => !fired.has(t.id)).map((transition) => ({
      transition,
      missing: conjuncts(transition.guard).filter((part) => states.every((state) => evaluate(part, state) !== true)),
    }));
  } catch {
    return [];
  }
}
