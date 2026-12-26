import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/http";
import type {
  ApplicationMode,
  CodegenStatus,
  Generation,
  GenerationOptions,
  TechnicalConditions,
  VerificationState,
  VersionRef,
} from "../contract";
import { codegenErrorMessage, newActionKey, verificationDetails, type CodegenProvider } from "../provider";

const fields = {
  language: "Язык",
  platform: "Платформа",
  api_prefix: "Префикс адресов API",
} as const;
const scalarFields = Object.keys(fields) as (keyof typeof fields)[];
const modes: Record<ApplicationMode, string> = {
  template: "Только правила модели",
  agent: "Правила модели и прикладной план агента",
};
const unproven: Record<Exclude<VerificationState, "holds">, string> = {
  violated: "Проверка нашла нарушение правила. Код повторит модель вместе с этой ошибкой.",
  inconclusive: "Проверка не дала вывода по всем правилам.",
  not_checked: "Правила этой версии ещё не проверялись.",
};
const propertyStatuses: Record<string, string> = {
  PROPERTY_HOLDS: "подтверждено",
  PROPERTY_VIOLATED: "нарушено",
  MODEL_INVALID: "ошибка модели",
  TIMEOUT: "не хватило времени",
  STATE_LIMIT_REACHED: "слишком много состояний",
  ENGINE_ERROR: "сбой проверки",
};
const conditionNames: Record<string, string> = {
  python: "Python", fastapi: "FastAPI",
  memory: "В памяти", sqlite: "SQLite", "": "Без префикса",
};
const conditionLabel = (value: string) => conditionNames[value] ?? value;

/** Создание кода на Python. Версия, которую ещё не согласовали, согласуется этой же кнопкой. */
export function GenerationForm({
  provider,
  version,
  status,
  verificationState,
  propertyName,
  onApprove,
  onCancel,
  busy,
  onBusy,
  onCreated,
  onVerificationState,
  onOpenCoding,
}: {
  provider: CodegenProvider;
  version: VersionRef;
  status: CodegenStatus;
  verificationState: VerificationState | null;
  propertyName: (id: string) => string;
  onApprove: (() => Promise<void>) | undefined;
  onCancel: (() => void) | undefined;
  busy: boolean;
  onBusy: (busy: boolean) => void;
  onCreated: (generation: Generation) => void;
  onVerificationState: (state: VerificationState) => void;
  onOpenCoding?: () => void;
}) {
  const [draft, setDraft] = useState<Partial<TechnicalConditions>>({});
  const [mode, setMode] = useState<ApplicationMode>("template");
  const [error, setError] = useState<string | null>(null);
  const [gate, setGate] = useState<ReturnType<typeof verificationDetails>>(null);
  const retry = useRef<{ body: string; key: string } | null>(null);
  const lifetime = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, []);

  const supported = status.supported_conditions;
  const conditions: TechnicalConditions = {
    language: draft.language ?? supported?.language?.[0] ?? "",
    platform: draft.platform ?? supported?.platform?.[0] ?? "",
    api_prefix: draft.api_prefix ?? supported?.api_prefix?.[0] ?? "",
    storage: draft.storage ?? supported?.storage?.[0] ?? "",
    integrations: draft.integrations ?? [],
  };
  const edit = (patch: Partial<TechnicalConditions>) => {
    setDraft((current) => ({ ...current, ...patch }));
    setError(null);
    setGate(null);
  };
  const submit = async (allowUnverified: boolean) => {
    const signal = lifetime.current?.signal;
    onBusy(true);
    setError(null);
    const options: GenerationOptions = supported
      ? { allowUnverified, target: status.target, technicalConditions: conditions, applicationMode: mode }
      : { allowUnverified };
    const body = JSON.stringify(options);
    if (retry.current?.body !== body) retry.current = { body, key: newActionKey("generate") };
    try {
      if (!version.approved) await onApprove?.();
      if (signal?.aborted) return;
      const generation = await provider.createGeneration(version, options, retry.current.key, signal);
      if (signal?.aborted) return;
      retry.current = null;
      setGate(null);
      onCreated(generation);
    } catch (cause) {
      if (signal?.aborted) return;
      if (cause instanceof ApiError) retry.current = null;
      const details = verificationDetails(cause);
      if (details) {
        const statuses = details.map((item) => item.status);
        onVerificationState(!statuses.some(Boolean) ? "not_checked"
          : statuses.includes("PROPERTY_VIOLATED") ? "violated" : "inconclusive");
        setGate(details);
      } else {
        setError(codegenErrorMessage(cause));
      }
    } finally {
      if (!signal?.aborted) onBusy(false);
    }
  };
  const cannotSubmit = busy || (!version.approved && !onApprove);
  // Настройка с единственным значением выбора не даёт, поэтому её нет на экране.
  const choices = scalarFields.filter((field) => (supported?.[field]?.length ?? 0) > 1);
  const integrations = supported?.integrations ?? [];
  const storage = supported?.storage ?? [];
  const stack = [conditions.language, conditions.platform].filter(Boolean).map(conditionLabel).join(" · ");

  return (
    <form
      className="pv-generation-form"
      aria-label="Код на Python"
      onSubmit={(event) => {
        event.preventDefault();
        if (!cannotSubmit && !gate) void submit(false);
      }}
    >
      <p>Шаблон создаст отдельный сервис по правилам модели.{" "}
        {onOpenCoding && <button type="button" className="pv-link-button" disabled={busy} onClick={onOpenCoding}>
          Изменить свой проект с агентом
        </button>}
      </p>
      {verificationState && verificationState !== "holds" && !gate && <p>{unproven[verificationState]}</p>}
      {!version.approved && (
        <p>
          {onApprove
            ? `Код создаётся по согласованной модели. Вместе с кодом согласуется версия ${version.number}, отменить согласование нельзя.`
            : "Код создаётся по согласованной модели, эта версия ещё не согласована."}
        </p>
      )}
      <fieldset className="pv-generation-fields" disabled={busy}>
        <legend className="pv-visually-hidden">Настройки кода</legend>
        {storage.length > 1 && (
          <label>
            Шаблон
            <select value={conditions.storage} onChange={(event) => edit({ storage: event.target.value })}>
              {storage.map((value) => <option key={value} value={value}>{stack} · {conditionLabel(value)}</option>)}
            </select>
          </label>
        )}
        {storage.length === 1 && <strong>{stack} · {conditionLabel(conditions.storage)}</strong>}
        {conditions.storage === "memory" && <span className="pv-note">При перезапуске сервиса данные сбросятся.</span>}
        {conditions.storage === "sqlite" && <span className="pv-note">Данные сохранятся в файле SQLite между запусками.</span>}
        {supported && (
          <details>
            <summary>Другие настройки</summary>
            {choices.map((field) => (
              <label key={field}>
                {fields[field]}
                <select value={conditions[field]} onChange={(event) => edit({ [field]: event.target.value })}>
                  {supported[field]!.map((value) => <option key={value} value={value}>{conditionLabel(value)}</option>)}
                </select>
              </label>
            ))}
            {integrations.map((name) => (
              <label key={name}>
                <input type="checkbox" checked={conditions.integrations.includes(name)}
                  onChange={(event) => edit({ integrations: event.target.checked
                    ? [...conditions.integrations, name]
                    : conditions.integrations.filter((item) => item !== name) })} />
                {name}
              </label>
            ))}
            <fieldset>
              <legend>Что войдёт в код</legend>
              {(Object.keys(modes) as ApplicationMode[]).map((value) => (
                <label key={value}>
                  <input type="radio" name="application-mode" checked={mode === value} onChange={() => {
                    setMode(value);
                    edit({});
                  }} />
                  {modes[value]}
                </label>
              ))}
            </fieldset>
          </details>
        )}
      </fieldset>
      {error && <p role="alert" className="pv-codegen-error">{error}</p>}
      {gate && (
        <section className="pv-generation-gate" aria-label="Подтверждение">
          <p>Проверка не подтвердила все правила этой версии. Код повторит модель такой, какая она сейчас.</p>
          {gate.length > 0 && (
            <ul>{gate.map((property) => (
              <li key={property.property_id}>
                {propertyName(property.property_id)}: {property.status ? propertyStatuses[property.status] ?? property.status : "не проверено"}
              </li>
            ))}</ul>
          )}
        </section>
      )}
      <div className="pv-files__bar">
        {gate ? (
          <button type="button" className="pv-button pv-button--primary" disabled={cannotSubmit} onClick={() => void submit(true)}>
            {busy ? "Создание…" : "Всё равно создать код"}
          </button>
        ) : (
          <button type="submit" className="pv-button pv-button--primary" disabled={cannotSubmit}>
            {busy ? "Создание…" : version.approved ? "Создать код" : "Согласовать модель и создать код"}
          </button>
        )}
        {(gate || onCancel) && (
          <button type="button" className="pv-button" disabled={busy}
            onClick={() => (gate ? setGate(null) : onCancel?.())}>
            Отмена
          </button>
        )}
      </div>
    </form>
  );
}
