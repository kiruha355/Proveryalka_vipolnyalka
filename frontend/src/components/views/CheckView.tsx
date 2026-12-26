import { useEffect, useMemo, useRef, useState } from "react";
import { useCore } from "../../app/core";
import type { WorkspaceViewProps } from "../../app/extensions";
import type { ProveryalkaApi } from "../../api/api";
import { describeCode, describeError, isAbort } from "../../api/errors";
import { isTerminal, type ModelVersion, type VerificationResult } from "../../api/types";
import { boundResults, checkSummary, latestByProperty, legacyConfigCollision } from "../../domain/checkHistory";
import { discussionPrompt } from "../../domain/discussion";
import { idleActions } from "../../domain/idle";
import { readableCondition } from "../../domain/readable";
import { unlinkedRequirementIds } from "../../domain/requirements";
import { RUN_STATE, statusInfo } from "../../domain/status";
import type { CheckRunView } from "../../state/types";
import { CheckArchitecture } from "../check/CheckArchitecture";
import { findNarrative, ResultDetail } from "../check/ResultDetail";
import { sameJson } from "../../domain/versionDiff";
import { useVariableName } from "../Expr";
import { ErrorNotice, QuietStatus } from "../Notice";
import { RequirementChips } from "../RequirementChips";
import { StatusBadge } from "../StatusBadge";
import { Download, Stop } from "../icons";

function ArtifactDownload({ api, runId, name }: { api: ProveryalkaApi; runId: string; name: string }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const fileName = name.split("/").pop();

  if (!api.downloadArtifact) return <a href={api.artifactUrl(runId, name)} download={fileName}><Download size={14} /> {name}</a>;

  const download = async () => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError(null);
    try {
      const blob = await api.downloadArtifact!(runId, name, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = fileName ?? name;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    } catch (failure) {
      if (!controller.signal.aborted && !isAbort(failure)) setError(failure);
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  };

  return <div className="artifact-download">
    <button type="button" className="text-link" onClick={() => void download()} disabled={busy}>
      {busy ? <span className="spinner" aria-hidden="true" /> : <Download size={14} />} {name}
    </button>
    {error !== null && <p className="warn-text small" role="alert">{describeError(error)}</p>}
  </div>;
}

function when(check: CheckRunView, demo: boolean, order: number): string {
  if (!check.startedAt) return `${demo ? "Записанная проверка" : "Проверка"} ${order}`;
  const date = new Date(check.startedAt).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  return `№${order} · ${date}`;
}

/** Правило над действием, которое никогда не происходит, выполняется без всякой защиты. */
function IdleActions({ version }: { version: ModelVersion }) {
  const core = useCore();
  const name = useVariableName();
  const idle = useMemo(() => idleActions(version.spec), [version.spec]);
  if (idle.length === 0) return null;
  return (
    <section className="idle-actions" aria-label="Действия, которые не выполняются">
      {idle.map(({ transition, missing }) => {
        const conditions = missing.map((part) => `«${readableCondition(part, name)}»`).join(", ");
        const reason = missing.length > 0
          ? `В модели нет действия, после которого наступает ${conditions}.`
          : "Части его условия наступают только по отдельности.";
        return (
          <div key={transition.id}>
            <p>Действие «{transition.name}» ни разу не выполняется. {reason} Правила о нём проверены без этого действия.</p>
            <button type="button" className="button button--small" onClick={() => core.composeMessage(
              `Действие «${transition.name}» в модели никогда не выполняется. ${reason} Уточни у меня, чего не хватает, и дополни модель.`)}>
              Попросить агента дополнить модель
            </button>
          </div>
        );
      })}
    </section>
  );
}

function sortForReading(results: VerificationResult[]): VerificationResult[] {
  const rank = (r: VerificationResult) => (r.status === "PROPERTY_VIOLATED" ? 0 : statusInfo(r.status).conclusive ? 2 : 1);
  return [...results].sort((a, b) => rank(a) - rank(b));
}

function CheckCoverage({ context, version, results, legacy }: WorkspaceViewProps & {
  version: ModelVersion; results: VerificationResult[]; legacy: Set<string>;
}) {
  const { properties, requirements } = version.spec;
  const partial = results.length < properties.length;
  const unlinked = unlinkedRequirementIds(version.spec);
  const incomplete = partial || legacy.size > 0 || results.some(result => !result.conclusive);
  if (!incomplete && !unlinked.length) return null;
  const latest = incomplete ? latestByProperty(context.checks, version) : null;
  return (
    <div className="small tone--incomplete" role="note">
      <p>{partial && "Частичная проверка. "}Правил в отчёте — {results.length} из {properties.length}.</p>
      {legacy.size > 0 && <p>В этом отчёте могли перепутаться правила с идентификаторами, различающимися только регистром.</p>}
      {latest && properties.map(property => {
        const other = latest.get(property.id);
        if (!other) return null;
        const violated = other.result.status === "PROPERTY_VIOLATED";
        if (!legacy.has(property.id) &&
            (!violated || results.some(r => r.property_id === property.id && r.status === "PROPERTY_VIOLATED"))) return null;
        return <p key={property.id}>
          {violated ? "В другом запуске этой версии нарушено правило" : "Результат другой проверки правила"}{" "}
          <button type="button" className="text-link" onClick={() => context.focusTrace({ checkRunId: other.runId, propertyId: property.id })}>
            «{property.name}»
          </button>{!violated && ` — «${statusInfo(other.result.status).label}»`}.
        </p>;
      })}
      {unlinked.length > 0 && <p>
        Требования без связи с моделью — {unlinked.length} из {requirements.length}. Проверка их не охватывает.{" "}
        <RequirementChips ids={unlinked} index={context.requirements} onSelect={id => context.select({ kind: "requirement", id })} />
      </p>}
    </div>
  );
}

/** Verdicts of the parent version next to the current ones; a changed condition makes them incomparable, so it is named. */
function PreviousResults({ context, parent, version, checks, current }: WorkspaceViewProps & {
  parent: ModelVersion; version: ModelVersion; checks: CheckRunView[]; current: VerificationResult[];
}) {
  const before = latestByProperty(checks, parent);
  if (!before.size || current.length === 0) return null;
  const ids = [...new Set([...version.spec.properties, ...parent.spec.properties].map(property => property.id))];
  return (
    <details className="version-results">
      <summary>Сравнить с версией {parent.number}</summary>
      <p className="small muted">Для версии {parent.number} приоритет имеют проверки с выводом по правилу. Для версии {version.number} — выбранный запуск.</p>
      <table>
        <thead><tr><th scope="col">Правило</th><th scope="col">Версия {parent.number}</th><th scope="col">Версия {version.number}</th></tr></thead>
        <tbody>
          {ids.map((id) => {
            const from = parent.spec.properties.find((item) => item.id === id);
            const to = version.spec.properties.find((item) => item.id === id);
            const changed = from && to && (from.kind !== to.kind || !sameJson(from.predicate, to.predicate));
            const previous = before.get(id);
            const result = current.find(item => item.property_id === id);
            return <tr key={id}>
              <th scope="row">{to?.name ?? from?.name ?? id}{changed && ". Условие изменилось"}</th>
              <td>{previous ? (
                <button type="button" className="link-button" title={`Открыть отчёт версии ${parent.number}`}
                  onClick={() => context.openLocation({
                    modelId: parent.model_id, version: parent.number, view: "check",
                    check: previous.runId, property: id, step: undefined,
                  })}>
                  <StatusBadge status={previous.result.status} size="sm" />
                </button>
              ) : from ? "Не проверено" : "Правила нет"}</td>
              <td>{result ? <StatusBadge status={result.status} size="sm" unreliable={legacyConfigCollision(result, version)} /> : to ? "Вне запуска" : "Правила нет"}</td>
            </tr>;
          })}
        </tbody>
      </table>
    </details>
  );
}

export function CheckView({ context }: WorkspaceViewProps) {
  const core = useCore();
  const { version, checks, selection, trace } = context;
  const demo = context.capabilities.adapter === "demo";
  const requestedId = selection.trace?.checkRunId;
  const selected = requestedId
    ? core.workspace.checks.find((c) => c.runId === requestedId)
    : checks[0];
  const matchesVersion = selected?.versionId === version?.id;
  const bound = selected && version ? boundResults(selected, version.id, version.spec_hash) : null;
  const ordered = bound ? sortForReading(bound.own) : [];
  const propertyId = selection.trace?.checkRunId === selected?.runId ? selection.trace?.propertyId : undefined;
  const result = ordered.find((r) => r.property_id === propertyId) ?? null;
  const [selectedArtifact, setSelectedArtifact] = useState<string | null>(null);

  useEffect(() => {
    setSelectedArtifact(null);
  }, [selected?.runId, result?.property_id]);

  const { loadArtifacts } = core.workspace;
  useEffect(() => {
    if (matchesVersion && selected?.run?.state === "completed" && context.capabilities.artifacts
      && !selected.artifacts.loading && selected.artifacts.data === null && selected.artifacts.error === null) {
      loadArtifacts(selected.runId);
    }
  }, [selected, matchesVersion, context.capabilities.artifacts, loadArtifacts]);

  // Open the most informative result once a run has results and nothing is chosen yet.
  useEffect(() => {
    if (selected && matchesVersion && !result && ordered[0]) {
      context.focusTrace({ checkRunId: selected.runId, propertyId: ordered[0].property_id }, { preservePane: true });
    }
  }, [selected, matchesVersion, result, ordered, context]);

  if (requestedId && (!selected || selected.versionId === null)) {
    return (
      <div className="view check-view">
        {selected?.resultsError != null
          ? <ErrorNotice error={selected.resultsError} title="Результат проверки не загружен"
              action={<>
                <button type="button" className="button button--small" onClick={() => core.workspace.fetchCheck(requestedId)}>Повторить</button>
                <button type="button" className="button button--small button--ghost" onClick={() => context.focusTrace(null)}>Закрыть отчёт</button>
              </>} />
          : <QuietStatus busy>Загрузка результата проверки</QuietStatus>}
      </div>
    );
  }

  if (requestedId && !matchesVersion && !core.workspace.models.loading) {
    return <div className="view check-view"><ErrorNotice title="Отчёт недоступен для выбранной версии"
      action={<button type="button" className="button button--small" onClick={() => context.focusTrace(null)}>Закрыть отчёт</button>} /></div>;
  }

  if (!version || (requestedId && !matchesVersion)) return null;

  const list = core.workspace.checkLists[version.id];
  const listError = list?.error != null && (
    <ErrorNotice error={list.error} title="Архив проверок не загружен"
      action={<button type="button" className="button button--small" onClick={() => void core.workspace.discoverChecks(version)}>Повторить загрузку архива</button>} />
  );
  if (checks.length === 0 && !requestedId) {
    if (listError) return <div className="view check-view">{listError}</div>;
    if (context.capabilities.checkDiscovery && context.api.listCheckRuns && (!list || list.loading)) {
      return <div className="view check-view"><QuietStatus busy>Загрузка архива проверок</QuietStatus></div>;
    }
    return (
      <div className="view view--empty">
        <div className="empty">
          <h2 className="empty__title">Версия {version.number} ещё не проверялась</h2>
          <p className="empty__text">{version.spec.properties.length === 0
            ? "В модели нет правил для проверки. Опишите в чате, что должно выполняться или что запрещено."
            : "Проверка перебирает все возможные последовательности действий и ищет ту, что нарушает правило. Запустите её кнопкой «Проверить правила»."}</p>
        </div>
      </div>
    );
  }

  const run = selected?.run ?? null;
  const legacy = new Set(ordered.filter(r => legacyConfigCollision(r, version)).map(r => r.property_id));
  const archiveWarning = legacy.size
    ? `В этом архиве трассы и журналы правил ${[...legacy].join(", ")} могли перепутаться из-за совпадения имён файлов.`
    : undefined;
  const parent = context.versions.find((item) => item.id === version.parent_id);
  const active = run ? !isTerminal(run.state) : Boolean(selected && selected.results === null && selected.resultsError === null);

  return (
    <div className="view check-view">
      {listError}
      {parent && <PreviousResults key={version.id} context={context} parent={parent} version={version} checks={core.workspace.checks} current={ordered} />}
      {checks.length > 1 && (
        <nav className="runs" aria-label="Проверки версии">
          {checks.map((check, index) => {
            const summary = checkSummary(check, version);
            const current = check.runId === selected?.runId;
            return (
              <button key={check.runId} type="button" className="run-chip" aria-pressed={current}
                onClick={() => context.focusTrace({ checkRunId: check.runId, propertyId: "" })}>
                <span>{when(check, demo, checks.length - index)}</span>
                <span className={`run-chip__state tone--${summary.tone}`}>{summary.label}</span>
              </button>
            );
          })}
        </nav>
      )}

      {selected && (
        <section className="run-panel" aria-label="Проверка">
          {run && run.state !== "completed" && <div className="run-panel__line">
            <span className={`run-state run-state--${run.state}`}>{RUN_STATE[run.state]}</span>
            {active && run && (run.state === "queued" || run.state === "running") && (
              <button type="button" className="button button--small button--ghost" onClick={() => void core.workspace.cancelCheck(selected.runId)}
                disabled={selected.cancelRequested}>
                <Stop size={14} /> {selected.cancelRequested ? "Останавливается" : "Остановить"}
              </button>
            )}
          </div>}

          {selected.stream.kind === "reconnecting" && (
            <QuietStatus>Связь с сервером прервана · повтор {selected.stream.attempt}/{selected.stream.maxAttempts}</QuietStatus>
          )}
          {selected.stream.kind === "lost" && active && (
            <ErrorNotice error={selected.stream.error} title="Нет связи с ходом проверки"
              action={<button type="button" className="button button--small" onClick={() => core.workspace.reconnect(selected.runId)}>Переподключиться</button>} />
          )}
          {selected.failure?.code === "CANCELLED" && <QuietStatus>Проверка остановлена, результата нет.</QuietStatus>}
          {active && selected.cancelError !== null && <ErrorNotice error={selected.cancelError} title="Не удалось остановить проверку" />}
          {selected.failure && selected.failure.code !== "CANCELLED" && (
            <ErrorNotice title="Проверка не выполнена" detail={describeCode(selected.failure.code) ?? selected.failure.code}
              action={<button type="button" className="button button--small" onClick={core.runCheck}>Проверить заново</button>} />
          )}
          {selected.resultsError !== null && (
            <ErrorNotice error={selected.resultsError} title="Результат проверки не загружен"
              action={<button type="button" className="button button--small" onClick={() => core.workspace.fetchCheck(selected.runId)}>Повторить</button>} />
          )}
          {((!run && active) || (!active && selected.resultsLoading && ordered.length === 0)) && (
            <QuietStatus busy>Загрузка результата проверки</QuietStatus>
          )}
          {active && selected.results !== null && selected.results.length === 0 && (
            <QuietStatus busy>Идёт проверка версии {version.number}</QuietStatus>
          )}
          {!active && run?.state === "completed" && !selected.resultsLoading && selected.resultsError === null && selected.results?.length === 0 && (
            <ErrorNotice error={new Error("Сервер завершил проверку без отчёта")} title="Нет результатов" />
          )}
          {bound && bound.foreign > 0 && (
            <p className="warn-text" role="note">
              Часть результатов относится к другой версии модели и скрыта.
            </p>
          )}

          {ordered.length > 0 && <CheckCoverage context={context} version={version} results={ordered} legacy={legacy} />}
          {selected.explanation && ordered.length > 0 && !legacy.size && selected.explanation.state !== "ready" && (
            <div className="quiet" role="status">
              {selected.explanation.error_code === "CONNECTION_LOST" ? <>
                Связь с объяснением прервана.
                <button type="button" className="button button--small" disabled={selected.resultsLoading}
                  onClick={() => core.workspace.fetchCheck(selected.runId)}>Переподключиться</button>
              </> : ["queued", "running"].includes(selected.explanation.state) ? "Готовится объяснение" : <>
                {selected.explanation.state === "not_requested" ? "Объяснение не запрошено" : `Объяснение недоступно: ${selected.explanation.error_code ?? selected.explanation.state}`}
                {context.capabilities.explanations && context.api.retryExplanation && <button type="button" className="button button--small" onClick={() => void core.workspace.retryExplanation(selected.runId)}>Объяснить</button>}
              </>}
            </div>
          )}
          {ordered.length > 0 && <IdleActions version={version} />}
          {ordered.length > 0 && (
            <div className="results">
              {ordered.length > 1 && <ul className="results__list" aria-label="Проверяемые правила">
                {ordered.map((r) => {
                  const property = version.spec.properties.find((p) => p.id === r.property_id);
                  return (
                    <li key={r.property_id}>
                      <button type="button" className="result-row" aria-pressed={r.property_id === result?.property_id}
                        onClick={() => context.focusTrace({ checkRunId: selected.runId, propertyId: r.property_id })}>
                        <span className="result-row__name">{property?.name ?? r.property_id}</span>
                        <StatusBadge status={r.status} size="sm" unreliable={legacy.has(r.property_id)} />
                      </button>
                    </li>
                  );
                })}
              </ul>}
          {result?.status === "PROPERTY_VIOLATED" && !legacy.has(result.property_id) && <div className="discussion-actions" role="group" aria-label="Обсудить контрпример в чате">
            <button type="button" className="button button--small" onClick={() => core.composeMessage(discussionPrompt(version, selected.runId, result, "cause"))}>Объяснить причину</button>
            <button type="button" className="button button--small" onClick={() => core.composeMessage(discussionPrompt(version, selected.runId, result, "correction"))}>Обсудить исправление</button>
          </div>}
              {result && (
                <>
                  <ResultDetail version={version} result={result}
                    focus={trace && trace.result.property_id === result.property_id && trace.check.runId === selected.runId ? trace : null}
                    requirements={context.requirements}
                    narrative={findNarrative(selected.explanation?.narrative ? [{report: {results: bound?.own ?? []}, explanation: selected.explanation.narrative}] : core.history?.verifications ?? [], result)}
                    onStep={context.setTraceStep} onSelect={context.select} />
                  <CheckArchitecture
                    api={context.api}
                    version={version}
                    result={result}
                    runId={selected.runId}
                    artifacts={selected.artifacts}
                    archiveWarning={archiveWarning}
                    artifactsEnabled={Boolean(context.capabilities.artifacts && run?.state === "completed")}
                    selectedFile={selectedArtifact}
                    onSelectFile={setSelectedArtifact}
                  />
                </>
              )}
            </div>
          )}

          {context.capabilities.artifacts && run?.state === "completed" && (
            <details className="artifacts">
              <summary>Файлы проверки</summary>
              {archiveWarning && <p className="warn-text small" role="note">{archiveWarning}</p>}
              {selected.artifacts.loading && <QuietStatus busy>Загрузка списка</QuietStatus>}
              {selected.artifacts.error !== null && <p className="muted">{describeError(selected.artifacts.error)}</p>}
              {selected.artifacts.data && (
                <ul className="artifacts__list">
                  {selected.artifacts.data.map((file) => (
                    <li key={`${selected.runId}:${file.name}`}>
                      <ArtifactDownload api={context.api} runId={selected.runId} name={file.name} />
                      <span className="muted small">{file.size.toLocaleString("ru-RU")} Б</span>
                      {context.api.downloadArtifact && (
                        <button
                          type="button"
                          className="text-link small"
                          onClick={() => setSelectedArtifact(file.name)}
                        >
                          Открыть
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </details>
          )}
        </section>
      )}
    </div>
  );
}
