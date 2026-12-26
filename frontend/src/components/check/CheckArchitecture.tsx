import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import type { ProveryalkaApi } from "../../api/api";
import { ApiError, describeError, isAbort } from "../../api/errors";
import type { ArtifactEntry, ModelVersion, VerificationResult } from "../../api/types";
import type { Loadable } from "../../state/types";
import { QuietStatus } from "../Notice";
import { Download } from "../icons";

const MAX_PREVIEW_BYTES = 256 * 1024;

interface Props {
  api: ProveryalkaApi;
  version: ModelVersion;
  result: VerificationResult;
  runId: string;
  artifacts: Loadable<ArtifactEntry[]>;
  artifactsEnabled: boolean;
  archiveWarning?: string;
  selectedFile: string | null;
  onSelectFile(name: string): void;
}

interface QuickTab {
  name: string;
  label: string;
}

const TLA_KEYWORDS = new Set([
  "MODULE", "EXTENDS", "VARIABLES", "VARIABLE", "CONSTANTS", "CONSTANT",
  "UNCHANGED", "BOOLEAN", "TRUE", "FALSE", "IF", "THEN", "ELSE", "LET", "IN",
  "SPECIFICATION", "INVARIANT", "CONSTRAINT", "PROPERTY", "INIT", "NEXT",
]);

function tlaIdentifier(prefix: string, id: string): string {
  const clean = id.replace(/[^A-Za-z0-9_]/g, "_");
  return `${prefix}_${clean}`;
}

function quickTabsFor(result: VerificationResult, files: ArtifactEntry[]): QuickTab[] {
  const names = new Set(files.map((f) => f.name));
  // The checker disambiguates IDs differing only by case with a numeric suffix.
  const base = `properties/${result.property_id}`;
  const dir = files.find(({ name }) => name.startsWith(`${base}-`))?.name.split("/", 2).join("/") ?? base;
  const bounded = names.has(`${dir}/bounded/Spec.cfg`);
  const traceLabel = result.trace.length ? "Трасса JSON" : "Диагностика TLC (JSON)";
  const candidates: QuickTab[] = [
    { name: "Spec.tla", label: "Spec.tla" },
    { name: `${dir}/Spec.cfg`, label: "Spec.cfg" },
    { name: `${dir}/tlc.stdout.log`, label: "Журнал TLC" },
    { name: "sany.stdout.log", label: "Проверка SANY" },
    { name: `${dir}/bounded/Spec.cfg`, label: "Bounded Spec.cfg" },
    { name: `${dir}/bounded/tlc.stdout.log`, label: "Bounded TLC" },
    { name: `${dir}/bounded/trace.json`, label: traceLabel },
    { name: `${dir}/trace.json`, label: bounded ? "Выход за границы (JSON)" : traceLabel },
  ];
  return candidates.filter((item) => names.has(item.name));
}

function tokenizeTlaLine(line: string) {
  const commentIndex = line.indexOf("\\*");
  const code = commentIndex >= 0 ? line.slice(0, commentIndex) : line;
  const comment = commentIndex >= 0 ? line.slice(commentIndex) : "";
  const parts = code.split(/("[^"]*"|\b[A-Za-z_][A-Za-z0-9_]*\b|\b\d+\b)/g);

  return (
    <>
      {parts.map((part, index) => {
        if (!part) return null;
        if (part.startsWith('"')) return <span key={index} className="tla-tok--string">{part}</span>;
        if (/^\d+$/.test(part)) return <span key={index} className="tla-tok--number">{part}</span>;
        if (TLA_KEYWORDS.has(part)) return <span key={index} className="tla-tok--keyword">{part}</span>;
        if (/^(?:TypeOK|Init|Next|Spec|LimitStates|LimitDepth)$/.test(part)) {
          return <span key={index} className="tla-tok--symbol">{part}</span>;
        }
        return <Fragment key={index}>{part}</Fragment>;
      })}
      {comment && <span className="tla-tok--comment">{comment}</span>}
    </>
  );
}

function isTlaFile(name: string): boolean {
  return name.endsWith(".tla") || name.endsWith(".cfg");
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes.toLocaleString("ru-RU")} Б`;
  return `${(bytes / 1024).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} КБ`;
}

export function CheckArchitecture({
  api,
  result,
  runId,
  artifacts,
  artifactsEnabled,
  archiveWarning,
  selectedFile,
  onSelectFile,
}: Props) {
  const files = artifacts.data ?? [];
  const quickTabs = useMemo(() => quickTabsFor(result, files), [result, files]);

  const effectiveFile = useMemo(() => {
    if (selectedFile && files.some((item) => item.name === selectedFile)) return selectedFile;
    return quickTabs[0]?.name ?? files[0]?.name ?? null;
  }, [selectedFile, files, quickTabs]);

  const activeEntry = useMemo(
    () => (effectiveFile ? files.find((item) => item.name === effectiveFile) ?? null : null),
    [effectiveFile, files],
  );

  const cache = useRef(new Map<string, string>());
  const [content, setContent] = useState<{ key: string; text: string | null; loading: boolean; error: unknown }>({
    key: "",
    text: null,
    loading: false,
    error: null,
  });
  const [downloading, setDownloading] = useState(false);
  const [attempt, setAttempt] = useState(0);

  const canInlineLoad = Boolean(artifactsEnabled && api.downloadArtifact && effectiveFile && activeEntry);
  const tooLarge = Boolean(activeEntry && activeEntry.size > MAX_PREVIEW_BYTES);

  useEffect(() => {
    if (!canInlineLoad || !effectiveFile || tooLarge) return;
    const cacheKey = `${runId}:${effectiveFile}`;
    const cached = cache.current.get(cacheKey);
    if (cached !== undefined) {
      setContent({ key: cacheKey, text: cached, loading: false, error: null });
      return;
    }
    const controller = new AbortController();
    setContent({ key: cacheKey, text: null, loading: true, error: null });
    api.downloadArtifact!(runId, effectiveFile, controller.signal)
      .then((blob) => blob.text())
      .then((text) => {
        if (controller.signal.aborted) return;
        cache.current.set(cacheKey, text);
        setContent({ key: cacheKey, text, loading: false, error: null });
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted && !isAbort(error)) {
          setContent({ key: cacheKey, text: null, loading: false, error });
        }
      });
    return () => controller.abort();
  }, [api, canInlineLoad, effectiveFile, runId, tooLarge, attempt]);

  const downloadCurrent = async () => {
    if (!effectiveFile || !api.downloadArtifact || downloading) return;
    setDownloading(true);
    try {
      const blob = await api.downloadArtifact(runId, effectiveFile);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = effectiveFile.split("/").pop() ?? effectiveFile;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    } finally {
      setDownloading(false);
    }
  };

  const propSymbol = tlaIdentifier("p", result.property_id);
  const boundedSymbol = tlaIdentifier("b", result.property_id);
  const stats = result.statistics;
  const activeKey = effectiveFile ? `${runId}:${effectiveFile}` : "";
  const activeText = content.key === activeKey ? content.text : null;
  const activeLoading = content.key === activeKey && content.loading;
  const activeError = content.key === activeKey ? content.error : null;

  const extraTab = effectiveFile && !quickTabs.some((tab) => tab.name === effectiveFile)
    ? { name: effectiveFile, label: effectiveFile.split("/").pop() ?? effectiveFile }
    : null;
  const allTabs = extraTab ? [...quickTabs, extraTab] : quickTabs;

  const lines = useMemo(() => (activeText !== null ? activeText.replace(/\r\n/g, "\n").split("\n") : []), [activeText]);
  const highlightTla = Boolean(effectiveFile && isTlaFile(effectiveFile));

  if (!artifactsEnabled) return null;

  return (
    <section className="check-arch" aria-label="Код и журналы проверки">
      <header className="check-arch__head">
        <h3>Код и журналы проверки</h3>
        <div className="check-arch__meta">
          {result.engine && <span>{result.engine.name} {result.engine.version}</span>}
          {stats.distinct_states !== null && stats.distinct_states !== undefined && (
            <span>Состояний: {stats.distinct_states.toLocaleString("ru-RU")}</span>
          )}
          {stats.depth !== null && stats.depth !== undefined && <span>Глубина: {stats.depth}</span>}
          {stats.elapsed_seconds !== null && stats.elapsed_seconds !== undefined && (
            <span>{stats.elapsed_seconds.toLocaleString("ru-RU", { maximumFractionDigits: 2 })} с</span>
          )}
          <code>{result.spec_hash.slice(0, 12)}</code>
        </div>
        {archiveWarning && <p className="warn-text small" role="note">{archiveWarning}</p>}
      </header>

      <div className="check-arch__viewer">
        {artifacts.loading && files.length === 0 && <QuietStatus busy>Загрузка кода и журналов запуска</QuietStatus>}
        {artifacts.error !== null && files.length === 0 && (
          <p className="muted small">
            {artifacts.error instanceof ApiError && artifacts.error.code === "ARTIFACT_NOT_FOUND"
              ? "Журналы этого запуска недоступны. Результат проверки сохранён."
              : describeError(artifacts.error)}
          </p>
        )}
        {allTabs.length > 0 && effectiveFile && (
          <>
            <div className="arch-tabs" role="tablist" aria-label="Код и журналы проверки">
              {allTabs.map((tab) => (
                <button
                  key={tab.name}
                  type="button"
                  role="tab"
                  className="arch-tab"
                  aria-selected={tab.name === effectiveFile}
                  onClick={() => onSelectFile(tab.name)}
                >
                  {tab.label}
                </button>
              ))}
            </div>

            <div className="arch-code">
              <div className="arch-code__bar">
                <code className="arch-code__path">{effectiveFile}</code>
                <div className="arch-code__actions">
                  {activeEntry && <span className="muted small">{formatSize(activeEntry.size)}</span>}
                  {api.downloadArtifact ? (
                    <button
                      type="button"
                      className="button button--small button--ghost"
                      onClick={() => void downloadCurrent()}
                      disabled={downloading}
                    >
                      <Download size={14} /> Скачать
                    </button>
                  ) : (
                    <a
                      className="button button--small button--ghost"
                      href={api.artifactUrl(runId, effectiveFile)}
                      download={effectiveFile.split("/").pop()}
                    >
                      <Download size={14} /> Скачать
                    </a>
                  )}
                </div>
              </div>

              {tooLarge ? (
                <p className="arch-code__state muted">
                  Файл больше {formatSize(MAX_PREVIEW_BYTES)}. Скачайте его для полного просмотра.
                </p>
              ) : !api.downloadArtifact ? (
                <p className="arch-code__state muted">
                  Встроенный просмотр недоступен для этого подключения. Используйте кнопку «Скачать».
                </p>
              ) : activeLoading ? (
                <div className="arch-code__state"><QuietStatus busy>Загрузка файла</QuietStatus></div>
              ) : activeError !== null ? (
                <p className="arch-code__state warn-text" role="alert">{describeError(activeError)}{" "}
                  <button type="button" className="link-button" onClick={() => setAttempt(n => n + 1)}>Повторить</button>
                </p>
              ) : activeText !== null ? (
                lines.length === 1 && lines[0] === "" ? (
                  <p className="arch-code__state muted">Файл пустой.</p>
                ) : (
                  <div className="arch-code__scroll" role="region" aria-label={`Содержимое ${effectiveFile}`} tabIndex={0}>
                    <div className="arch-code__lines">
                      {lines.map((line, index) => {
                        const isSelectedProp = highlightTla && (
                          line.startsWith(`${propSymbol} ==`)
                          || line.startsWith(`${boundedSymbol} ==`)
                          || line.includes(`INVARIANT ${propSymbol}`)
                          || line.includes(`INVARIANT ${boundedSymbol}`)
                        );
                        return (
                          <div key={index} className={`arch-code__line${isSelectedProp ? " is-marked" : ""}`}>
                            <span className="arch-code__no" aria-hidden="true">{index + 1}</span>
                            <span className="arch-code__text">
                              {highlightTla ? tokenizeTlaLine(line) : line}
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )
              ) : null}
            </div>
          </>
        )}
      </div>
    </section>
  );
}
