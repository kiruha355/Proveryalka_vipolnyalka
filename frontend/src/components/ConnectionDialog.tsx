import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { ReadyInfo } from "../api/types";
import type { ThemePreference } from "../state/theme";
import type { Loadable } from "../state/types";
import { _meta as DEMO_RECORDING_META } from "../fixtures/recorded-reports.json";
import { ApiError, describeError, isAbort } from "../api/errors";
import { Close } from "./icons";

interface Props {
  adapter: "http" | "demo";
  baseUrl: string;
  ready: Loadable<ReadyInfo>;
  onApply(adapter: "http" | "demo", baseUrl: string): void;
  onCheckReady(baseUrl: string, signal: AbortSignal): Promise<ReadyInfo>;
  onClose(): void;
  theme?: ThemePreference;
  systemTheme?: "dark" | "light";
  onThemeChange?(next: ThemePreference): void;
}

type ProbeState =
  | { kind: "idle"; edited: boolean }
  | { kind: "loading"; target: string }
  | { kind: "ok"; target: string; info: ReadyInfo }
  | { kind: "error"; target: string; error: unknown };

function normalizeBaseUrl(value: string): string {
  return value.trim().replace(/\/+$/, "");
}

function readyEndpoint(normalizedUrl: string): string {
  return normalizedUrl ? `${normalizedUrl}/ready` : "/ready";
}

function briefReadyError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.kind === "network") return "Не удалось подключиться к серверу";
    if (error.kind === "malformed") return "Адрес не отвечает как сервер Проверялки";
    if (error.status === 503) return "Сервер не готов к работе";
    if (error.status !== null) return `Сервер вернул ошибку (${error.status})`;
  }
  return "Не удалось проверить подключение";
}

function technicalError(error: unknown): string {
  if (error instanceof ApiError) {
    const parts: string[] = [error.kind];
    if (error.status !== null) parts.push(`HTTP ${error.status}`);
    if (error.code) parts.push(error.code);
    return `${parts.join(" · ")}: ${error.message}`;
  }
  if (error instanceof Error) return error.message;
  return String(error);
}

export function ConnectionDialog({ adapter, baseUrl, ready, onApply, onCheckReady, onClose, theme, systemTheme, onThemeChange }: Props) {
  const [mode, setMode] = useState(adapter);
  const [url, setUrl] = useState(baseUrl);
  const [probe, setProbe] = useState<ProbeState | null>(null);
  const probeController = useRef<AbortController | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const ref = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const urlId = useId();

  const abortProbe = useCallback(() => {
    probeController.current?.abort();
    probeController.current = null;
  }, []);

  useEffect(() => () => abortProbe(), [abortProbe]);

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    ref.current?.querySelector<HTMLElement>("input:checked")?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCloseRef.current();
      if (event.key === "Tab" && ref.current) {
        const items = [...ref.current.querySelectorAll<HTMLElement>("button, input, summary, [href]")].filter((e) => !e.hasAttribute("disabled"));
        const first = items[0];
        const last = items[items.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      previous?.focus();
    };
  }, []);

  const handleUrlChange = (nextUrl: string) => {
    abortProbe();
    setUrl(nextUrl);
    setProbe({ kind: "idle", edited: true });
  };

  const handleModeChange = (nextMode: "http" | "demo") => {
    if (nextMode !== "http") {
      abortProbe();
      setProbe((prev) => {
        if (prev?.kind !== "loading") return prev;
        return prev.target === normalizeBaseUrl(baseUrl) ? null : { kind: "idle", edited: true };
      });
    }
    setMode(nextMode);
  };

  const handleCheck = () => {
    abortProbe();
    const target = normalizeBaseUrl(url);
    const controller = new AbortController();
    probeController.current = controller;
    setProbe({ kind: "loading", target });
    onCheckReady(target, controller.signal).then(
      (info) => {
        if (controller.signal.aborted || probeController.current !== controller) return;
        probeController.current = null;
        setProbe({ kind: "ok", target, info });
      },
      (error: unknown) => {
        if (controller.signal.aborted || probeController.current !== controller || isAbort(error)) return;
        probeController.current = null;
        setProbe({ kind: "error", target, error });
      },
    );
  };

  const normalizedInput = normalizeBaseUrl(url);
  const savedTarget = normalizeBaseUrl(baseUrl);

  const status: ProbeState = probe ?? (
    adapter === "http"
      ? ready.loading
        ? { kind: "loading", target: savedTarget }
        : ready.error !== null
          ? { kind: "error", target: savedTarget, error: ready.error }
          : ready.data && ready.data.status !== "demo"
            ? { kind: "ok", target: savedTarget, info: ready.data }
            : { kind: "idle", edited: false }
      : { kind: "idle", edited: false }
  );

  const diagnosticTarget = status.kind === "idle" ? normalizedInput : status.target;

  return (
    <div className="overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="dialog" role="dialog" aria-modal="true" aria-labelledby={titleId} ref={ref}>
        <header className="dialog__header">
          <h2 id={titleId}>Подключение</h2>
          <button type="button" className="icon-button" onClick={onClose} aria-label="Закрыть"><Close /></button>
        </header>

        <fieldset className="choice">
          <legend className="visually-hidden">Источник данных</legend>
          <label className="choice__option">
            <input type="radio" name="adapter" value="http" checked={mode === "http"} onChange={() => handleModeChange("http")} />
            <span>
              <strong>Сервер Проверялки</strong>
              <span className="muted">Чаты с агентом, проверка правил и сохранённая история.</span>
            </span>
          </label>
          {mode === "http" && (
            <div className="choice__detail">
              <div className="ready-line" aria-live="polite">
                {status.kind === "loading" && (
                  <span className="quiet"><span className="spinner" aria-hidden="true" />Проверка подключения…</span>
                )}
                {status.kind === "ok" && (
                  <span className="ready-line__ok">
                    Сервер доступен{status.target ? `: ${status.target}` : ""}
                  </span>
                )}
                {status.kind === "error" && (
                  <span className="ready-line__error">
                    {status.target ? `Ошибка для ${status.target}: ` : ""}{briefReadyError(status.error)}
                  </span>
                )}
                {status.kind === "idle" && status.edited && (
                  <span className="muted">Адрес изменён, проверьте подключение</span>
                )}
                <button type="button" className="button button--small button--ghost" onClick={handleCheck}>Проверить подключение</button>
              </div>
              <details className="connection-details" open={baseUrl !== "" || undefined}>
                <summary>Другой сервер</summary>
                <p>Поле нужно, если Проверялка запущена на другом компьютере. Пустое поле означает сервер, с которого открыта эта страница.</p>
                <label htmlFor={urlId}>Адрес сервера Проверялки</label>
                <input id={urlId} className="input" value={url} onChange={(e) => handleUrlChange(e.target.value)}
                  placeholder="http://127.0.0.1:8000" spellCheck={false} />
              </details>
              <details className="connection-details">
                <summary>Технические сведения</summary>
                <dl className="connection-details__list">
                  <div>
                    <dt>Конечная точка проверки</dt>
                    <dd><code>{readyEndpoint(diagnosticTarget)}</code></dd>
                  </div>
                  <div>
                    <dt>Режим маршрутизации</dt>
                    <dd>{diagnosticTarget ? "Прямой запрос по указанному адресу" : "Тот же origin (через встроенный proxy сервера интерфейса)"}</dd>
                  </div>
                  {status.kind === "ok" && (
                    <>
                      <div>
                        <dt>Статус /ready</dt>
                        <dd><code>{status.info.status}</code></dd>
                      </div>
                      {status.info.checker && (
                        <div>
                          <dt>Движок проверки (checker)</dt>
                          <dd><code>{status.info.checker}</code></dd>
                        </div>
                      )}
                      {status.info.llm_provider && (
                        <div>
                          <dt>Провайдер агента</dt>
                          <dd><code>{status.info.llm_provider}</code></dd>
                        </div>
                      )}
                      {status.info.agent_configured !== undefined && (
                        <div>
                          <dt>Агент настроен</dt>
                          <dd><code>{status.info.agent_configured ? "да" : "нет"}</code></dd>
                        </div>
                      )}
                    </>
                  )}
                  {status.kind === "error" && (
                    <>
                      <div>
                        <dt>Диагностика</dt>
                        <dd>{describeError(status.error)}</dd>
                      </div>
                      <div>
                        <dt>Детали ошибки</dt>
                        <dd><code>{technicalError(status.error)}</code></dd>
                      </div>
                    </>
                  )}
                </dl>
              </details>
            </div>
          )}
          <label className="choice__option">
            <input type="radio" name="adapter" value="demo" checked={mode === "demo"} onChange={() => handleModeChange("demo")} />
            <span>
              <strong>Демо на записанных данных</strong>
              <span className="muted">
                Готовый пример с заявкой: версия с ошибкой, исправленная версия и результаты проверки от {new Date(DEMO_RECORDING_META.recorded_at ?? "2026-10-31").toLocaleDateString("ru-RU")}.
              </span>
            </span>
          </label>
        </fieldset>

        {theme && onThemeChange && (
          <fieldset className="theme-choice">
            <legend>Тема интерфейса</legend>
            <div className="theme-choice__options" role="group" aria-label="Тема интерфейса">
              {(["dark", "light", "system"] as const).map((option) => (
                <button
                  key={option}
                  type="button"
                  className="button button--small"
                  aria-pressed={theme === option}
                  onClick={() => onThemeChange(option)}
                >
                  {option === "dark"
                    ? "Тёмная"
                    : option === "light"
                      ? "Светлая"
                      : `Как в системе (${systemTheme === "light" ? "светлая" : "тёмная"})`}
                </button>
              ))}
            </div>
          </fieldset>
        )}

        <footer className="dialog__footer">
          <button type="button" className="button button--ghost" onClick={onClose}>Отмена</button>
          <button type="button" className="button button--primary" onClick={() => onApply(mode, url.trim())}>Подключить</button>
        </footer>
      </div>
    </div>
  );
}
