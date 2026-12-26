# Репозитории как источники анализа

Модуль issue [#46](https://github.com/kiruha355/Proveryalka_vipolnyalka/issues/46):
импорт из GitHub и GitLab в режиме чтения, неизменяемый снимок коммита, индекс и выбранные
фрагменты для существующего аналитика. Production transport не вызывает `git`,
shell или инструменты из репозитория. Архив разбирается в памяти без filesystem extraction.

## Импорт и обновление

`RepositoryService(store, limits=RepositoryLimits(), host_policy=RepositoryHost(),
credential_provider=None)` использует существующий `SQLiteStore`.
После `store.initialize()` вызвать `service.initialize()`; migration
`008_repository_snapshots.sql` идемпотентна и добавляет отдельные таблицы.
Функция не меняет `PRAGMA user_version`; основной registry включает `008_repository_snapshots.sql` после миграции изображений 007.
Новые DTO находятся в `dto.py`, общий `Source.kind="text"` сохраняется.

```python
service = RepositoryService(store)
service.initialize()
snapshot = service.import_snapshot(session_id, {
    "remote_url": "https://github.com/kiruha355/Proveryalka_vipolnyalka",
    "ref": "HEAD",
}, "repo-import-1")
next_snapshot = service.refresh(session_id, snapshot["id"], {"ref": "HEAD"}, "repo-refresh-2")
```

`POST /api/repositories/branches` принимает `remote_url`, необязательные `credential_ref` и `page` с 1.
Запрос возвращает имена веток с SHA и признак `has_more`, не создавая чат и не загружая архив.
На первой странице основная ветка указана в `default_branch` и вынесена в начало списка.
При импорте и обновлении передайте имя выбранной ветки в `ref`, а показанный SHA в
`expected_commit_sha`. Если ветка сдвинулась, сервер вернёт `409 REPOSITORY_BRANCH_CHANGED`
без нового снимка. При ручном вводе ревизии поле `expected_commit_sha` можно опустить.

HTTPS API разрешает ref в полный SHA коммита. Архив запрашивается только по SHA.
Refresh всегда создаёт новый snapshot ID с `parent_snapshot_id`, даже если commit
не изменился. Старый снимок остаётся доступен после обновления и перезапуска.
Повтор того же idempotency key возвращает прежний результат без нового fetch;
изменённое тело с прежним ключом даёт `409 IDEMPOTENCY_CONFLICT`.
Snapshot содержит `remote_url`, `commit_sha`, `branch` (при выборе из списка), `manifest_sha256`, `policy_version`,
`files[{path,sha256,size_bytes,lines,provenance_url}]`, счётчики исключений.
Manifest хеширует отсортированный индекс, commit, remote, policy и счётчики исключений.
Hash файла считается от исходных UTF-8 bytes; CRLF сохраняется, строки считаются по LF.

## Передача в анализ

Вход `RepositorySelection` не принимает клиентский текст, host paths, transport,
новые лимиты или инструкции. Клиент выбирает до 20 файлов и диапазоны:

```json
{
  "manifest_sha256": "<64 hex из snapshot>",
  "files": [{
    "path": "README.md",
    "sha256": "<64 hex из индекса>",
    "start_line": 2,
    "end_line": 12
  }]
}
```

`materialize(session_id, snapshot_id, selection, key)` проверяет принадлежность
сессии, manifest и текущий hash сохранённого содержимого. Возвращает
`RepositoryContext{snapshot_id,commit_sha,manifest_sha256,excerpts,source}`;
`excerpts` содержат диапазоны, текст, ссылку commit/file/line и `source_start/source_end`.
Сохраняются только выбранные фрагменты в обычном `Source`, с отдельной записью
`repository_source_contexts` для происхождения и integrity-check. В LLM не передаётся
весь индекс, архив или невыбранные файлы. По умолчанию суммарно до 48 KiB и 800 строк,
включая заголовки. Нельзя выбирать один файл несколько раз или выходить за конец файла.

`analyze(session_id,snapshot_id,selection,key,backend)` материализует контекст,
повторно сверяет его с серверным snapshot и вызывает существующий
`backend.call("send_message", session_id=..., body={"source_id":...}, key=...)`.
Это настоящий путь в `ApplicationBackend -> run_analyst -> start_dialogue`.
Снимок можно добавить в начатый диалог. Аналитик сохраняет согласованные правила
и просит пользователя разрешить расхождения. При незавершённом ходе сначала нужно
дождаться результата, повторить ход или отменить его.

`POST /{snapshot_id}/selection` принимает описание процесса в `query`. Сервер
ранжирует файлы по именам и совпадениям с запросом, учитывает Python-импорты
и возвращает диапазоны строк и покрытие чтения. Результат подходит для `/context`
или `/analysis`. В интерфейсе диапазоны видны перед отправкой аналитику.
Точный путь или однозначное имя файла из индекса имеют приоритет, в том числе для
конфигурации и файлов без расширения. Запрос «только package.json» ограничит
подбор этим файлом. Для списка укажите «только package.json и src/App.js».
Имена без расширения пишите с тем же регистром, что и в снимке, либо явно
укажите файл, например «только файл LICENSE». При отсутствии Next.js в снимке
запрос «проверь только Next.js» сохраняет поиск по теме. Для строгого выбора
файла напишите «только ./Next.js» или «только файл Next.js».
Выражения GET/POST и CI/CD остаются темами поиска. Кавычки охватывают
имя целиком, поэтому «license renewal» не выбирает LICENSE. Явно запрошенный
исключённый файл, например «только файл yarn.lock», даёт ошибку 422.
Если имя неоднозначно, укажите путь от корня репозитория. При отсутствии файла
или пустом файле измените запрос перед повторным подбором.
После открытия снимка восстанавливаются последний запрос и выбранные диапазоны.
Сверка с моделью сохраняет собственную выборку отдельно и повторно использует её при сбое провайдера.

Можно отдельно сохранить `/context`, затем вызвать существующий
`POST /api/sessions/{id}/messages` с `source_id`. Для проверок перед таким вызовом
доступен `validate_source(session_id,source_id)` без дополнительных записей.
`locate_reference(session_id,source_id,start,end)` переводит `SourceRef` из аналитика
в `{snapshot_id,commit_sha,path,sha256,start_line,end_line,provenance_url}`.
Ссылка должна лежать внутри содержимого одного выбранного фрагмента;
цитата metadata/header не превращается в ложную ссылку на код.

Файлы остаются данными в user/source payload. Они не добавляются в system instructions;
существующая инструкция аналитика запрещает менять роль по исходным текстам.
Тесты подтверждают состав payload, а не устойчивость реального LLM к любому prompt injection.

## HTTP и потребители MCP/frontend

`create_repository_router(service,backend)` подключается к существующему FastAPI app.
Использует его error handlers и backend lifecycle, своего сервера не запускает.

`POST /api/sessions/from-repository` принимает `RepositoryImport` и возвращает
`201 {session, snapshot}`. Первый снимок и чат сохраняются одной транзакцией
после успешной загрузки и индексации. Повторите запрос с тем же `Idempotency-Key`,
если ответ потерялся. Ошибка `422 REPOSITORY_REVISION_INVALID` при чтении
коммита GitHub означает, что нужно проверить имя ветки или SHA.

| Метод | `/api/sessions/{session_id}/repositories` | Результат |
|---|---|---|
| POST | пустой suffix | `201 RepositorySnapshot` |
| GET | пустой suffix, `limit/offset` | список snapshot |
| GET | `/{snapshot_id}` | индекс snapshot |
| POST | `/{snapshot_id}/selection` | диапазоны автоматически подобранных файлов |
| POST | `/{snapshot_id}/refresh` | новый snapshot |
| POST | `/{snapshot_id}/context` | `201 RepositoryContext` |
| GET | `/{snapshot_id}/context` | последний пользовательский контекст с диапазонами и запросом или `null` |
| POST | `/{snapshot_id}/analysis` | `202 Run` существующего аналитика |

Для импорта, обновления, сохранения контекста и анализа нужен `Idempotency-Key`
длиной 1–128 символов. При повторе автоподбора с тем же ключом и запросом
сервер возвращает сохранённые диапазоны. При переключении между ручным выбором
и автоподбором нужен новый ключ, даже если итоговые диапазоны совпадают.
Для `/analysis` ключи входят также в существующий scope `agent:{session_id}`.
Для каждого нового анализа используйте отдельный ключ. MCP #47 может вызывать
те же методы сервиса без HTTP loopback с `session_id` и DTO выбора файлов.

## Запись файлов в репозиторий

`publish.py` создаёт новую ветку от основной и один коммит с каталогами `<имя>/tla` и `<имя>/python`. Каталог Python появляется, когда передан `generation_id` той же версии. Существующая ветка даёт `409`, пустой репозиторий `422 REPOSITORY_EMPTY`. Токен приходит в теле `POST /publications`, используется в одном запросе и не сохраняется. Запрос на слияние пользователь открывает по `review_url`.

## Ограничения транспорта и доступа

Поддерживаются GitHub и GitLab. `RepositoryHost` позволяет оператору
задать точные remote/API/archive hosts для GitHub-compatible публичного HTTPS сервиса.
По умолчанию GitLab использует `gitlab.com`. Для отдельной установки оператор задаёт
`PROVERYALKA_GITLAB_HOST`. Для GitLab путь включает вложенные группы, ветка
разрешается в SHA через API, архив загружается по SHA, ссылки используют `/-/blob/`.
Настройки хостов и учётные данные задаются на сервере.
URL с credentials, query, fragment, портом, encoded traversal и чужим host отклоняются.
Каждый HTTP-hop проверяет allowlist и все DNS-ответы, запрещает private/link-local/loopback/
multicast/reserved и IPv6 transition addresses. Соединение идёт к уже проверенному
числовому адресу, TLS проверяет исходное имя. Proxy env, netrc и Git credentials не читаются.
Authorization снимается при смене host. Redirects ограничены четырьмя запросами.
DNS ожидание и вся HTTPS-операция имеют deadline; число resolver workers ограничено четырьмя.
Одновременно на service допускается два импорта.

`credential_ref` — зарегистрированная ссылка оператора, не token. Только внедрённый
`CredentialProvider.authorization(reference,canonical_remote)` может вернуть ephemeral
Authorization. Provider обязан сам проверить reference/remote scope; модуль не читает
профили, env secrets, ключи, конфигурацию аккаунтов. Без provider запрос с reference даёт
`403 REPOSITORY_CREDENTIAL_UNAVAILABLE`. Без reference public flow работает без секретов.
401/404 upstream возвращают `REPOSITORY_ACCESS_REQUIRED` (отсутствие repo/ref или private
access не различаются провайдером); 403 — `REPOSITORY_ACCESS_DENIED`, 429 — rate limit.
Ни одна ошибка доступа не превращается в успешный пустой snapshot.

Предлагаемые значения продуктовой политики v1: download 8 MiB, expanded tar 32 MiB,
индекс 4 MiB/1000 файлов, один текст 256 KiB, 5000 archive entries, fetch/index 30 секунд.
Серверные лимиты меняются через `RepositoryLimits`, не через репозиторий.
SQLite использует существующий transaction timeout до 10 секунд отдельно от fetch/index.
Превышение размера или числа допустимых файлов отклоняет импорт целиком.
Если `package-lock.json`, `npm-shrinkwrap.json` или `pnpm-lock.yaml` превышает
лимит одного файла, он пропускается со счётчиком `oversized_dependency_lock`.
Небольшие файлы этих типов остаются в снимке.
Небезопасные/повторные paths также отклоняют архив целиком. Symlinks, hardlinks, special files,
submodules и LFS pointers не читаются; hooks, filters и код не выполняются.

Обязательные исключения: `.git`, `.env*`, credentials, runtime caches, dependencies,
бинарные и не-UTF-8 файлы. Дополнительное консервативное предложение v1 — allowlist текстовых
расширений, исключение lock-файлов, build/cache каталогов и целого файла при совпадении
с шаблоном секрета. Полный список в `policy.py`, причины видны в счётчиках без содержимого
или потенциально чувствительных filenames исключённых файлов. Scanner распознаёт private
keys, известные token formats, JWT, Bearer, credential URLs и именованные secret assignments.
Он не может доказать отсутствие произвольно названного секрета в обычном тексте;
это ограничение deterministic scanner, а не гарантия DLP. Provider-level LLM проверки не запускались.

## Проверки

```sh
.venv/bin/python -m pytest -q \
  tests/test_repositories.py tests/test_repositories_http.py tests/test_repositories_transport.py
```

Fixtures используют реальные git commit/tree/blob через фиксированные plumbing команды,
без checkout и smudge filters. Local transport определён исключительно в tests;
production API не принимает host path. HTTP-тесты используют основной `create_app`, настоящий SQLite/ApplicationBackend/run_analyst
и scripted `generate_state`; Docker для этих тестов отключён. Production router и recovery
подключены в основном приложении.
