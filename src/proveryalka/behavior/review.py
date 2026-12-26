"""Замечания к записи модели: корректные по форме правила и действия, которые ничего не проверяют или не работают.

Замечания строятся по самой модели перебором её состояний и не зависят от предметной области. Они не доказывают
ошибку: автор модели пересматривает запись и может оставить её прежней.
"""
from collections import deque
from itertools import product

from .contracts import BooleanDomain, IntegerDomain
from .expressions import BinaryExpression, LiteralExpression, UnaryExpression, VariableExpression
from .runtime import evaluate, initial_state
from .validation import contains


MAX_STATES = 20_000
MAX_VALUES = 4_000
BOOLEAN_OPERATIONS = {"and", "or", "implies", "eq", "ne", "lt", "le", "gt", "ge"}


def explore(model):
    """Переходы, выходы за область и признак полного обхода."""
    start = initial_state(model)
    queue, seen, steps = deque([start]), {tuple(start.values())}, []
    # A transition can only leave the domain of a variable it writes. Keep model order
    # so the first reported offending variable stays deterministic.
    writes = {t.id: {e.variable for e in t.effects} for t in model.transitions}
    changed = {tid: [v for v in model.variables if v.id in names] for tid, names in writes.items()}
    outside = []
    while queue:
        state = queue.popleft()
        for transition in model.transitions:
            if not evaluate(transition.guard, state):
                continue
            following = {**state, **{effect.variable: evaluate(effect.value, state) for effect in transition.effects}}
            steps.append((transition.id, state, following))
            key = tuple(following.values())
            if key in seen:
                continue
            invalid = next((v.id for v in changed[transition.id] if not contains(v.domain, following[v.id])), None)
            if invalid is not None:
                outside.append((transition.id, state, invalid))
                continue
            if len(seen) == MAX_STATES:
                return steps, outside, False
            seen.add(key)
            queue.append(following)
    return steps, outside, True


def variables_of(expression):
    if isinstance(expression, VariableExpression):
        return {expression.name}
    if isinstance(expression, UnaryExpression):
        return variables_of(expression.operand)
    if isinstance(expression, BinaryExpression):
        return variables_of(expression.left) | variables_of(expression.right)
    return set()


def combinations(expression, model):
    """Все сочетания значений переменных выражения; None, если их слишком много."""
    used = variables_of(expression)
    values, size = {}, 1
    for variable in model.variables:
        if variable.id not in used:
            continue
        domain = variable.domain
        if isinstance(domain, BooleanDomain):
            values[variable.id] = (False, True)
        elif isinstance(domain, IntegerDomain):
            values[variable.id] = range(domain.minimum, domain.maximum + 1)
        else:
            values[variable.id] = domain.values
        size *= len(values[variable.id])
        if size > MAX_VALUES:
            return None
    return [dict(zip(values, items)) for items in product(*values.values())]


def simplified(expression):
    """Выражения, в которых одно логическое условие заменено постоянным значением."""
    if isinstance(expression, UnaryExpression) and expression.op == "not":
        for part, operand in replaced(expression.operand):
            yield part, expression.model_copy(update={"operand": operand})
    if isinstance(expression, BinaryExpression) and expression.op in {"and", "or", "implies"}:
        for side in ("left", "right"):
            for part, item in replaced(getattr(expression, side)):
                yield part, expression.model_copy(update={side: item})


def replaced(expression):
    if isinstance(expression, VariableExpression) or getattr(expression, "op", None) in BOOLEAN_OPERATIONS | {"not"}:
        for value in (True, False):
            yield expression, LiteralExpression(kind="literal", value=value)
    yield from simplified(expression)


def describe(expression):
    if isinstance(expression, LiteralExpression):
        return str(expression.value)
    if isinstance(expression, VariableExpression):
        return expression.name
    if isinstance(expression, UnaryExpression):
        return f"{expression.op} {describe(expression.operand)}"
    return f"({describe(expression.left)} {expression.op} {describe(expression.right)})"


def predicate_remark(prop, model):
    states = combinations(prop.predicate, model)
    if states is None:
        return None
    values = [evaluate(prop.predicate, state) for state in states]
    if len(set(values)) == 1:
        # Тупиков может не быть вовсе: постоянное значение для deadlock_free осмысленно.
        if prop.kind == "deadlock_free":
            return None
        return f"predicate правила {prop.id} всегда равен {values[0]} и ничего не проверяет"
    for part, shorter in simplified(prop.predicate):
        if all(evaluate(shorter, state) == value for state, value in zip(states, values)):
            return f"условие {describe(part)} в правиле {prop.id} ни на что не влияет"
    return None


def unbounded(model, outside):
    """Действия, которые выводят значение за область, пока все правила соблюдены: проверка на этом остановится."""
    rules = [prop for prop in model.properties if prop.kind in ("invariant", "forbidden_state")]
    found = {}
    for identifier, before, variable in outside:
        if (identifier, variable) not in found and all(
                evaluate(prop.predicate, before) == (prop.kind == "invariant") for prop in rules):
            found[identifier, variable] = (
                f"действие {identifier} выводит {variable} за domain, и ни одно правило этого не запрещает: если дальнейший "
                "счёт ничего не меняет, добавь в guard остановку на крайнем значении domain")
    return list(found.values())


def frozen(model):
    """Переменные, от которых зависят действия и правила, но которые ни одно действие не меняет."""
    written = {effect.variable for transition in model.transitions for effect in transition.effects}
    found = []
    for variable in model.variables:
        if variable.id in written:
            continue
        users = [item.id for item, expression in (
            *((item, item.guard) for item in model.transitions), *((item, item.predicate) for item in model.properties),
        ) if variable.id in variables_of(expression)]
        if users:
            found.append(f"переменную {variable.id} не меняет ни одно действие, поэтому условие в {users[0]} постоянно: "
                         "запиши действие, которое её меняет")
    return found


def remarks(model):
    found = [remark for prop in model.properties if (remark := predicate_remark(prop, model))]
    unclear = bool(found)
    steps, outside, complete = explore(model)
    fired = {identifier for identifier, _, _ in steps}
    for prop in model.properties:
        if not complete or prop.kind not in ("invariant", "forbidden_state"):
            continue
        outcomes = {}
        for identifier, before, after in steps:
            if outcomes.get(identifier) is True:
                continue
            if before != after and evaluate(prop.predicate, before) == (prop.kind == "invariant"):
                outcomes[identifier] = evaluate(prop.predicate, after) == (prop.kind == "invariant")
        always = [identifier for identifier, held in outcomes.items() if not held]
        if always:
            found.append(f"действие {always[0]} нарушает правило {prop.id} при каждом выполнении")
            unclear = True
    if unclear:
        found.append("если правило зависит от того, что было раньше, одного текущего статуса мало: "
                     "добавь переменную, которая это запоминает, и измени её в действиях")
    found += frozen(model) + unbounded(model, outside)
    if complete:
        found += [f"действие {transition.id} не может выполниться ни в одном состоянии: проверь его guard "
                  "и действия, которые должны к нему приводить"
                  for transition in model.transitions if transition.id not in fired]
    return found
