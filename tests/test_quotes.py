import pytest

from proveryalka.agent.quotes import align_quotes, exact_quote, missing_message
from proveryalka.agent.analysis import ExtractionDraft
from proveryalka.contracts import Source


CODE = '''{"path": "core.py"}
    def execute(self, order):
        if not order.approved:
            _LOGGER.debug("%sTransition condition failed: Transition halted.", order.name)
            return False
        order.attempts += 1
        if order.attempts > 3:
            raise LimitError("attempts")
'''


@pytest.mark.parametrize("quote,expected", [
    ("return False", "return False"),
    ("if not order.approved: _LOGGER.debug(%sTransition condition failed: Transition halted., order.name)",
     'if not order.approved:\n            _LOGGER.debug("%sTransition condition failed: Transition halted.", order.name)'),
    ("if not order.approved: ... (%sTransition condition failed: Transition halted.)", "if not order.approved:"),
    ("_LOGGER.debug(ns%stransition condition failed: Transition halted.», order.name)",
     '_LOGGER.debug("%sTransition condition failed: Transition halted.", order.name)'),
])
def test_inexact_quote_is_replaced_by_source_text(quote, expected):
    assert expected in CODE and exact_quote(quote, [CODE]) == expected


@pytest.mark.parametrize("quote", [
    "Отменённую заявку можно исполнить повторно",
    "if order.approved: raise",
    "x ... y",
])
def test_absent_quote_is_not_invented(quote):
    assert exact_quote(quote, [CODE]) is None


def test_similar_line_with_another_number_or_negation_is_rejected():
    text = "Пользователь может отменить заявку в течение 30 минут после создания.\nОплаченный заказ можно вернуть в магазин покупателю."
    assert exact_quote("Пользователь может отменить заявку в течение 60 минут после создания.", [text]) is None
    assert exact_quote("Оплаченный заказ нельзя вернуть в магазин покупателю.", [text]) is None


def test_verbatim_quote_determines_its_source():
    sources = [Source(id="a", session_id="s", text="Заявку можно согласовать один раз."),
               Source(id="b", session_id="s", text="Заявку можно отменить до исполнения.")]
    empty = {name: [] for name in ("entities", "participants", "variables", "initial_state", "events", "properties", "assumptions", "contradictions")}
    draft = ExtractionDraft.model_validate({"subject": None, **empty, "requirements": [
        {"text": "Отмена", "quote": "Заявку  можно «отменить» до исполнения.", "source_id": "b", "previous_id": None},
        {"text": "Указан другой источник", "quote": "Заявку можно отменить до исполнения.", "source_id": "a", "previous_id": None},
    ]})
    assert align_quotes(draft, sources) == []
    assert [item.source_id for item in draft.requirements] == ["b", "b"]
    assert draft.requirements[0].quote == "Заявку можно отменить до исполнения."


def test_image_facts_quote_only_visible_observations():
    visible = "Между состояниями «Создана» и «Согласована» показана связь с подписью «согласовать»."
    description = "Диагональная линия от блока «Создана» обрывается."
    source = Source(id="image", session_id="s", text=f"{description}\n[visible] {visible}")
    empty = {name: [] for name in ("entities", "participants", "variables", "initial_state", "events", "properties", "assumptions", "contradictions")}
    draft = ExtractionDraft.model_validate({"subject": None, **empty, "requirements": [
        {"text": "Согласование", "quote": visible.replace("«", "").replace("»", ""), "source_id": "image", "previous_id": None},
        {"text": "Линия", "quote": description, "source_id": "image", "previous_id": None},
    ]})
    missing = align_quotes(draft, [source], {"image": [visible]})
    assert missing == [description] and draft.requirements[0].quote == visible
    assert visible in missing_message(missing, {"image": [visible]})


TLA = """t_execute ==
    /\\ v_approved
    /\\ v_executed' = TRUE
t_cancel ==
    /\\ (~v_executed)
Next == t_execute \\/ t_cancel
TypeOK == v_approved \\in BOOLEAN
"""


@pytest.mark.parametrize("quote,expected", [
    ("/. (~v_executed)", "/\\ (~v_executed)"),
    ("/肇 v_approved", "/\\ v_approved"),
    ("/ v_approved", "/\\ v_approved"),
    ("/. v_approved /. v_executed' = TRUE", "/\\ v_approved\n    /\\ v_executed' = TRUE"),
    ("Next == t_execute / t_cancel", "Next == t_execute \\/ t_cancel"),
])
def test_backslash_lost_in_json_is_restored_from_source(quote, expected):
    assert expected in TLA and exact_quote(quote, [TLA]) == expected


@pytest.mark.parametrize("quote", ["/. v_cancelled", "/. v_executed' = FALSE", "/. (v_executed)"])
def test_backslash_tolerance_does_not_change_other_symbols(quote):
    assert exact_quote(quote, [TLA]) is None


PDF = """01 Пользователь загружает файл через интерфейс.
На этом шаге СМ может перейти в статус «закончено с ошибкой» (ошибка типа 2 
— техническая ошибка).
06 Отправка и получение статуса о загрузке и бизнес-валидации 
содержимого файла.
"""


@pytest.mark.parametrize("mark", [" n", "n", "\\n", "␊", " ␊"])
def test_line_break_written_as_a_symbol_is_restored_from_source(mark):
    for expected in (PDF.split("\n06")[0], "бизнес-валидации \nсодержимого файла."):
        assert exact_quote(expected.replace("\n", mark), [PDF]) == expected


def test_line_break_tolerance_keeps_words():
    assert exact_quote("06 Отправка и получение статуса о выгрузке и бизнес-валидации nсодержимого файла.", [PDF[:200]]) is None
    assert exact_quote("бизнес-валидации nсодержимого письма", [PDF]) is None
