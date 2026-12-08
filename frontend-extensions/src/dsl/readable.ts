import type {
  Assignment,
  BehavioralModel,
  BinaryOp,
  Expression,
  Value,
  Variable,
} from "../contracts/model";

/** Запись условий и изменений словами: вместо идентификаторов — названия из модели. */

type Names = Pick<BehavioralModel, "variables">;

export function readableValue(value: Value): string {
  if (typeof value === "boolean") return value ? "да" : "нет";
  return String(value);
}

const SYMBOL: Partial<Record<BinaryOp, string>> = {
  eq: "=", ne: "≠", lt: "<", le: "≤", gt: ">", ge: "≥", add: "+", sub: "−", mul: "×",
};

function find(model: Names, expression: Expression): Variable | undefined {
  return expression.kind === "variable"
    ? model.variables.find((item) => item.id === expression.name)
    : undefined;
}

function term(model: Names, expression: Expression): string {
  if (expression.kind === "literal") return readableValue(expression.value);
  if (expression.kind === "variable")
    return find(model, expression)?.name ?? expression.name;
  if (expression.kind === "unary" && expression.op === "neg")
    return `−${term(model, expression.operand)}`;
  if (expression.kind === "binary" && ["add", "sub", "mul"].includes(expression.op)) {
    const wrap = (item: Expression) =>
      item.kind === "binary" ? `(${term(model, item)})` : term(model, item);
    return `${wrap(expression.left)} ${SYMBOL[expression.op]} ${wrap(expression.right)}`;
  }
  return `(${readableCondition(model, expression)})`;
}

export function readableCondition(model: Names, expression: Expression): string {
  if (expression.kind === "literal")
    return expression.value === true ? "всегда" : "никогда";
  if (expression.kind === "variable")
    return `${term(model, expression)}: да`;
  if (expression.kind === "unary") {
    if (expression.op === "neg") return term(model, expression);
    const { operand } = expression;
    return operand.kind === "variable"
      ? `${term(model, operand)}: нет`
      : `неверно, что (${readableCondition(model, operand)})`;
  }
  const { op, left, right } = expression;
  if (op === "and" || op === "or") {
    const side = (item: Expression) => {
      const text = readableCondition(model, item);
      return item.kind === "binary" && ["and", "or", "implies"].includes(item.op) && item.op !== op
        ? `(${text})`
        : text;
    };
    return `${side(left)} ${op === "and" ? "и" : "или"} ${side(right)}`;
  }
  if (op === "implies")
    return `если (${readableCondition(model, left)}), то (${readableCondition(model, right)})`;
  if ((op === "eq" || op === "ne") && left.kind === "variable" && right.kind === "literal") {
    const name = term(model, left);
    if (typeof right.value === "boolean")
      return `${name}: ${readableValue(right.value === (op === "eq"))}`;
    return `${name}: ${op === "eq" ? "" : "не "}${readableValue(right.value)}`;
  }
  return `${term(model, left)} ${SYMBOL[op] ?? op} ${term(model, right)}`;
}

export function readableEffects(model: Names, effects: Assignment[]): string[] {
  return effects.map(({ variable, value }) => {
    const name = model.variables.find((item) => item.id === variable)?.name ?? variable;
    const logical = value.kind === "unary" ? value.op === "not"
      : value.kind === "binary" && !["add", "sub", "mul"].includes(value.op);
    return logical
      ? `${name}: да, если (${readableCondition(model, value)})`
      : `${name}: ${term(model, value)}`;
  });
}

/** Порядковый код требования: R1, R2… Такие же коды показывает ядро. */
export function requirementLabel(
  model: Pick<BehavioralModel, "requirements">,
  id: string,
): string {
  if (/^R\d+$/.test(id)) return id;
  const index = model.requirements.findIndex((item) => item.id === id);
  return index < 0 ? id : `R${index + 1}`;
}
