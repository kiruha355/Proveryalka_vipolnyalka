import { useContext } from "react";
import { WorkspaceContext } from "../app/workspace";
import type { Expression, Value } from "../api/types";
import { formatValue } from "../domain/expression";
import { readableCondition, readableEffect, type NameOf } from "../domain/readable";

/** Названия признаков выбранной версии; неизвестный идентификатор остаётся как есть. */
export function useVariableName(): NameOf {
  const variables = useContext(WorkspaceContext)?.version?.spec.variables;
  return (id) => variables?.find((item) => item.id === id)?.name ?? id;
}

export function Expr({ value }: { value: Expression | null | undefined }) {
  const name = useVariableName();
  if (!value) return <span className="muted">не задано</span>;
  return <span className="expr">{readableCondition(value, name)}</span>;
}

export function Effect({ variable, value }: { variable: string; value: Expression }) {
  return <span className="expr">{readableEffect(variable, value, useVariableName())}</span>;
}

export function VariableName({ id }: { id: string }) {
  return <>{useVariableName()(id)}</>;
}

export function Val({ value }: { value: Value | null | undefined }) {
  if (value === undefined || value === null) return <span className="muted" title="Значение неизвестно">—</span>;
  return <span className={`val val--${typeof value}`}>{formatValue(value)}</span>;
}
