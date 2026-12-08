import type { BinaryOp, Expression, Value } from "../api/types";
import { formatValue } from "./expression";

/** Условия и изменения словами: вместо идентификаторов стоят названия из модели. */
export type NameOf = (variable: string) => string;

const SYMBOL: Partial<Record<BinaryOp, string>> = {
  eq: "=", ne: "≠", lt: "<", le: "≤", gt: ">", ge: "≥", add: "+", sub: "−", mul: "×",
};
const ARITHMETIC: BinaryOp[] = ["add", "sub", "mul"];
const LOGICAL: BinaryOp[] = ["and", "or", "implies"];

function term(expression: Expression, name: NameOf): string {
  if (expression.kind === "literal") return formatValue(expression.value);
  if (expression.kind === "variable") return name(expression.name);
  if (expression.kind === "unary" && expression.op === "neg") return `−${term(expression.operand, name)}`;
  if (expression.kind === "binary" && ARITHMETIC.includes(expression.op)) {
    const wrap = (item: Expression) => (item.kind === "binary" ? `(${term(item, name)})` : term(item, name));
    return `${wrap(expression.left)} ${SYMBOL[expression.op]} ${wrap(expression.right)}`;
  }
  return `(${readableCondition(expression, name)})`;
}

export function readableCondition(expression: Expression, name: NameOf): string {
  if (expression.kind === "literal") return expression.value === true ? "всегда" : "никогда";
  if (expression.kind === "variable") return `${name(expression.name)}: да`;
  if (expression.kind === "unary") {
    if (expression.op === "neg") return term(expression, name);
    const { operand } = expression;
    return operand.kind === "variable" ? `${name(operand.name)}: нет` : `неверно, что (${readableCondition(operand, name)})`;
  }
  const { op, left, right } = expression;
  if (op === "and" || op === "or") {
    const side = (item: Expression) => {
      const text = readableCondition(item, name);
      return item.kind === "binary" && LOGICAL.includes(item.op) && item.op !== op ? `(${text})` : text;
    };
    return `${side(left)} ${op === "and" ? "и" : "или"} ${side(right)}`;
  }
  if (op === "implies") return `если (${readableCondition(left, name)}), то (${readableCondition(right, name)})`;
  if ((op === "eq" || op === "ne") && left.kind === "variable" && right.kind === "literal") {
    const value: Value = right.value;
    return typeof value === "boolean"
      ? `${name(left.name)}: ${formatValue(value === (op === "eq"))}`
      : `${name(left.name)}: ${op === "eq" ? "" : "не "}${formatValue(value)}`;
  }
  return `${term(left, name)} ${SYMBOL[op] ?? op} ${term(right, name)}`;
}

export function readableEffect(variable: string, value: Expression, name: NameOf): string {
  const logical = value.kind === "unary" ? value.op === "not" : value.kind === "binary" && !ARITHMETIC.includes(value.op);
  return logical
    ? `${name(variable)}: да, если (${readableCondition(value, name)})`
    : `${name(variable)}: ${term(value, name)}`;
}
