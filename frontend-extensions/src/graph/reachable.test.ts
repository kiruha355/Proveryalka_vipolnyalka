import { describe, expect, it } from "vitest";
import type { BehavioralModel, Expression, Variable } from "../contracts/model";
import { readableCondition, readableEffects, requirementLabel } from "../dsl/readable";
import { defaultProjection, projectReachable } from "./projection";
import { exploreModel, idleActions, pathTo } from "./reachable";

const flag = (id: string, name: string): Variable => ({
  id, name, domain: { kind: "boolean" }, initial_value: false, requirement_ids: ["req_a"],
});
const variable = (name: string): Expression => ({ kind: "variable", name });
const not = (operand: Expression): Expression => ({ kind: "unary", op: "not", operand });
const set = (id: string) => [{ variable: id, value: { kind: "literal" as const, value: true } }];

/** Согласование нигде не наступает: «Исполнить» описано, но никогда не выполняется. */
function request(withApprove = false): BehavioralModel {
  const action = (id: string, name: string, guard: Expression, target: string) => ({
    id, name, guard, effects: set(target), requirement_ids: ["req_b"],
  });
  return {
    schema_version: "1.0",
    name: "Заявка",
    requirements: [
      { id: "req_a", text: "Исполнить можно только согласованную заявку." },
      { id: "req_b", text: "Исполненную заявку отменить нельзя." },
    ],
    variables: [
      flag("approved", "Заявка согласована"),
      flag("executed", "Заявка исполнена"),
      flag("cancelled", "Заявка отменена"),
    ],
    transitions: [
      action("execute", "Исполнить", variable("approved"), "executed"),
      action("cancel", "Отменить", not(variable("executed")), "cancelled"),
      ...(withApprove ? [action("approve", "Согласовать", not(variable("cancelled")), "approved")] : []),
    ],
    properties: [],
  } as unknown as BehavioralModel;
}

describe("что может произойти в модели", () => {
  it("находит только наступающие состояния и называет недостающее условие", () => {
    const model = request();
    const reach = exploreModel(model)!;
    expect(reach.states).toHaveLength(2);
    const idle = idleActions(model, reach);
    expect(idle.map((item) => item.transition.id)).toEqual(["execute"]);
    expect(idle[0]!.missing.map((part) => readableCondition(model, part))).toEqual(["Заявка согласована: да"]);
  });

  it("показывает путь к состоянию", () => {
    const reach = exploreModel(request(true))!;
    expect(pathTo(reach, { executed: true })).toEqual(["approve", "execute"]);
    expect(pathTo(reach, { approved: false, executed: true, cancelled: false })).toBeNull();
    expect(idleActions(request(true), reach)).toEqual([]);
  });

  it("отказывается, когда состояний больше предела", () => {
    expect(exploreModel(request(true), 2)).toBeNull();
  });

  it("на схеме небольшой модели все признаки и ни одного недостижимого состояния", () => {
    const model = request();
    const reach = exploreModel(model)!;
    const ids = defaultProjection(model, 150, reach);
    expect(ids).toEqual(["approved", "executed", "cancelled"]);
    const result = projectReachable(model, ids, reach);
    if (!result.ok) throw new Error(result.reason);
    expect(result.projection.nodes).toHaveLength(2);
    expect(result.projection.nodes[0]).toMatchObject({ initial: true });
    expect(result.projection.nodes[0]!.rows).toContainEqual({ name: "Заявка согласована", value: "нет" });
    expect(result.projection.neverEnabled).toEqual(["execute"]);
    expect(result.projection.edges.every((edge) => edge.guardResidual === null)).toBe(true);
  });
});

describe("запись словами", () => {
  const model = request();
  it("условия и изменения читаются без идентификаторов", () => {
    const both: Expression = { kind: "binary", op: "and", left: variable("approved"), right: not(variable("cancelled")) };
    expect(readableCondition(model, both)).toBe("Заявка согласована: да и Заявка отменена: нет");
    expect(readableEffects(model, model.transitions[0]!.effects)).toEqual(["Заявка исполнена: да"]);
  });
  it("код требования совпадает с его местом в списке", () => {
    expect(requirementLabel(model, "req_b")).toBe("R2");
    expect(requirementLabel(model, "R7")).toBe("R7");
  });
});
