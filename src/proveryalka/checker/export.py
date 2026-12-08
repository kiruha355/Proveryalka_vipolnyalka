"""Спецификация TLA+ версии модели в виде файлов, которые запускаются без Проверялки."""
from ..behavior.contracts import Variable
from ..codegen.pyexpr import markdown as cell, one_line
from .spec import MODULE, TYPE_OK, generate
from .tla import property_name, transition_name, variable_name


KINDS = {
    "invariant": "условие выполняется в каждом состоянии",
    "forbidden_state": "запрещённое состояние не наступает",
    "deadlock_free": "процесс не останавливается раньше допустимого конца",
    "reachable": "цель достижима",
}


def config(names):
    # Остановка процесса проверяется отдельным правилом модели, встроенная проверка TLC выключена.
    return "\n".join(["SPECIFICATION Spec", "CHECK_DEADLOCK FALSE", *(f"INVARIANT {name}" for name in (TYPE_OK, *names))]) + "\n"


def readme(model, number, goals):
    labels = {item.id: f"R{index}" for index, item in enumerate(model.requirements, 1)}

    def refs(item):
        return ", ".join(labels[i] for i in item.requirement_ids if i in labels)

    lines = [
        f"# {cell(model.name)}", "",
        f"Спецификация TLA+ построена по версии {number} модели в Проверялке.", "",
        "## Запуск", "",
        "Нужны Java 11 или новее и [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases).", "",
        "```sh", f"java -cp tla2tools.jar tlc2.TLC -config {MODULE}.cfg {MODULE}.tla", "```", "",
        "Сообщение `No error has been found` означает, что все правила из файла настроек выполняются. "
        "При нарушении TLC печатает последовательность состояний, которая к нему приводит.", "",
    ]
    if goals:
        lines += ["Достижимость целей проверяется отдельными запусками:", "", "```sh",
                  *(f"java -cp tla2tools.jar tlc2.TLC -config {name} {MODULE}.tla" for name in goals), "```", "",
                  "В этих запусках `Invariant … is violated` означает, что цель достижима, и TLC показывает путь к ней.", ""]
    lines += ["## Обозначения", "", "| Имя в TLA+ | Что означает | Требования |", "|---|---|---|"]
    lines += [f"| `{variable_name(v.id)}` | {cell(v.name)} | {refs(v)} |" for v in model.variables]
    lines += [f"| `{transition_name(t.id)}` | Действие «{cell(t.name)}» | {refs(t)} |" for t in model.transitions]
    lines += [f"| `{property_name(p.id)}` | Правило «{cell(p.name)}»: {KINDS[p.kind]} | {refs(p)} |" for p in model.properties]
    lines += ["", "## Требования", "", *(f"- {labels[r.id]}. {cell(r.text)}" for r in model.requirements)]
    return "\n".join(lines) + "\n"


def export_specification(model, number):
    texts = {item.id: (f"R{index}", item.text) for index, item in enumerate(model.requirements, 1)}

    def notes(item):
        if isinstance(item, Variable):
            return [f"{variable_name(item.id)}: {one_line(item.name)}"]
        return [f"{label}. {one_line(text, 1000)}" for label, text in (texts[i] for i in item.requirement_ids if i in texts)]

    spec = generate(model, comment=f"{one_line(model.name)}, версия {number}", notes=notes)
    goals = {f"Goal_{prop.id}.cfg": prop for prop in model.properties if prop.kind == "reachable"}
    rules = [property_name(prop.id) for prop in model.properties if prop.kind != "reachable"]
    files = [
        (f"{MODULE}.tla", spec.text, "Состояния, действия и правила модели на языке TLA+."),
        (f"{MODULE}.cfg", config(rules), "Настройки TLC: какие правила проверять."),
        *((name, config([property_name(prop.id)]), f"Настройки TLC для цели «{one_line(prop.name)}».") for name, prop in goals.items()),
        ("README.md", readme(model, number, list(goals)), "Как запустить проверку и что означают имена."),
    ]
    return [{"path": path, "content": content, "explanation": explanation} for path, content, explanation in files]
