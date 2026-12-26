import { expect, it } from "vitest";
import type { BehavioralModel, Expression } from "../api/types";
import { DemoApi } from "../api/demo";
import { idleActions } from "./idle";
import { readableCondition, readableEffect } from "./readable";

const variable = (name: string): Expression => ({ kind: "variable", name });
const literal = (value: boolean | string | number): Expression => ({ kind: "literal", value });
const names: Record<string, string> = { approved: "Заявка согласована", executed: "Заявка исполнена", count: "Число попыток" };
const name = (id: string) => names[id] ?? id;

it("пишет условия и изменения названиями из модели", () => {
  expect(readableCondition({ kind: "binary", op: "and", left: variable("approved"), right: { kind: "unary", op: "not", operand: variable("executed") } }, name))
    .toBe("Заявка согласована: да и Заявка исполнена: нет");
  expect(readableCondition({ kind: "binary", op: "lt", left: variable("count"), right: literal(3) }, name)).toBe("Число попыток < 3");
  expect(readableEffect("executed", literal(true), name)).toBe("Заявка исполнена: да");
  expect(readableEffect("count", { kind: "binary", op: "add", left: variable("count"), right: literal(1) }, name)).toBe("Число попыток: Число попыток + 1");
});

it("находит действие, условие которого не наступает", async () => {
  const flag = (id: string) => ({ id, name: name(id), domain: { kind: "boolean" }, initial_value: false, requirement_ids: [] });
  const model = {
    variables: [flag("approved"), flag("executed")],
    transitions: [{ id: "execute", name: "Исполнить", guard: variable("approved"), effects: [{ variable: "executed", value: literal(true) }], requirement_ids: [] }],
  } as unknown as BehavioralModel;
  expect(idleActions(model)).toEqual([{ transition: model.transitions[0], missing: [variable("approved")] }]);
  const [demo] = await new DemoApi().listVersions("demo_m_order");
  expect(idleActions(demo!.spec)).toEqual([]);
});
