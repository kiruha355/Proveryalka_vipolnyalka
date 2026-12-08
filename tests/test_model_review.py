import pytest

from proveryalka.behavior import BehavioralModel
from proveryalka.behavior.review import remarks
from proveryalka.checker.spec import generate


def var(name):
    return {"kind": "variable", "name": name}


def lit(value):
    return {"kind": "literal", "value": value}


def op(name, left, right):
    return {"kind": "binary", "op": name, "left": left, "right": right}


def eq(name, value):
    return op("eq", var(name), lit(value))


def event(identifier, guard, **effects):
    return {"id": identifier, "name": identifier, "requirement_ids": ["r"], "guard": guard,
            "effects": [{"variable": key, "value": lit(value)} for key, value in effects.items()]}


def rule(identifier, predicate, kind="invariant"):
    return {"id": identifier, "name": identifier, "requirement_ids": ["r"], "kind": kind, "predicate": predicate, "explanation": identifier}


def build(events, rules):
    return BehavioralModel.model_validate({
        "schema_version": "1.0", "name": "Процесс", "sources": [{"id": "s", "session_id": "x", "text": "Текст"}],
        "requirements": [{"id": "r", "text": "Текст", "source_refs": [{"source_id": "s", "quote": "Текст", "start": 0, "end": 5}]}],
        "variables": [
            {"id": "status", "name": "Статус", "requirement_ids": ["r"], "initial_value": "a",
             "domain": {"kind": "enum", "values": ["a", "b", "c"]}},
            {"id": "ready", "name": "Готово", "requirement_ids": ["r"], "initial_value": False, "domain": {"kind": "boolean"}},
        ],
        "transitions": events, "properties": rules,
    })


PREPARE = event("prepare", eq("status", "a"), ready=True, status="b")
FINISH = event("finish", eq("status", "b"), status="c")


def test_sound_model_has_no_remarks():
    model = build([PREPARE, FINISH], [
        rule("order", op("implies", eq("status", "c"), var("ready"))),
        rule("goal", eq("status", "c"), "reachable"),
    ])
    assert remarks(model) == []


def test_real_violation_on_one_of_paths_is_left_to_the_checker():
    skip = event("skip", eq("status", "a"), status="b")
    model = build([PREPARE, skip, FINISH], [rule("order", op("implies", eq("status", "c"), var("ready")))])
    assert remarks(model) == []


@pytest.mark.parametrize("rules, expected", [
    ([rule("p", lit(True))], "всегда равен True"),
    ([rule("p", op("implies", eq("status", "c"), op("ne", var("status"), lit("a"))))], "всегда равен True"),
    ([rule("p", op("and", eq("status", "c"), op("ne", var("status"), lit("b"))), "forbidden_state")], "ни на что не влияет"),
    ([rule("p", eq("status", "c"), "forbidden_state")], "нарушает правило p при каждом выполнении"),
])
def test_rule_that_checks_nothing_or_contradicts_an_action_is_reported(rules, expected):
    assert expected in "; ".join(remarks(build([PREPARE, FINISH], rules)))


def test_action_that_never_runs_is_reported():
    model = build([event("finish", var("ready"), status="c"), event("start", eq("status", "a"), status="b")], [])
    assert [remark.split(":")[0] for remark in remarks(model)] == [
        "переменную ready не меняет ни одно действие, поэтому условие в finish постоянно",
        "действие finish не может выполниться ни в одном состоянии"]


def test_rule_without_variables_is_a_state_formula():
    text = generate(build([PREPARE], [rule("p", lit(False)), rule("q", lit(True), "forbidden_state")])).text
    assert "p_p == (FALSE /\\ vars = vars)" in text and "p_q == ~(TRUE /\\ vars = vars)" in text


def test_counter_without_a_stop_is_reported():
    def counter(guard, rules):
        model = build([], rules).model_dump()
        model["variables"].append({"id": "days", "name": "Дни", "requirement_ids": ["r"], "initial_value": 0,
                                   "domain": {"kind": "integer", "minimum": 0, "maximum": 3}})
        model["transitions"] = [{"id": "day", "name": "День", "requirement_ids": ["r"], "guard": guard,
                                 "effects": [{"variable": "days", "value": op("add", var("days"), lit(1))}]}]
        return remarks(BehavioralModel.model_validate(model))

    assert counter(op("lt", var("days"), lit(3)), []) == []
    assert "выводит days за domain" in counter(lit(True), [])[0]
