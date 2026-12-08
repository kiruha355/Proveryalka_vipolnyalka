import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { BehavioralModel, Expression, VerificationResult } from "../api/types";
import { DemoApi } from "../api/demo";
import { ResultDetail } from "../components/check/ResultDetail";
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

it("рассказывает о проверке без версии программы и внутренних счётчиков", async () => {
  const api = new DemoApi();
  const version = (await api.listVersions("demo_m_order"))[0]!;
  const [result] = (await api.getCheck((await api.listCheckRuns(version.id))[0]!)).results;
  const holds: VerificationResult = { ...result!, status: "PROPERTY_HOLDS", trace: [],
    statistics: { states_generated: 3, distinct_states: 2, depth: 1, elapsed_seconds: 1.14 } };
  render(<ResultDetail version={version} result={holds} focus={null} requirements={null} narrative={null} onStep={() => {}} onSelect={() => {}} />);
  const how = screen.getByText("Как проверялось").closest("details")!;
  expect(how).toHaveTextContent("Просмотрены все состояния процесса: 2. Самое дальнее наступает через 1 действие.");
  expect(how).toHaveTextContent("Время проверки: 1,1 с.");
  expect(how.textContent).not.toMatch(/rev|jar|лимит/i);
});
