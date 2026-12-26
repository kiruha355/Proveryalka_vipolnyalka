"""Замечания к записи модели: корректные по форме правила и действия, которые ничего не проверяют или не работают.

Замечания строятся по самой модели перебором её состояний и не зависят от предметной области. Они не доказывают
ошибку: автор модели пересматривает запись и может оставить её прежней.
"""
from collections import deque
from itertools import chain, product

from .contracts import BooleanDomain, IntegerDomain
from .expressions import BinaryExpression, LiteralExpression, UnaryExpression, VariableExpression
from .runtime import OPERATIONS, evaluate, initial_state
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
    outside = {}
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
            invalid = False
            for variable in changed[transition.id]:
                value = following[variable.id]
                if not contains(variable.domain, value):
                    outside.setdefault((transition.id, variable.id), value)
                    invalid = True
            if invalid:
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
            if domain.maximum - domain.minimum >= MAX_VALUES:
                return None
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


def shared_conditions(model) -> list[str]:
    """По одному сообщению на группу равносильных проверок разных требований."""
    if len(model.properties) < 2:
        return []
    groups = {}
    for prop in model.properties:
        names = frozenset(variables_of(prop.predicate))
        if not names or prop.origin != "requirement" or prop.kind == "deadlock_free":
            continue
        states = combinations(prop.predicate, model)
        if states is None:
            continue
        # Запрет P и инвариант ¬P проверяют одно ограничение. Достижимость — отдельная цель.
        values = tuple(evaluate(prop.predicate, state) != (prop.kind == "forbidden_state") for state in states)
        if len(set(values)) < 2:
            continue
        groups.setdefault((prop.kind == "reachable", names, values), []).append(prop)
    found = []
    for group in groups.values():
        if len({frozenset(p.requirement_ids) for p in group}) < 2:
            continue
        rules = ", ".join(f"«{p.name}» ({p.id})" for p in sorted(group, key=lambda p: p.id))
        found.append(f"Проверки {rules} равносильны. Если требования различаются порядком событий, "
                     "эти проверки его не различают.")
    return found


def unbounded(outside):
    """Каждое свойство проверяется отдельно. Нарушение одного не останавливает обход для остальных."""
    return [
        f"действие {identifier} выводит {name} за domain ({value!r}). Проверь весь достижимый "
        "диапазон, включая шаги после нарушения. Не сужай действия ради соблюдения правила. "
        "Если важен только факт достижения порога, используй флаг или раздели действие "
        "на варианты до и после порога с сохранением остальных эффектов"
        for (identifier, name), value in outside.items()
    ]


def fixed_value(expression, fixed):
    """Значение, известное без чтения изменяемых переменных. None означает, что оно неизвестно."""
    if isinstance(expression, LiteralExpression):
        return expression.value
    if isinstance(expression, VariableExpression):
        return fixed.get(expression.name)
    if isinstance(expression, UnaryExpression):
        value = fixed_value(expression.operand, fixed)
        if value is None:
            return None
        return not value if expression.op == "not" else -value
    left = fixed_value(expression.left, fixed)
    right = fixed_value(expression.right, fixed)
    if left is not None and right is not None:
        return OPERATIONS[expression.op](left, right)
    if expression.op == "and" and (left is False or right is False):
        return False
    if expression.op == "or" and (left is True or right is True):
        return True
    if expression.op == "implies" and (left is False or right is True):
        return True
    return None


def frozen(model):
    """Условия, ставшие постоянными из-за переменных без присваиваний."""
    written = {effect.variable for transition in model.transitions for effect in transition.effects}
    fixed = {v.id: v.initial_value for v in model.variables if v.id not in written}
    if not fixed:
        return []
    found = []
    for item, expression in chain(((t, t.guard) for t in model.transitions), ((p, p.predicate) for p in model.properties)):
        used = variables_of(expression) & fixed.keys()
        if not used or fixed_value(expression, fixed) is None or fixed_value(expression, {}) is not None:
            continue
        if len(used) == 1:
            found.append(f"переменную {next(iter(used))} не меняет ни одно действие, поэтому условие в {item.id} постоянно")
        else:
            found.append(f"условие в {item.id} постоянно, действия не меняют ни одну из переменных {', '.join(sorted(used))}")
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
            if evaluate(prop.predicate, before) == (prop.kind == "invariant"):
                outcomes[identifier] = evaluate(prop.predicate, after) == (prop.kind == "invariant")
        always = [identifier for identifier, held in outcomes.items() if not held]
        if always:
            found.append(f"действие {always[0]} нарушает правило {prop.id} при каждом выполнении")
            unclear = True
    if unclear:
        found.append("если правило зависит от того, что было раньше, одного текущего статуса мало: "
                     "добавь переменную, которая это запоминает, и измени её в действиях")
    found += frozen(model) + unbounded(outside)
    if complete:
        found += [f"действие {transition.id} не может выполниться ни в одном состоянии: проверь его guard "
                  "и действия, которые должны к нему приводить"
                  for transition in model.transitions if transition.id not in fired]
    return found
