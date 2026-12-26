"""Спецификация TLA+ версии модели в виде файлов, которые запускаются без Проверялки."""
from ..behavior.contracts import Variable
from ..codegen.pyexpr import markdown as cell, one_line
from .spec import MODULE, TYPE_OK, generate, property_file_stems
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
    def refs(item):
        return ", ".join(cell(identifier) for identifier in item.requirement_ids)

    lines = [
        f"# {cell(model.name)}", "",
        f"Спецификация TLA+ построена по версии {number} модели в Проверялке.", "",
        "## Запуск", "",
        "Нужны Java 11 или новее и [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases).", "",
        "```sh", f"java -cp tla2tools.jar tlc2.TLC -config {MODULE}.cfg {MODULE}.tla", "```", "",
        ("Сообщение `No error has been found` означает, что все правила из файла настроек выполняются. "
         "При нарушении TLC печатает последовательность состояний, которая к нему приводит."), "",
    ]
    if goals:
        lines += [
            "## Достижимость целей", "",
            "Запустите каждую проверку отдельно и сверьте имя нарушенного инварианта с таблицей.", "",
            "```sh", *(f"java -cp tla2tools.jar tlc2.TLC -config {name} {MODULE}.tla" for name in goals), "```", "",
            "| Файл | Сообщение TLC при достижении цели |", "|---|---|",
            *(f"| `{name}` | `Invariant {property_name(prop.id)} is violated` |" for name, prop in goals.items()), "",
            "Если полный перебор завершился с `No error has been found`, цель недостижима.", "",
            (f"`Invariant {TYPE_OK} is violated` означает выход за допустимые значения переменных. "
             "По этой трассе нельзя судить о достижимости цели. Проверялка дополнительно ищет путь "
             "внутри допустимой области. Исправьте границы или условия переходов и повторите проверку."), "",
        ]
    lines += ["## Обозначения", "", "| Имя в TLA+ | Что означает | Требования |", "|---|---|---|"]
    lines += [f"| `{variable_name(v.id)}` | {cell(v.name)} | {refs(v)} |" for v in model.variables]
    lines += [f"| `{transition_name(t.id)}` | Действие «{cell(t.name)}» | {refs(t)} |" for t in model.transitions]
    lines += [f"| `{property_name(p.id)}` | Правило «{cell(p.name)}»: {KINDS[p.kind]} | {refs(p)} |" for p in model.properties]
    lines += ["", "## Требования", "", *(f"- {cell(r.id)}. {cell(r.text)}" for r in model.requirements)]
    return "\n".join(lines) + "\n"


def export_specification(model, number):
    texts = {item.id: item.text for item in model.requirements}

    def notes(item):
        if isinstance(item, Variable):
            return [f"{variable_name(item.id)}: {one_line(item.name)}"]
        return [f"{identifier}. {one_line(texts[identifier], 1000)}" for identifier in item.requirement_ids]

    spec = generate(model, comment=f"{one_line(model.name)}, версия {number}", notes=notes)
    stems = property_file_stems(model)
    goals = {f"Goal_{stems[prop.id]}.cfg": prop for prop in model.properties if prop.kind == "reachable"}
    rules = [property_name(prop.id) for prop in model.properties if prop.kind != "reachable"]
    files = [
        (f"{MODULE}.tla", spec.text, "Состояния, действия и правила модели на языке TLA+."),
        (f"{MODULE}.cfg", config(rules), "Настройки TLC: какие правила проверять."),
        *((name, config([property_name(prop.id)]), f"Настройки TLC для цели «{one_line(prop.name)}».") for name, prop in goals.items()),
        ("README.md", readme(model, number, goals), "Как запустить проверку и что означают имена."),
    ]
    return [{"path": path, "content": content, "explanation": explanation} for path, content, explanation in files]
