
export type ApiErrorKind = "network" | "http" | "malformed" | "aborted" | "unsupported";

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number | null;
  readonly code: string | null;
  readonly details: unknown[];

  constructor(kind: ApiErrorKind, message: string, options: { status?: number | null; code?: string | null; details?: unknown[] } = {}) {
    super(message);
    this.name = "ApiError";
    this.kind = kind;
    this.status = options.status ?? null;
    this.code = options.code ?? null;
    this.details = options.details ?? [];
  }

  /** A retry with the same idempotency key cannot create a second effect. */
  get retryable(): boolean {
    if (this.kind === "network" || this.kind === "malformed") return true;
    if (this.kind !== "http" || this.status === null) return false;
    return this.status === 408 || this.status === 429 || this.status >= 500;
  }
}

export function isAbort(error: unknown): boolean {
  return (error instanceof ApiError && error.kind === "aborted")
    || (error instanceof DOMException && error.name === "AbortError");
}

export function requiresSignIn(error: unknown): boolean {
  return error instanceof ApiError && (
    (error.status === 401 && error.code !== "INVALID_CREDENTIALS")
    || (error.status === 403 && error.code === "CSRF_INVALID")
  );
}

// User-facing text for backend error codes. Messages name the next action.
const CODE_TEXT: Record<string, string> = {
  AUTH_REQUIRED: "Сессия истекла. Повторите действие после входа.",
  CSRF_INVALID: "Не удалось подтвердить запрос. Повторите действие после входа.",
  NOT_FOUND: "Объект не найден на сервере.",
  SOURCE_NOT_FOUND: "Источник модели не найден в этой сессии.",
  INVALID_CHECK: "Выберите существующие свойства и допустимые лимиты.",
  IDEMPOTENCY_CONFLICT: "Этот запрос уже отправлен с другим содержимым. Отправьте его заново.",
  SESSION_DELETE_BUSY: "В чате ещё идёт работа. Дождитесь её завершения и удалите чат.",
  REVIEW_BUSY: "Сервер выполняет другую сверку. Повторите через минуту.",
  MODEL_OUTPUT_INVALID: "Ответ агента не прошёл проверку структуры или ссылок на источник. Повторите запрос.",
  INVALID_APPLICATION_PLAN: "Агент не смог связать код приложения с моделью. Повторите генерацию.",
  APPLICATION_PLANNER_FAILED: "Агент не подготовил код приложения. Повторите генерацию.",
  SESSION_BUSY: "В этой сессии агент ещё работает. Дождитесь завершения или остановите его.",
  CODING_TURN_BUSY: "На момент запроса проект был занят другой операцией.",
  INPUT_LIMIT: "Текст пустой или длиннее допустимого лимита сервера.",
  QUEUE_FULL: "Очередь сервера заполнена. Повторите через несколько секунд.",
  INVALID_CURSOR: "Сервер не знает позицию потока событий; события загружаются заново.",
  CHECK_PENDING: "Проверка ещё не завершена.",
  ARTIFACT_NOT_FOUND: "Файлы этого запуска недоступны.",
  STORAGE_UNAVAILABLE: "Хранилище сервера временно недоступно. Повторите позже.",
  SHUTTING_DOWN: "Сервер останавливается. Повторите после перезапуска.",
  COMPONENT_UNAVAILABLE: "Эта функция сервера не подключена.",
  DEPENDENCY_UNAVAILABLE: "Сервер не готов: недоступны SQLite или Java/TLC.",
  INVALID_REQUEST: "Сервер отклонил запрос как некорректный.",
  MODEL_INVALID: "Сервер отклонил модель как некорректную.",
  SOURCE_ALREADY_ANALYZED: "Этот разбор уже используется в диалоге.",
  UNSUPPORTED_IMAGE: "Выберите PNG, JPEG или WebP с одним кадром.",
  IMAGE_TYPE_MISMATCH: "Тип файла не соответствует содержимому изображения.",
  IMAGE_TOO_LARGE: "Размер файла или разрешение превышает лимит сервера.",
  IMAGE_INVALID: "Изображение повреждено или не соответствует формату.",
  IMAGE_MULTIFRAME: "Выберите изображение с одним кадром.",
  IMAGE_SOURCE_CORRUPT: "Сохранённое изображение повреждено.",
  IMAGE_ANALYSIS_BUSY: "Дождитесь завершения текущего разбора и повторите.",
  IMAGE_ANALYSIS_RUNNING: "Этот разбор ещё выполняется.",
  IMAGE_ANALYSIS_INTERRUPTED: "Разбор прерван. Запустите его снова.",
  PROVIDER_IMAGE_UNSUPPORTED: "Подключённый провайдер не поддерживает анализ изображений.",
  // Run error codes (Run.error_code / SSE error event)
  CANCELLED: "Остановлено пользователем.",
  SERVER_RESTARTED: "Сервер перезапустился во время выполнения. Результата нет; запустите заново.",
  RUN_TIMEOUT: "Агент не уложился в лимит времени.",
  AGENT_FAILED: "Агент завершился с ошибкой.",
  CHECK_FAILED: "Проверка завершилась сбоем сервера. Результата нет.",
  PENDING_MESSAGE: "Предыдущее сообщение не обработано. Повторите его, прежде чем писать новое.",
  CONTEXT_LIMIT: "Контекст диалога слишком велик для одного запуска агента.",
  REPOSITORY_ACCESS_REQUIRED: "Репозиторий не найден или закрыт. Проверьте адрес и ветку.",
  REPOSITORY_ACCESS_DENIED: "Хостинг отказал в чтении репозитория. Проверьте права подключения.",
  REPOSITORY_EMPTY: "У репозитория нет ветки по умолчанию. Создайте или выберите её на хостинге.",
  REPOSITORY_URL_DENIED: "Укажите HTTPS-адрес проекта на GitHub или GitLab без ветки и пути к файлу.",
  REPOSITORY_BRANCH_CHANGED: "Ветка обновилась после выбора. Загрузите список веток заново и проверьте коммит.",
  REPOSITORY_REVISION_INVALID: "Ревизия не найдена. Проверьте имя ветки или SHA коммита.",
  REPOSITORY_FILE_AMBIGUOUS: "В снимке несколько файлов с таким именем. Укажите путь от корня репозитория.",
  REPOSITORY_FILE_UNAVAILABLE: "В снимке нет запрошенного файла. Проверьте путь и список пропущенных файлов.",
  REPOSITORY_REFERENCE_INVALID: "Цитата выходит за границы файла. Откройте снимок и проверьте выбранные строки.",
  REPOSITORY_FILE_SIZE_LIMIT: "В репозитории есть слишком большой текстовый файл. Приложите нужные файлы к чату отдельно.",
  REPOSITORY_INVALID_BRANCHES: "Хостинг вернул неполные данные о ветках. Можно указать коммит вручную.",
  REPOSITORY_RATE_LIMIT: "Хостинг ограничил число запросов. Повторите позже.",
  REPOSITORY_BUSY: "Идёт загрузка других репозиториев. Повторите чуть позже.",
  REPOSITORY_SIZE_LIMIT: "Репозиторий превышает лимит загрузки. Можно приложить нужные файлы к чату.",
  REPOSITORY_UNAVAILABLE: "Не удалось связаться с хостингом. Проверьте адрес и повторите.",
  REPOSITORY_CREDENTIAL_UNAVAILABLE: "Подключение недоступно для этого репозитория. Проверьте доступ на чтение.",
  REPOSITORY_TIMEOUT: "Хостинг не ответил вовремя. Повторите запрос.",
  CREDENTIAL_INACTIVE: "Подключение отозвано или срок действия токена истёк.",
  CONNECTION_KEY_REQUIRED: "Сервер ещё не настроен для хранения токенов.",
  REPOSITORY_CONTEXT_LIMIT: "Сократите диапазоны или количество выбранных файлов.",
  REPOSITORY_NO_CONTEXT: "В снимке нет подходящих фрагментов. Выберите диапазоны файлов вручную.",
  PROVIDER_TIMEOUT: "LLM-провайдер не ответил вовремя.",
  PROVIDER_RATE_LIMIT: "LLM-провайдер ограничил запросы: проверьте квоту.",
  PROVIDER_UNAVAILABLE: "LLM-провайдер недоступен.",
  LLM_NOT_CONFIGURED: "Агент не настроен на сервере. Обратитесь к администратору.",
  SANDBOX_UNAVAILABLE: "Сейчас запустить код для проверки не удалось. Повторите попытку позже.",
  PROVIDER_AUTH: "LLM-провайдер не принял ключ.",
  PROVIDER_NOT_FOUND: "Модель или адрес LLM-провайдера не найдены.",
  PROVIDER_ERROR: "LLM-провайдер вернул ошибку.",
  TURN_LIMIT: "Агент превысил лимит шагов.",
  INVALID_CHECKER_RESULT: "Результат проверки не совпал с моделью.",
  DEMO_NOT_RECORDED: "Для этих лимитов нет записанного результата: демо-режим не запускает TLC.",
  UNSUPPORTED_DOCUMENT: "В этом файле нет текста, который можно прочитать. Подойдут документы, таблицы, презентации, PDF, исходный код и архивы ZIP или TAR.",
  DOCUMENT_TOO_LARGE: "Файл слишком большой для загрузки.",
  DOCUMENT_TIME_LIMIT: "Файл слишком сложный: текст не удалось извлечь за минуту. Загрузите его по частям.",
  DOCUMENT_EMPTY: "Файл пустой или не содержит текста.",
  DOCUMENT_INVALID: "Не удалось прочитать содержимое файла. Проверьте, что файл не повреждён.",
  DOCUMENT_ENCRYPTED: "Файл защищён паролем. Снимите пароль и загрузите его снова.",
  DOCUMENT_NO_TEXT: "В PDF только изображения страниц. Приложите нужные страницы как PNG или JPEG.",
  DOCUMENT_IS_IMAGE: "Это изображение. Приложите его в формате PNG, JPEG или WebP.",
  DOCUMENT_LEGACY_OFFICE: "Это старый формат Office. Сохраните файл как DOCX, XLSX или PPTX.",
  DOCUMENT_ARCHIVE_UNSUPPORTED: "Архив этого вида не читается. Упакуйте файлы в ZIP или TAR.",
  ARCHIVE_NO_TEXT: "В архиве нет файлов с текстом. Изображения приложите по одному.",
  ARCHIVE_TOO_LARGE: "В архиве слишком много данных. Оставьте в нём файлы с требованиями и загрузите снова.",
};

export function describeCode(code: string | null | undefined): string | null {
  if (!code) return null;
  return CODE_TEXT[code] ?? null;
}

export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.kind === "network") return "Нет связи с сервером. Проверьте, что API запущен, и повторите.";
    if (error.kind === "malformed") return `Сервер вернул ответ в неожиданном формате: ${error.message}`;
    if (error.kind === "unsupported") return error.message;
    if (requiresSignIn(error)) return CODE_TEXT[error.code ?? "AUTH_REQUIRED"] ?? CODE_TEXT.AUTH_REQUIRED!;
    if (error.code === "REPOSITORY_REVIEW_QUOTE_INVALID") return error.message;
    const known = describeCode(error.code);
    if (error.status === 403) return known ?? "Доступ отклонён сервером.";
    const status = error.status ? `HTTP ${error.status}` : "HTTP";
    return known ? known : `${status}${error.code ? ` · ${error.code}` : ""}: ${error.message}`;
  }
  if (error instanceof Error) return error.message;
  return String(error);
}
