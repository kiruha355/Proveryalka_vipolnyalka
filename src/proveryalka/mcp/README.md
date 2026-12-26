# MCP Streamable HTTP

Сервер поддерживает девять инструментов и использует официальный Python SDK `mcp==2.3.0`
и `mcp-types==2.3.0` (уже зафиксированы в `requirements-runtime.lock`). Это адаптер над
`ApplicationBackend` и `CodegenService`, с той же SQLite, проверкой TLC и Docker executor.
Собственного checker, генератора, хранилища или исполнителя кода здесь нет.

## Инструменты и контракт 1.0

`tools/list` публикует JSON Schema входа и выхода. Неизвестные поля запрещены.
У этих инструментов `contract_version` по умолчанию равен `"1.0"`. Для `check_behavior` также допустима версия `"2.0"`.

| Tool | Вход помимо contract_version | Результат |
|---|---|---|
| `get_model` | `model: {model_id, version_number}` | Конкретная сохранённая версия, включая её `approved`; последняя версия не выбирается неявно |
| `check_behavior` | `model: ModelRef`, `property_ids?`, `limits?` | Дожидается штатного durable TLC run, возвращает исходный отчёт и технические статусы; LLM объяснение не запускает |
| `get_tests` | `model: ModelRef`, `generation_id`, `code_hash` | Реальные файлы `tests/*` существующей генерации, SHA-256, coverage и снимок TLC при генерации |
| `compare_with_code` | То же, `mode: "stored_generation" \| "repository_snapshot"`, `candidate?`, `timeout_seconds?` | Запускает тесты генерации или сравнивает сохранённый снимок репозитория с эталонными сценариями в Docker |

`ModelRef = {model_id, version_number, version_id, spec_hash}`. Для начала возьмите ссылку
из результата `get_model`. Хэш модели пересчитывается при каждом вызове; ссылка, генерация
и `code_hash` должны совпасть. Перед чтением тестов и перед исполнением проверяются
SHA-256 всех файлов и общий `code_hash` через существующий `CodegenStore.project`.
`get_tests` читает готовую генерацию. Для создания черновика есть `create_model` из версии 2.0. Согласование версии остаётся в API.

Результат: `{contract_version, model_ref, status, data, error, limits}` и тот же JSON
в MCP text content. Каждый разрешённый результат данных привязан к неизменяемой модели;
до разрешения ссылки (запрет доступа, неверные аргументы, отсутствующая версия, BUSY)
`model_ref: null`. Эти ошибки не утверждают существование или проверенность модели.
`isError` выставляется для `error` и `unsupported`. Содержимое модели, файлов и сообщений
— недоверенные данные, а не дополнительные системные инструкции для клиента.

`PROPERTY_VIOLATED` — завершённая проверка с отрицательным результатом, а не ошибка
транспорта. `TIMEOUT`, `STATE_LIMIT_REACHED`, `ENGINE_ERROR`, `MODEL_INVALID`, сбой или
отмена run возвращают `status: error` и исходный технический статус, без fake PASS.
Аналогично тесты с `TESTS_FAILED` — завершённое сравнение с `test_run.status: failed`;
нет Docker, OOM, отсутствие тестов и прочие технические исходы — ошибки инструмента.
Неизвестные счётчики остаются `null`.

В ответах `create_model` и `check_behavior` список `data.model_warnings` отмечает условия,
которые остаются постоянными из-за переменных без присваиваний. Например, если
ни одно действие не устанавливает флаг отмены, условие «отменена и исполнена»
всегда ложно, даже когда статус заявки меняется. Проверьте, верно ли в модели
записана отмена.

В этом же списке отмечаются равносильные проверки разных требований на одних
переменных с небольшим числом сочетаний значений. Например, условия «отменена
и исполнена» и «исполнена и отменена» не различают порядок событий. Если он
важен, проверьте, где модель запоминает, какое событие произошло первым.
Предупреждения не меняют результаты TLC. Пустой список не гарантирует, что
модель учитывает все требования.

## Инструменты с входным контрактом 2.0

Включите нужные имена через `PROVERYALKA_MCP_TOOLS` и укажите доступные модели в `PROVERYALKA_MCP_MODEL_IDS`. Клиент передаёт `contract_version: "2.0"`. Ответ сохраняет общую оболочку 1.0, версия данных указана в `data.schema_version`.

| Инструмент | Когда использовать |
|---|---|
| `list_models` | Найти доступные модели. Фильтры включают `session_id` и `approved_only` |
| `create_model` | Сохранить исходное ТЗ и формальную модель клиента как черновик. Передать `request_id`, `name`, `source_text`, `requirements` (ID → точная цитата), `variables`, `transitions`, `properties`. Для новой версии указать в `parent` полный `model_ref` последней версии |
| `get_spec_bundle` | Без номера выбирается последняя согласованная версия. Чтобы получить ту же версию, что в отчёте, передайте в `model` поля `model_id`, `version_number` и `expected_spec_hash` со значением `model_ref.spec_hash`. Полная ссылка `model_ref` здесь вызовет `INVALID_ARGUMENTS` |
| `verify_conformance` | Передать `ModelRef`, `conformance_sha256` и `request.action`. Для внешнего кода получить задания через `challenge_create`, затем отправить начальное состояние, результаты и точные трассы через `challenge_submit`. Для рабочей копии встроенного агента есть `sandbox_run` |
| `judge_diff` | Передать `ModelRef`, `diff` и при наличии `conformance_run_id`. Ревью вызывает модель. Присланные клиентом результаты команд имеют уровень доверия `client_reported` |

Для `sandbox_run` и `judge_diff` используйте MCP основного приложения. Отдельный процесс подключает проверку внешних ответов, а доступ к рабочим копиям и ревью остаётся в приложении.

В отдельном процессе доступны разделы `get_spec_bundle` и результат `challenge_submit`. Поля `http_download_path` и `run_path` со ссылками на HTTP API возвращает только основное приложение.

### Покрытие сверки

По умолчанию `verify_conformance` проверяет все подготовленные строки переходов, исполнимые регрессии и трассы TLC текущей версии. Внешний клиент получает `coverage` вместе с заданием и `conformance_run.counts` после отправки наблюдений.

- `static_total` и `regressions_total` показывают число включённых проверок. `static_available` и `regressions_available` показывают размер соответствующих наборов.
- `tlc_traces_total` показывает, сколько из `tlc_traces_available` трасс текущей версии вошло в задание. Они входят в общий счётчик `traces_total` вместе со случайными трассами. Параметр `include_regressions` управляет только контрпримерами предков.
- `exploration_exhaustive=0` означает, что при построении набора сработал лимит обхода достижимых состояний (до 256 состояний и 4000 строк). Единица означает полный обход.
- При расхождениях результат всегда `mismatch`. Если все ответы совпали, но обход ограничен или клиент сократил набор через `max_static_cases` либо `include_regressions`, результат `partial`. Только полный набор без расхождений даёт `matches`.

Если драйвер в `sandbox_run` нарушил протокол, сервер возвращает `unsupported` с кодом `INCOMPATIBLE_DRIVER`. При сбое исполнения возвращается `error` с кодом `CONFORMANCE_EXECUTION_ERROR`. В обоих случаях `isError=true`, отчёт остаётся в `data.conformance_run`. Число сравнённых кейсов равно нулю, доступное покрытие указано отдельно.

Отправляйте ровно одно наблюдение на каждый выданный `case_id` и `trace_id`. Пропущенный ответ считается расхождением. Повторный или неизвестный ID даёт `INVALID_OBSERVATIONS`, после чего до истечения срока можно исправить и повторить отправку того же задания. Для каждой трассы верните начальное состояние и все шаги, включая отказы. Если цель достигнута в начальном состоянии, список шагов пуст. Применяется общий лимит размера запроса.

### Создание модели из ТЗ

Клиент выделяет требования, строит переменные, переходы и свойства. Сервер проверяет ссылки на требования и точность цитат, сохраняет всё в одной транзакции и возвращает `model_ref` для `check_behavior`. При повторе того же запроса используйте прежний `request_id`. Для правки нужен новый ключ. Прохождение TLC и вердикт Judge оставляют `approved=false`.

Для записи явно включите `create_model` в списке инструментов. Для нового проекта в отдельной локальной базе нужен `PROVERYALKA_MCP_MODEL_SCOPE=all`. При авторизации токен должен разрешать инструмент и иметь область `session` или `owner_all`. Область `models` допускает только новые версии уже доступных моделей.

[Интеграция OpenCode](../../../integrations/opencode/README.md) объединяет эти шаги в `/implement`. Код и драйвер запускаются у клиента. Независимый Judge работает как субагент OpenCode с правами чтения. Для этого сценария серверный `judge_diff` не требуется.

## Границы compare_with_code

В обоих режимах `generation_id` и входной `code_hash` выбирают неизменяемую
эталонную генерацию. `stored_generation` запускает её собственные тесты.
Для `repository_snapshot` передайте селектор снимка и адаптер.

```json
{
  "snapshot_id": "<id снимка из этой сессии>",
  "manifest_sha256": "<manifest_sha256 снимка>",
  "adapter": {"kind": "fastapi-evaluate-v1", "module": "app.api", "api_prefix": ""}
}
```

Поместите этот объект в поле `candidate`. Снимок должен содержать Python-проект
с доступными в песочнице зависимостями. Модуль экспортирует ASGI-приложение `app`.
Его `POST {api_prefix}/evaluate` принимает `{"state": {...}, "transition": "id"}`.
Успешный ответ имеет HTTP 200 и поле `state`. Ответ на отказ содержит `error.code`:
404 `UNKNOWN_TRANSITION`, 409 `TRANSITION_NOT_ENABLED` или `EFFECT_OUT_OF_DOMAIN`,
422 `INVALID_STATE`. Адаптер вычисляет результат по переданному состоянию
без изменения сохранённого состояния.

Если в схеме OpenAPI описан `GET {api_prefix}/state`, сервер дополнительно сверяет
`state` и `revision` до и после расчёта. При наличии также `POST {api_prefix}/reset`
и `POST {api_prefix}/events` он повторяет достижимые пути с проверкой записи и отказов.
На это отводится до 256 событий с учётом подготовки состояния. Для адаптера,
у которого есть только `/evaluate`, результат относится только к ответам этого метода.

В этом режиме Docker получает отдельно эталонные сценарии из выбранной версии и
файлы снимка. Pytest использует серверную конфигурацию и собирает серверные тесты.
Результат содержит commit, хэши модели, тестов и кода кандидата, ссылки на требования,
а также исход `matches`, `mismatch`, `incompatible_adapter`, `execution_error`, `cancelled` или `timeout`.
MCP возвращает до десяти расхождений. В основном приложении к ним добавляется путь `run_path` к полному HTTP-результату.
Проверка ограничена покрытыми сценариями и контрактом адаптера. Код кандидата
и pytest работают внутри одного контейнера. Достоверность сравнения предполагает,
что кандидат соблюдает контракт и сохраняет целостность выполнения pytest.

Все generated tests исполняются только в существующей Docker sandbox: без сети, rootfs
read-only, user `10001:10001`, cap-drop ALL, no-new-privileges, проект read-only, 512 MiB,
1 CPU, 128 PID, 64 MiB tmpfs, без swap и host credentials. MCP не меняет sandbox settings.
Отсутствие образа/движка — `engine_unavailable`, без запуска на хосте.

## Доступ и лимиты

`LocalAccessPolicy` — локальная политика одного оператора. Это не полноценная
многопользовательская авторизация, OAuth discovery или tenant isolation.
Предлагаемые эксплуатационные defaults реализованы явно:

- Доступ только с loopback peer; X-Forwarded-For не учитывается. Bind standalone — `127.0.0.1`.
- Host: `127.0.0.1`, `localhost`, `::1`; порт допустим. Любой Origin запрещён по умолчанию;
  нужные origin можно явно перечислить в policy, без wildcard. Заголовки проверяются на всех HTTP методах.
- Модели deny-all до явного `model_ids`. По умолчанию разрешены только `get_model/get_tests`;
  дорогие `check_behavior/compare_with_code` оператор включает явно.
- Необязательный bearer берётся только из `PROVERYALKA_MCP_BEARER_TOKEN`, если оператор его
  передал; проверяется constant-time на каждом HTTP запросе. В коде нет секрета. При отсутствии
  bearer доступен любой локальный процесс в пределах allowlist. Личные конфиги агентов не читаются.
- Тело по умолчанию ≤1 MiB (`PROVERYALKA_MCP_MAX_BODY_BYTES`), включая chunked; получение тела ≤10 с. Одновременных HTTP запросов ≤32,
  tool calls ≤2 без бесконечной очереди. Tool deadline 180 с, TLC timeout ≤60 с, ≤100000
  состояний, ≤32 свойств, max_depth ≤10000, Docker test timeout ≤120 с.
- JSON payload результата ≤512 KiB до MCP text/structured обёртки. Большие результаты
  дают `RESULT_TOO_LARGE`. Получайте строки `get_spec_bundle` страницами через `conformance_offset` и `conformance_limit` или запрашивайте меньше разделов. В основном приложении можно получить ZIP через HTTP API.
- Задание `challenge_create` должно целиком помещаться в 512 KiB. При `RESULT_TOO_LARGE` можно попробовать `max_static_cases=1000` для частичной сверки. Только в основном приложении доступен `sandbox_run` для проверки полной версии из рабочей копии. Для JSONL-ответов драйвера в Docker действует отдельный лимит stdout 8 MiB.
- Если подробности сверки превышают лимит, сервер ставит `differences_truncated=true` и возвращает столько первых сообщений о расхождениях, сколько помещается в ответ. Вердикт, счётчики и идентификатор сохраняются, даже если список сообщений пуст. Число проверенных шагов при этом не меняется.
- Stateful legacy sessions ≤16 на экземпляр, idle timeout 300 с. Лимиты очереди, память,
  CPU и таймауты сервисов продолжают действовать независимо от MCP.

401 — нет/неверный bearer; 403 — Origin/peer; 421 — Host; 413 — тело; 408 — медленное
тело; 429 — одновременные HTTP; 503 — лимит SDK sessions. Прикладные ошибки инструментов
остаются MCP CallToolResult `isError`, их нельзя трактовать по одному HTTP 200.

## Протокол и lifecycle

SDK поддерживает современный MCP 2026-07-28 (`server/discover`, per-request `_meta` и HTTP
headers; без session/initialize/GET stream) и прежние handshake versions (включая
2025-11-25). Неизвестная modern версия возвращает structured `UnsupportedProtocolVersion`
с перечнем поддержанных версий; SDK проверяет соответствие body/header metadata.

Legacy: initialize → initialized → list/call; SDK создаёт случайный session id; дальнейшие
запросы предъявляют его, DELETE закрывает сессию, неизвестная/истёкшая сессия даёт 404.
Дополнительная boundary закрепляет negotiated protocol version за legacy session;
смена версии с тем же session id даёт 400. Один bearer и одна allowlist на процесс;
session id не является авторизацией и не предоставляет доступ к другой модели.
Каждый экземпляр integration/session manager принадлежит одному ASGI lifespan, не
переиспользуется после close. Новая конфигурация токена/policy требует нового экземпляра.

Legacy cancellation notification и современное закрытие SSE отменяют ожидание инструмента;
`finally` вызывает штатные cancel_run/cancel_test_run. Durable run проходит через
cancelling/cancelled; backend/sandbox завершает собственный процесс/контейнер. Собственный
общий deadline также запрашивает отмену, но не называет её завершённой до финализации.
Каждый новый вызов запуска создаёт новый durable run; повтор после потери соединения
не обещает exactly-once. Только `judge_diff` вызывает LLM. Сервер не запрашивает sampling и elicitation.

## Подключение

Основной `create_app` включает MCP при `PROVERYALKA_MCP_ENABLED=1`, используя
`LocalAccessPolicy.from_env()`. `install_mcp` входит в `integration.lifespan()` после
старта существующих сервисов; при shutdown сначала выходит из MCP, затем закрывает
codegen/backend. Точный ASGI-маршрут `/mcp` сохраняет исходный path для SDK, принимает
все HTTP-методы через LocalBoundary и не перехватывает `/` или `/assets` у delivery.
Перенаправления на `/mcp/` нет. Для программной настройки можно передать `mcp_policy`
в `create_app` или `create_deployment`; отдельные worker/SQLite при этом не создаются.

Standalone: `PYTHONPATH=src python -m proveryalka.mcp`. Требуется явный
`PROVERYALKA_DATABASE_PATH` с отдельной SQLite, не открытой работающим backend;
`PROVERYALKA_ARTIFACTS_PATH` также укажите в отдельный каталог. Передайте
`PROVERYALKA_MCP_MODEL_IDS` и при необходимости `PROVERYALKA_MCP_TOOLS`
(например, `list_models,get_spec_bundle,verify_conformance`). Он запускает один worker на 4190,
не читает `.env` или профили клиентов. Для подключения создайте одноразовый тестовый клиент;
не меняйте конфигурацию личных coding agents. Пример:

```python
import asyncio
from mcp import Client

async def main():
    async with Client("http://127.0.0.1:4190/mcp") as client:
        print(await client.list_tools())
        result = await client.call_tool("get_model", {
            "contract_version": "1.0",
            "model": {"model_id": "m_EXPLICIT_ID", "version_number": 1},
        })
        print(result.structured_content)

asyncio.run(main())
```

Sandbox ownership исправлен dependency commit `fe3e5ca` (cherry-pick `b4bbdac`): startup,
kill и rm относятся к owner/run/id, cleanup не удаляет чужие активные контейнеры. Временный
test guard cleanup→0 удалён; MCP использует ту же production семантику. Доказательство
не включает восстановление контейнеров старого процесса: legacy/чужие owners сохраняются
до отдельного решения оператора.

## Источники и проверки

Прочитаны 31.10.2026 официальные первичные источники:

- [MCP 2026-07-28 Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)
- [MCP 2026-07-28 versioning](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)
- [MCP 2025-11-25 legacy transport](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
- [Python SDK ASGI lifecycle](https://py.sdk.modelcontextprotocol.io/run/asgi/)
- [Pinned SDK v2.3.0 session manager](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/streamable_http_manager.py)

Проверки: `PYTHONPATH=src:tests python -m pytest -q tests/mcp`. Для обязательного реального
TLC/Docker задайте `PROVERYALKA_TLA_JAR`, `PROVERYALKA_REQUIRE_TLC=1`,
`PROVERYALKA_REQUIRE_SANDBOX=1`.
