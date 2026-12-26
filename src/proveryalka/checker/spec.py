from collections import Counter
from dataclasses import dataclass, field

from ..behavior.contracts import BooleanDomain, IntegerDomain
from ..behavior.review import variables_of
from .tla import (
    bounded_name,
    compile_expression,
    literal,
    property_name,
    transition_name,
    variable_name,
)

MODULE = "Spec"
TYPE_OK = "TypeOK"
LIMIT_STATES = "LimitStates"
LIMIT_DEPTH = "LimitDepth"
# Версия входит в ключ кэша. До v3 свойства могли прочитать чужой конфиг при совпадении имён без учёта регистра.
COMPILER_VERSION = "3"


def property_file_stems(model):
    """Различаем пути на томах без учёта регистра даже при частичной проверке."""
    counts = Counter()
    stems = {}
    for prop in model.properties:
        key = prop.id.casefold()
        counts[key] += 1
        # В ID нет дефиса, поэтому суффикс не может совпасть с другим ID.
        stems[prop.id] = prop.id if counts[key] == 1 else f"{prop.id}-{counts[key]}"
    return stems


@dataclass(frozen=True)
class Specification:
    text: str
    variables: dict[str, str]
    transitions: dict[str, str]
    properties: dict[str, str]
    sentinels: tuple[str, ...] = field(default=())

    def config(self, property_id, bounded=False):
        """Отдельная конфигурация на каждое свойство: области, лимиты, затем само свойство.

        bounded не продолжает пути, вышедшие за области: так ищется нарушение внутри областей.
        """
        lines = ["SPECIFICATION Spec", f"{'CONSTRAINT' if bounded else 'INVARIANT'} {TYPE_OK}"]
        lines += [f"INVARIANT {name}" for name in self.sentinels]
        lines.append(f"INVARIANT {(bounded_name if bounded else property_name)(property_id)}")
        return "\n".join(lines) + "\n"


def comment_text(text):
    text = " ".join(text.split())
    return "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii") for char in text)


def domain_set(domain):
    if isinstance(domain, BooleanDomain):
        return "BOOLEAN"
    if isinstance(domain, IntegerDomain):
        return f"{literal(domain.minimum)}..{literal(domain.maximum)}"
    return "{" + ", ".join(literal(value) for value in domain.values) + "}"


def conjunction(items, indent):
    if not items:
        return "TRUE"
    return f"\n{' ' * indent}".join(f"/\\ {item}" for item in items)


def disjunction(items):
    return " \\/ ".join(items) if items else "FALSE"


def property_formula(model, prop, predicate):
    used = [prop.predicate, *(t.guard for t in model.transitions if prop.kind == "deadlock_free")]
    if not any(variables_of(expression) for expression in used):
        # Инвариант без переменных TLC отклоняет как ошибку; тождество делает его формулой о состоянии.
        predicate = f"({predicate} /\\ vars = vars)"
    if prop.kind == "invariant":
        return predicate
    if prop.kind in {"forbidden_state", "reachable"}:
        # Для reachable нарушение этого инварианта означает найденный путь к цели.
        return f"~{predicate}"
    guards = [compile_expression(t.guard, f"transitions.{t.id}.guard") for t in model.transitions]
    # Тупик допустим только в согласованном конечном состоянии (предикат свойства).
    return disjunction([predicate, *guards])


def generate(model, limits=None, comment="", notes=None):
    """limits=None даёт спецификацию без сторожевых инвариантов; notes(item) добавляет строки комментария к элементу модели."""
    notes = notes or (lambda item: [])
    names = [variable_name(variable.id) for variable in model.variables]
    lines = [f"---- MODULE {MODULE} ----"]
    if comment:
        lines.append(f"\\* {comment_text(comment)}")
    lines += [
        "EXTENDS Integers" if limits is None else "EXTENDS Integers, TLC",
        "",
        *(f"\\* {comment_text(line)}" for variable in model.variables for line in notes(variable)),
        f"VARIABLES {', '.join(names)}",
        f"vars == <<{', '.join(names)}>>",
        "",
        f"{TYPE_OK} ==",
        "    " + conjunction([f"{variable_name(v.id)} \\in {domain_set(v.domain)}" for v in model.variables], 4),
        "",
        "Init ==",
        "    " + conjunction([f"{variable_name(v.id)} = {literal(v.initial_value)}" for v in model.variables], 4),
    ]
    for transition in model.transitions:
        path = f"transitions.{transition.id}"
        assigned = {effect.variable for effect in transition.effects}
        # Правые части вычисляются по исходному состоянию: в TLA+ они ссылаются на нештрихованные переменные.
        items = [compile_expression(transition.guard, f"{path}.guard")]
        items += [
            f"{variable_name(effect.variable)}' = {compile_expression(effect.value, f'{path}.effects[{index}].value')}"
            for index, effect in enumerate(transition.effects)
        ]
        kept = [variable_name(v.id) for v in model.variables if v.id not in assigned]
        if kept:
            items.append(f"UNCHANGED <<{', '.join(kept)}>>")
        lines += ["", f"\\* {comment_text(transition.name)}", *(f"\\* {comment_text(line)}" for line in notes(transition)),
                  f"{transition_name(transition.id)} ==", "    " + conjunction(items, 4)]
    lines += [
        "",
        f"Next == {disjunction([transition_name(t.id) for t in model.transitions])}",
        "Spec == Init /\\ [][Next]_vars",
    ]
    sentinels = []
    if limits is not None:
        lines += [
            "",
            "\\* Сторожевые инварианты лимитов: их нарушение означает неполное исследование, а не ошибку модели.",
            f"{LIMIT_STATES} == TLCGet(\"distinct\") <= {limits.max_states}",
        ]
        sentinels.append(LIMIT_STATES)
    if limits is not None and limits.max_depth is not None:
        # TLCGet("level") у начального состояния равен 1.
        lines.append(f"{LIMIT_DEPTH} == TLCGet(\"level\") <= {limits.max_depth + 1}")
        sentinels.append(LIMIT_DEPTH)
    for prop in model.properties:
        predicate = compile_expression(prop.predicate, f"properties.{prop.id}.predicate")
        lines += ["", f"\\* {prop.kind}: {comment_text(prop.name)}", *(f"\\* {comment_text(line)}" for line in notes(prop)),
                  f"{property_name(prop.id)} == {property_formula(model, prop, predicate)}"]
        if limits is not None:
            lines.append(f"{bounded_name(prop.id)} == {TYPE_OK} => {property_name(prop.id)}")
    lines.append("====")
    return Specification(
        text="\n".join(lines) + "\n",
        variables={variable_name(v.id): v.id for v in model.variables},
        transitions={transition_name(t.id): t.id for t in model.transitions},
        properties={p.id: property_name(p.id) for p in model.properties},
        sentinels=tuple(sentinels),
    )
