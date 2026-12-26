"""Привязка неточных цитат модели к дословному тексту источника.

LLM теряет кавычки и отступы, склеивает фрагменты многоточием. Код находит место, которое она цитировала,
и подставляет точный текст источника. Если однозначного места нет, цитата остаётся прежней и её отклонит валидатор.
"""
import re
from difflib import SequenceMatcher


SKIPPED = set("\"'`«»“”„‘’\\")
REPLACED = {"–": "-", "—": "-", "−": "-", "ё": "е", "Ё": "е"}
PUNCTUATION = str.maketrans({"–": "-", "—": "-", "−": "-", **dict.fromkeys("«»“”„", '"'), "‘": "'", "’": "'"})
ELLIPSIS = re.compile(r"\s*(?:\.{3}|…)\s*")
MIN_LENGTH = 12
MIN_SIMILARITY = 0.9
MAX_FUZZY_LINES = 4000
ESCAPED = set("\n\r\t\"\\")
MAX_INSERTED = 3
MIN_ESCAPED = 4
MAX_ESCAPED = 2000


def normalized(text):
    """Текст без пробелов и кавычек и позиции его символов в исходной строке."""
    chars, positions = [], []
    for index, char in enumerate(text):
        if char.isspace() or char in SKIPPED:
            continue
        for item in REPLACED.get(char, char).casefold():
            chars.append(item)
            positions.append(index)
    return "".join(chars), positions


def find_escaped(quote, text):
    """Цитата, в которой символы, экранируемые в JSON, записаны иначе или потеряны.

    Перенос строки, табуляцию, кавычку и обратную черту LLM заменяет пробелом, буквой или посторонним знаком.
    На месте таких символов источника допускается короткая вставка, весь остальной текст совпадает посимвольно.
    """
    quote = quote.strip()
    if sum(char.isalnum() for char in quote) < MIN_ESCAPED or len(quote) > MAX_ESCAPED:
        return None
    first = next(index for index, char in enumerate(quote) if not ignored(char))
    start = -1
    while (start := text.find(quote[first], start + 1)) != -1:
        end = match_end(quote, first, text, start)
        if end is not None:
            return text[start:end]
    return None


def ignored(char):
    return char.isspace() or char in SKIPPED


def match_end(quote, position, text, index):
    """Конец фрагмента text, совпавшего с quote; перебирает варианты вставок только у экранируемых символов."""
    branches = [(position, index)]
    seen = set()
    while branches:
        position, index = branches.pop()
        if (position, index) in seen:
            continue
        seen.add((position, index))
        while position < len(quote):
            if ignored(quote[position]):
                position += 1
            elif index == len(text):
                break
            elif ignored(text[index]):
                escaped = False
                while index < len(text) and ignored(text[index]):
                    escaped = escaped or text[index] in ESCAPED
                    index += 1
                if escaped:
                    branches += [(position + size, index) for size in range(1, MAX_INSERTED + 1) if inserted(quote[position:position + size], size)]
            elif REPLACED.get(quote[position], quote[position]) == REPLACED.get(text[index], text[index]):
                position += 1
                index += 1
            else:
                break
        if position == len(quote):
            while ignored(text[index - 1]):
                index -= 1
            return index
    return None


def inserted(fragment, size):
    return len(fragment) == size and sum(char.isalpha() for char in fragment) <= 1 and not any(char.isdigit() for char in fragment)


def find_normalized(quote, text, index):
    needle, _ = normalized(quote)
    if len(needle) < MIN_LENGTH:
        return None
    haystack, positions = index
    start = haystack.find(needle)
    if start == -1:
        return None
    return text[positions[start]:positions[start + len(needle) - 1] + 1]


def find_similar(quote, text):
    needle, _ = normalized(quote)
    lines = text.splitlines()
    if len(needle) < 2 * MIN_LENGTH or len(lines) > MAX_FUZZY_LINES:
        return None
    height = len(quote.strip().splitlines())
    matcher = SequenceMatcher(autojunk=False)
    matcher.set_seq2(needle)
    scores = []
    for start in range(len(lines) - height + 1):
        fragment = "\n".join(lines[start:start + height]).strip()
        candidate, _ = normalized(fragment)
        matcher.set_seq1(candidate)
        if matcher.real_quick_ratio() >= MIN_SIMILARITY and matcher.quick_ratio() >= MIN_SIMILARITY:
            scores.append((matcher.ratio(), fragment))
    best = max(scores, default=(0, None))
    # Отрицание и числа меняют смысл при высоком сходстве строк.
    if best[0] < MIN_SIMILARITY or meaning(best[1]) != meaning(quote):
        return None
    return best[1] if best[1] in text else None


def meaning(text):
    return (re.findall(r"\d+", text),
            re.findall(r"\b(?:не|нет|нельзя|без|not|no|never|none|false|true)\b|!=?|==|[<>]=?", text.casefold()))


def exact_quote(quote, texts):
    """Дословный фрагмент одного из texts; None, если места в источнике нет."""
    if any(quote in text for text in texts):
        return quote
    for text in texts:
        found = re.search(rf"(?<!\w){re.escape(quote.strip())}(?!\w)", text, re.IGNORECASE)
        if found is not None:
            return found.group()
    for text in texts:
        found = find_escaped(quote, text)
        if found is not None:
            return found
    indexes = [normalized(text) for text in texts]
    for part in [quote, *sorted(ELLIPSIS.split(quote), key=len, reverse=True)]:
        for text, index in zip(texts, indexes, strict=True):
            found = find_normalized(part, text, index)
            if found is not None:
                return found
    for text in texts:
        found = find_similar(quote, text)
        if found is not None:
            return found
    return None


def align_quotes(analysis, sources, visible=None):
    """Исправляет цитаты на месте и возвращает те, которых в источниках нет.

    visible содержит видимые наблюдения изображений по ID источника: факты опираются только на них,
    а предположения и противоречия могут цитировать весь текст разбора.
    """
    by_id = {source.id: source.text for source in sources}
    texts = list(by_id.values())
    evidence = {source_id: (visible or {}).get(source_id, [text]) for source_id, text in by_id.items()}
    supported = [text for fragments in evidence.values() for text in fragments]
    missing = []

    def align(quote, scope):
        found = exact_quote(quote, scope) if quote.strip() else None
        if found is None:
            missing.append(quote)
        return found or quote

    cited = {}
    for index, fact in enumerate(analysis.requirements, 1):
        if fact.source_id not in by_id:
            continue
        if fact.quote.strip() and not any(fact.quote in text for text in evidence[fact.source_id]):
            # Дословная цитата однозначно указывает свой источник, даже если LLM назвала другой.
            owners = [key for key, fragments in evidence.items() if any(fact.quote in text for text in fragments)]
            if len(owners) == 1:
                fact.source_id = owners[0]
        fact.quote = align(fact.quote, evidence[fact.source_id])
        cited.update({key: fact.quote for key in (fact.id, fact.previous_id, f"R{index}") if key is not None and key not in cited})
    # Элемент модели обоснован своими требованиями, поэтому вместо неточной цитаты берётся цитата требования.
    for item in (*analysis.variables, *analysis.events, *analysis.properties):
        found = exact_quote(item.quote, supported) if item.quote.strip() else None
        item.quote = found or next((cited[key] for key in item.requirement_ids if key in cited), item.quote)
    # Справочные списки не входят в модель: неподтверждённая запись не нужна.
    for section in ("entities", "participants", "initial_state"):
        facts = [(fact, exact_quote(fact.quote, supported)) for fact in getattr(analysis, section) if fact.quote.strip()]
        setattr(analysis, section, [fact.model_copy(update={"quote": found}) for fact, found in facts if found])
    for fact in analysis.assumptions:
        fact.quote = align(fact.quote, texts)
    for conflict in analysis.contradictions:
        conflict.quotes = [align(quote, texts) for quote in conflict.quotes]
    return list(dict.fromkeys(missing))


def cite_answer(draft, answer):
    """Вернуть границы дословных цитат, выравнивая только регистр и типографику."""
    if not draft.resolutions and not draft.corrections:
        return {}
    text = answer.text.translate(PUNCTUATION)
    ranges = {}
    for item in (*draft.resolutions, *draft.corrections):
        quote = item.quote.strip()
        if not quote:
            continue
        spans = []
        for match in re.finditer(re.escape(quote.translate(PUNCTUATION)), text, re.IGNORECASE):
            if any(0 < i < len(text) and text[i - 1].isalnum() and text[i].isalnum() for i in match.span()):
                continue
            spans.append(match.span())
        if spans:
            # Первое дословное вхождение может быть частью ответа на другой вопрос.
            spans.sort(key=lambda span: answer.text[span[0]:span[1]] != quote)
            start, end = spans[0]
            item.quote = answer.text[start:end]
            ranges[item.quote] = spans
    return ranges


def missing_message(missing, visible=None):
    listed = "; ".join(repr(quote[:300]) for quote in missing[:5])
    message = ("Цитата отсутствует в исходном тексте. Скопируй фрагмент из источника посимвольно, без многоточий и сокращений. "
               f"Не найдены: {listed}")
    if visible:
        fragments = "; ".join(repr(text) for texts in visible.values() for text in texts)
        message += f". Для изображений в фактах и элементах модели допустимы только фрагменты visible: {fragments[:6000]}"
    return message
