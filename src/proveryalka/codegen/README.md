# Генерация и проверка кода

Генератор создаёт по утверждённой версии модели сервис на Python и FastAPI, тесты и README проекта. `GET /api/codegen/status` возвращает поддерживаемые технические условия и состояние песочницы.

## Создание проекта

`POST /api/models/{id}/versions/{n}/generations` с заголовком `Idempotency-Key`:

```json
{
  "technical_conditions": {
    "language": "python",
    "platform": "fastapi",
    "api_prefix": "/api/v1",
    "storage": "sqlite",
    "integrations": []
  },
  "application_mode": "agent"
}
```

- `api_prefix` может быть пустым, `storage` принимает `sqlite` и `memory`. Все пять условий передаются явно. Внешние интеграции сервер отклоняет с указанием поля.
- `application_mode: "agent"` поручает LLM имена прикладных действий, которые вызывают переходы модели. `template` создаёт проект без LLM и используется по умолчанию.
- Если TLC не подтвердил все правила версии, запрос требует `allow_unverified: true`. Фактические статусы сохраняются вместе с проектом.

Результат хранит условия, номер версии, `spec_hash` и `code_hash`. Файлы доступны через `GET /api/generations/{id}/files`, архив через `GET /api/generations/{id}/archive`.

Сервис с SQLite читает путь к базе из `SERVICE_STATE_DB` и принимает параметр `?instance_id=...` для состояния, событий, действий и сброса. Команды запуска есть в README внутри архива.

## Тесты проекта

Тесты проверяют разрешённые и запрещённые переходы, API, сохранение состояния и бизнес-правила модели. `tests/test_properties.py` выполняет события сервиса во всех достижимых состояниях:

- инварианты и запрещённые состояния проверяются во всех достижимых состояниях;
- для правила достижимости ищется путь к нужному состоянию;
- для правила об отсутствии тупиков проверяется наличие разрешённого перехода.

Нарушенное правило даёт упавший тест, в сообщении указана последовательность переходов. Обход ограничен 20 000 состояний. При достижении лимита тест без найденного нарушения отмечается как пропущенный.

## Песочница

```sh
python -m proveryalka.codegen sandbox-build
python -m proveryalka.codegen sandbox-status
```

`POST /api/generations/{id}/test-runs` запускает тесты в контейнере без сети: корневая файловая система только для чтения, 1 CPU, 512 МиБ памяти, 128 процессов, 120 секунд по умолчанию. Без Docker запуск получает статус `engine_unavailable`.

## Сравнение с существующим кодом

Импортируйте снимок репозитория в ту же сессию и отправьте `POST /api/generations/{id}/comparisons` с `Idempotency-Key`:

```json
{
  "snapshot_id": "<id снимка>",
  "manifest_sha256": "<manifest_sha256 снимка>",
  "reference_code_hash": "<code_hash генерации>",
  "adapter": {"kind": "fastapi-evaluate-v1", "module": "app.api", "api_prefix": ""}
}
```

`GET /api/test-runs/{test_run_id}` возвращает хэши модели, тестов и проверяемого кода. `comparison.status` принимает значения `matches`, `mismatch`, `incompatible_adapter`, `execution_error`. Для расхождений указаны сценарий, переход и связанные требования. Требования к адаптеру описаны в [контракте MCP](../mcp/README.md#границы-compare_with_code).
