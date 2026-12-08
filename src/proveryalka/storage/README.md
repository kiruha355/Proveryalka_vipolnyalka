# База данных

SQLite с нумерованными миграциями в `migrations/`. Сервер применяет новые миграции при запуске. С одной базой работает один процесс сервера.

Тексты источников, снимки репозиториев, изображения и сгенерированные файлы хранятся в базе. Файлы запусков TLC лежат в каталоге `PROVERYALKA_ARTIFACTS_PATH`, в базе сохраняются их имена и хэши.

```mermaid
erDiagram
  users ||--o{ sessions : "владелец"
  users ||--o{ user_sessions : "входы"
  users ||--o{ git_connections : "токены репозиториев"
  sessions ||--o{ agent_messages : "история"
  sessions ||--o{ sources : "материалы"
  sessions ||--o{ models : "модели"
  sessions ||--o{ runs : "запуски"
  sources ||--o{ requirements : "требования"
  sources ||--o| source_documents : "файл"
  sources ||--o| repository_source_contexts : "строки репозитория"
  sources ||--o| image_source_contexts : "разбор изображения"
  sessions ||--o{ repository_snapshots : "репозитории"
  repository_snapshots ||--o{ repository_files : "файлы коммита"
  repository_snapshots ||--o{ repository_source_contexts : "выбранные строки"
  sessions ||--o{ image_sources : "изображения"
  image_sources ||--o{ image_analyses : "разборы"
  image_analyses ||--o| image_source_contexts : "источник анализа"
  models ||--|{ model_versions : "версии"
  model_versions |o--o{ model_versions : "родитель"
  model_versions ||--o{ runs : "проверки"
  model_versions ||--o{ version_reviews : "ревью"
  model_versions ||--o{ codegen_generations : "проекты"
  runs ||--o{ run_events : "события"
  codegen_generations ||--|{ codegen_files : "файлы"
  codegen_generations ||--o{ codegen_test_runs : "запуски тестов"
  codegen_test_runs ||--o| codegen_candidate_comparisons : "сравнение с кодом"
```

| Таблица | Содержание |
|---|---|
| `sessions` | Чаты |
| `agent_messages` | История диалога в формате Agents SDK |
| `sources`, `source_documents` | Текст источника, имя и формат файла, список пропущенных частей |
| `requirements` | Требования, добавленные вместе с источником через API |
| `models`, `model_versions` | Модель и её версии, `spec` содержит BehavioralModel целиком |
| `runs`, `run_events` | Ходы агента, проверки TLC, объяснения и их события |
| `version_reviews` | Смысловые ревью и оценка влияния новой функции |
| `image_sources`, `image_analyses`, `image_source_contexts` | Изображения и результаты их разбора |
| `repository_snapshots`, `repository_files`, `repository_source_contexts` | Снимки коммитов и строки, переданные в анализ |
| `codegen_generations`, `codegen_files`, `codegen_test_runs`, `codegen_candidate_comparisons` | Сгенерированные проекты, запуски тестов, сравнение с кодом |
| `users`, `user_sessions`, `password_resets`, `auth_attempts` | Аккаунты, входы, восстановление пароля, ограничение попыток |
| `git_connections` | Зашифрованные токены закрытых репозиториев |
| `mcp_grants` | Доступ MCP-токена к моделям |
| `idempotency` | Ответы на повторные запросы с тем же ключом |

## Правила хранения

- Версия модели после создания не меняется, правка создаёт новую версию со ссылкой на родителя. Утверждение меняет только признак `approved`.
- Требования и ссылки на цитаты хранятся внутри `spec`. Требования, связанные с контрпримером, вычисляются по его переходам.
- Проверки, ревью и сгенерированные проекты привязаны к версии и её `spec_hash`.
- При удалении чата удаляются его данные и файлы запусков TLC. Пока в чате идёт запуск, сервер отвечает `409 SESSION_DELETE_BUSY`.
