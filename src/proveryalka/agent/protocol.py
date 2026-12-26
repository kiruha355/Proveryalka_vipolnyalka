"""Обмен разбором с LLM: короткие метки вместо идентификаторов и только изменения вместо полного разбора.

LLM не копирует длинные идентификаторы и не переписывает то, что не менялось. Сервер раскрывает метки и
дополняет ответ прежним разбором, поэтому неизменённые требования и выражения сохраняются дословно.
"""
from itertools import count

from .analysis import Assumption, RequirementDraft


SECTIONS = ("variables", "events", "properties")
FACTS = ("entities", "participants", "initial_state")


class Labels:
    """R — требования прежнего разбора, Q — вопросы, S — источники; нумерация с единицы."""

    def __init__(self, sources, previous):
        groups = {
            "S": [source.id for source in sources],
            "R": [item.id for item in previous.analysis.requirements] if previous else [],
            "Q": [item.id for item in previous.questions] if previous else [],
        }
        self.by_id = {identifier: f"{prefix}{index}" for prefix, ids in groups.items() for index, identifier in enumerate(ids, 1)}
        self.by_label = {label: identifier for identifier, label in self.by_id.items()}
        self.requirements = groups["R"]
        self.next_requirement = f"R{len(groups['R']) + 1}"

    def encode(self, value):
        if isinstance(value, dict):
            return {self.by_id.get(key, key): self.encode(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.encode(item) for item in value]
        return self.by_id.get(value, value) if isinstance(value, str) else value

    def encode_text(self, text):
        for identifier, label in self.by_id.items():
            text = text.replace(identifier, label)
        return text

    def identifier(self, label):
        return self.by_label.get(label, label)

    def decode(self, draft):
        draft = draft.model_copy(deep=True)
        corrected = {self.identifier(item.requirement_id) for item in draft.corrections}
        for item in draft.corrections:
            item.requirement_id = self.identifier(item.requirement_id)
        draft.uncheckable_requirement_ids = [self.identifier(key) for key in draft.uncheckable_requirement_ids]
        for item in draft.resolutions:
            item.question_id = self.identifier(item.question_id)
        for fact in draft.analysis.requirements:
            fact.source_id = self.identifier(fact.source_id)
            if fact.previous_id is not None:
                fact.previous_id = self.identifier(fact.previous_id)
            elif self.identifier(fact.id) in corrected:
                fact.previous_id = self.identifier(fact.id)
            if fact.id in self.by_label and self.by_label[fact.id] == fact.previous_id:
                fact.id = None
            if fact.id in self.by_label:
                raise ValueError(f"Номер {fact.id} занят прежним требованием. Изменённому требованию укажи previous_id, "
                                 f"новые нумеруй с {self.next_requirement}")
        # Прежнее требование продолжает первая из новых формулировок, остальные становятся новыми требованиями.
        continued = set()
        for fact in draft.analysis.requirements:
            if fact.previous_id in continued or fact.previous_id not in self.requirements:
                fact.previous_id = None
            continued.add(fact.previous_id)
        numbers = [fact.id for fact in draft.analysis.requirements if fact.id is not None]
        free = (f"R{index}" for index in count(len(self.requirements) + 1))
        for fact in draft.analysis.requirements:
            if fact.id is None and fact.previous_id is None:
                fact.id = next(label for label in free if label not in numbers)
                numbers.append(fact.id)
        if len(set(numbers)) != len(numbers):
            raise ValueError("Номера новых требований повторяются")
        for section in SECTIONS:
            for item in getattr(draft.analysis, section):
                item.requirement_ids = list(dict.fromkeys(self.identifier(key) for key in item.requirement_ids))
        return draft


def without(item, dropped, replacement):
    """Элемент модели без ссылок на отменённые требования: их заменяют требования из нового сообщения."""
    kept = [key for key in item.requirement_ids if key not in dropped] or replacement
    if not kept:
        raise ValueError(f"{item.id} опирался только на отменённое требование: верни его с новыми requirement_ids или укажи в removed")
    return item.model_copy(update={"requirement_ids": kept})


def complete_assumptions(draft):
    """Вопрос о предположении и само предположение — одна запись: недостающая часть берётся из другой."""
    analysis = draft.analysis
    for question in draft.questions:
        if question.assumption is None:
            question.kind = "missing" if question.kind == "assumption" else question.kind
            continue
        question.kind = "assumption"
        if all(item.text != question.assumption for item in analysis.assumptions):
            basis = next((item for item in analysis.properties if item.assumption == question.assumption), None)
            basis = basis or next(iter(analysis.requirements), None)
            if basis is not None:
                analysis.assumptions.append(Assumption(text=question.assumption, quote=basis.quote, reason=question.reason))
    return draft


def merge(draft, previous):
    """Полный разбор: прежние элементы, которых нет в ответе, сохраняются без изменений."""
    if previous is None:
        return draft
    draft = draft.model_copy(deep=True)
    analysis, old = draft.analysis, previous.analysis
    corrected = {item.requirement_id for item in draft.corrections}
    returned = {fact.previous_id: fact for fact in analysis.requirements if fact.previous_id is not None}
    if len(returned) != sum(fact.previous_id is not None for fact in analysis.requirements):
        raise ValueError("Прежнее требование указано несколько раз")
    requirements = []
    for item in old.requirements:
        fact = returned.pop(item.id, None)
        if fact is None and item.id not in corrected:
            ref = item.source_refs[0]
            fact = RequirementDraft(text=item.text, quote=ref.quote, source_id=ref.source_id, previous_id=item.id)
        if fact is not None:
            requirements.append(fact)
    dropped = {item.id for item in old.requirements} - {fact.previous_id for fact in requirements}
    replacement = [fact.id for fact in analysis.requirements if fact.previous_id is None and fact.id is not None] if dropped else []
    analysis.requirements = [*requirements, *returned.values(), *(fact for fact in analysis.requirements if fact.previous_id is None)]

    # Открытое предложение можно снять только по принятому ответу на его вопрос.
    pending = {item.id for item in old.properties if item.origin == "proposal" and item.id not in previous.property_approvals}
    removed = set(draft.removed)
    for section in SECTIONS:
        items = {item.id: without(item, dropped, replacement) for item in getattr(analysis, section)}
        if len(items) != len(getattr(analysis, section)):
            raise ValueError(f"Повторяющийся ID: {section}")
        merged = []
        for item in getattr(old, section):
            if item.id in items:
                merged.append(items.pop(item.id))
            elif (section == "properties" and item.id in pending and item.id in removed
                  and not replacement and set(item.requirement_ids) <= dropped):
                # Сначала проверим отказ. Без него formalize отклонит потерянную ссылку.
                merged.append(item.model_copy())
            elif item.id not in removed or (section == "properties" and item.id in pending):
                merged.append(without(item, dropped, replacement))
        if section == "properties":
            origins = {item.id: (item.origin, item.assumption) for item in old.properties}
            for item in merged:
                item.origin, item.assumption = origins[item.id]
        setattr(analysis, section, [*merged, *items.values()])
    for section in FACTS:
        facts = [*getattr(old, section), *getattr(analysis, section)]
        setattr(analysis, section, list({fact.text: fact for fact in facts}.values()))
    analysis.subject = analysis.subject or old.subject
    return draft
