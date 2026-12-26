import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { useCore } from "../../app/core";
import type { WorkspaceViewProps } from "../../app/extensions";
import type { ElementRef } from "../../app/workspace";
import { newKey } from "../../api/api";
import { ApiError, isAbort, requiresSignIn } from "../../api/errors";
import type { RepositorySnapshot } from "../../api/repositories";
import type { ModelReview, ReviewApi, ReviewFinding } from "../../api/reviews";
import type { ModelVersion } from "../../api/types";
import { ErrorNotice, QuietStatus } from "../Notice";
import { repositoryCommit, RepositoryQuote } from "../repositories/RepositoryCitation";
import { useRepositoryLoad } from "../repositories/useRepositoryLoad";
import "./review.css";

const KIND: Record<ReviewFinding["kind"], string> = {
  missing: "Пропуск", unsupported: "Нет подтверждения в источнике", domain: "Область значений", source: "Источник",
  preserved: "Сохраняется", impact: "Изменение", conflict: "Противоречие", coverage: "Границы анализа",
};

// The signed-in client outlives the review tab. Keep rejections until first shown.
type PendingReview = {
  feature?: string;
  snapshotId: string;
  requestKey: string;
  result: Promise<ModelReview>;
  failure?: "retryable" | "rejected";
};
const attempts = new WeakMap<ReviewApi, Map<string, PendingReview>>();

function revealRetry(button: HTMLButtonElement | null) {
  button?.scrollIntoView({ block: "nearest" });
}

function snapshotName(item: RepositorySnapshot, snapshots: RepositorySnapshot[]) {
  const project = item.remote_url.replace(/^https?:\/\/[^/]+\//, "").replace(/\.git$/, "");
  const repeated = snapshots.some(s => s.id !== item.id && s.remote_url === item.remote_url
    && s.branch === item.branch && s.commit_sha === item.commit_sha);
  return [project, item.branch, item.commit_sha.slice(0, 8), repeated && new Date(item.created_at).toLocaleString("ru-RU")]
    .filter(Boolean).join(" · ");
}

function reviewSource(review: ModelReview, snapshots: RepositorySnapshot[]) {
  // On older servers, use only a citation from the source attached to this review.
  const cited = review.findings.find(f => f.source_ref.source_id === review.source_id && f.location)?.location;
  const snapshot = snapshots.find(s => s.id === (review.snapshot_id ?? cited?.snapshot_id));
  const commit = review.commit_sha ?? cited?.commit_sha;
  return snapshot ? snapshotName(snapshot, snapshots) : commit?.slice(0, 8);
}

function findElement(version: ModelVersion, id: string | null): { ref: ElementRef; name: string } | null {
  if (!id) return null;
  const { variables, transitions, properties, requirements } = version.spec;
  const named = variables.find((v) => v.id === id) ? "variable" : transitions.find((t) => t.id === id) ? "transition"
    : properties.find((p) => p.id === id) ? "property" : requirements.find((r) => r.id === id) ? "requirement" : null;
  if (!named) return null;
  const element = [...variables, ...transitions, ...properties].find((item) => item.id === id);
  return { ref: { kind: named, id }, name: element?.name ?? requirements.find((r) => r.id === id)?.text ?? id };
}

export function ReviewView({ context }: WorkspaceViewProps) {
  const version = context.version;
  return version && context.api.reviews ? <VersionReviews key={version.id} context={context} version={version} /> : null;
}

function VersionReviews({ context, version }: WorkspaceViewProps & { version: ModelVersion }) {
  const { workspace } = useCore();
  const { api, capabilities, session } = context;
  const reviewsApi = api.reviews!;
  const id = useId();
  const key = `${session.id}:${version.id}`;
  const pending = attempts.get(reviewsApi) ?? new Map<string, PendingReview>();
  const current = pending.get(key);
  const history = useRepositoryLoad(useCallback(signal =>
    reviewsApi.list(session.id, version.id, signal), [reviewsApi, session.id, version.id]));
  const [completed, setCompleted] = useState<ModelReview[]>([]);
  const reviews = useMemo(() => [
    ...completed, ...(history.data ?? []).filter(saved => !completed.some(item => item.id === saved.id)),
  ], [completed, history.data]);
  // A review can finish after this session was reopened with an older source list.
  const { detail, reloadDetail } = workspace;
  const requestedSources = useRef(new Set<string>());
  useEffect(() => {
    const data = detail.data;
    if (detail.loading || !data?.linked_source_ids) return;
    let refresh = false;
    for (const { source_id: sourceId } of reviews) {
      if (!sourceId || requestedSources.current.has(sourceId)) continue;
      if (data.linked_source_ids.includes(sourceId) && data.sources.some(s => s.id === sourceId)) continue;
      requestedSources.current.add(sourceId);
      refresh = true;
    }
    if (refresh) reloadDetail();
  }, [detail, reloadDetail, reviews]);
  const repositories = useRepositoryLoad(useCallback(async (signal) => {
    if (!capabilities.repositories || !api.repositories) return [];
    const items = await api.repositories.list(session.id, signal);
    return [...items].sort((a, b) => b.created_at.localeCompare(a.created_at));
  }, [api.repositories, capabilities.repositories, session.id, context.snapshotId]));
  const snapshots = repositories.data ?? [];
  const [chosenId, setChosenId] = useState<string>();
  useEffect(() => setChosenId(undefined), [context.snapshotId]);
  const snapshotId = chosenId ?? context.snapshotId
    ?? (snapshots.length === 1 ? snapshots[0]!.id : "");
  const unavailable = Boolean(snapshotId) && !snapshots.some(item => item.id === snapshotId);
  const source = version.spec.sources.some(s => repositoryCommit(s.text)) ? "источники модели" : "ТЗ";
  const [feature, setFeature] = useState(current?.feature ?? "");
  const [openingProject, setOpeningProject] = useState(false);
  const [busy, setBusy] = useState<"review" | "impact" | "apply" | null>(null);
  const [error, setError] = useState<{ title: string; cause: unknown; impact?: boolean; applyId?: string } | null>(null);
  const mounted = useRef(true);

  const follow = (task: PendingReview) => {
    setChosenId(task.snapshotId);
    setBusy(task.feature ? "impact" : "review");
    setError(null);
    task.result.then(
      (review) => {
        if (!mounted.current) return;
        setCompleted(items => [review, ...items.filter(item => item.id !== review.id)]);
        if (task.feature) setFeature("");
      },
      (cause: unknown) => {
        if (!mounted.current) return;
        if (task.failure === "rejected") pending.delete(key);
        const title = task.failure === "retryable" ? "Результат сверки не получен" : "Сверка не выполнена";
        setError({ title, cause, impact: Boolean(task.feature) });
      },
    ).finally(() => { if (mounted.current) setBusy(null); });
  };

  useEffect(() => {
    mounted.current = true;
    if (current) follow(current);
    return () => { mounted.current = false; };
  }, []);

  const start = (text?: string) => {
    const retry = pending.get(key);
    if (retry && !retry.failure) return;
    const requestKey = retry?.failure === "retryable" && retry.snapshotId === snapshotId && retry.feature === text
      ? retry.requestKey : newKey();
    const result = reviewsApi.create(session.id, version.id,
      { ...(snapshotId ? { snapshot_id: snapshotId } : {}), ...(text ? { feature: text } : {}) }, requestKey);
    const task: PendingReview = { feature: text, snapshotId, requestKey, result };
    attempts.set(reviewsApi, pending);
    pending.set(key, task);
    result.then(() => pending.delete(key), (cause: unknown) => {
      task.failure = cause instanceof ApiError && (cause.retryable || requiresSignIn(cause)) ? "retryable" : "rejected";
    });
    follow(task);
  };

  const apply = async (review: ModelReview) => {
    setBusy("apply");
    setError(null);
    try {
      workspace.registerAgentRun(await reviewsApi.apply(session.id, version.id, review.id), review.feature ?? review.summary);
    } catch (cause) {
      if (mounted.current && !isAbort(cause)) {
        const title = cause instanceof ApiError && cause.retryable
          ? "Не удалось подтвердить запуск. Можно повторить запрос."
          : "Новая версия не запущена";
        setError({ title, cause, applyId: review.id });
      }
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const blocked = !capabilities.agent ? "Агент не настроен."
    : workspace.activeAgentRun || workspace.send.sending ? "Дождитесь ответа агента в чате."
      : workspace.history?.pending || workspace.send.outbox ? "Завершите или отмените сообщение в чате." : null;
  const disabled = busy !== null || blocked !== null || unavailable || repositories.loading;
  const notice = error && <ErrorNotice error={error.cause} title={error.title} />;

  return (
    <div className="view review-view">
      {!error?.applyId && notice}
      {blocked && <p role="status">{blocked}</p>}
      {repositories.error !== null && <ErrorNotice error={repositories.error} title="Снимки проекта не загружены"
        action={<button type="button" className="button button--small" onClick={repositories.reload}>Повторить</button>} />}
      <section className="model-section" aria-labelledby={`${id}-model`}>
        <h3 id={`${id}-model`}>С чем сверить модель v{version.number}</h3>
        <div className="review__actions">
          {repositories.loading
            ? <QuietStatus busy>Загрузка снимков</QuietStatus>
            : <select className="input" aria-label="Источники сверки" value={snapshotId} disabled={busy !== null}
                onChange={(event) => setChosenId(event.target.value)}>
                <option value="">Только {source}</option>
                {unavailable && <option value={snapshotId} disabled>Снимок недоступен</option>}
                {snapshots.map(item => (
                  <option key={item.id} value={item.id}>{source === "ТЗ" ? "ТЗ и код" : "Источники и код"} · {snapshotName(item, snapshots)}</option>
                ))}
              </select>}
          <button type="button" className="button" disabled={disabled} onClick={() => start()}>Сверить</button>
        </div>
        {busy === "review" && <QuietStatus busy>Агент сверяет модель с источниками</QuietStatus>}
        {!repositories.loading && !unavailable && (
          <p className="muted small review__hint">
            {snapshotId
              ? "Агент сверит фрагменты кода на момент импорта. Изменения кодинг-агента проверяются отдельно."
              : "Агент найдёт пропуски и противоречия в правилах по материалам этой версии."}
          </p>
        )}
        {!repositories.loading && <div className="review__actions">
          {context.openRepository && <button type="button" className="text-link" onClick={context.openRepository}>
            {snapshots.length ? "Управлять снимками" : "Прикрепить репозиторий"}
          </button>}
          {snapshotId && !unavailable && context.openCodingProject &&
            <button type="button" className="text-link" disabled={openingProject} onClick={async () => {
              setOpeningProject(true);
              try { await context.openCodingProject?.(snapshotId); }
              catch (cause) { setError({ title: "Не удалось открыть выбранный проект", cause }); }
              finally { setOpeningProject(false); }
            }}>
              {openingProject ? "Открываем проект…" : "Открыть проект в кодинг-агенте"}
            </button>}
        </div>}
      </section>
      {snapshotId && !unavailable && (
        <details className="model-section review__impact" open={busy === "impact" || error?.impact || !reviews.length}>
          <summary>Что затронет новая функция</summary>
          <form className="review-form" onSubmit={(event) => { event.preventDefault(); if (feature.trim() && !disabled) start(feature.trim()); }}>
            <label className="review-field" htmlFor={`${id}-feature`}>Описание функции *
              <textarea id={`${id}-feature`} className="input" required rows={3} maxLength={2000} value={feature} disabled={busy !== null}
                onChange={(event) => setFeature(event.target.value)} />
            </label>
            <button className="button" disabled={disabled || !feature.trim()}>Оценить влияние</button>
          </form>
          {busy === "impact" && <QuietStatus busy>Агент ищет затронутые правила и код</QuietStatus>}
        </details>
      )}
      {history.error !== null && <ErrorNotice error={history.error} title="Прошлые сверки не загружены"
        action={<button type="button" className="button button--small" onClick={history.reload}>Повторить</button>} />}
      {history.loading && !reviews.length && <QuietStatus busy>Загрузка прошлых сверок</QuietStatus>}
      {reviews.map(review => {
        const commit = reviewSource(review, snapshots);
        const withCode = Boolean(review.source_id || review.snapshot_id);
        return (
          <article key={review.id} className="model-section review" aria-labelledby={`${id}-${review.id}`}>
            <h3 id={`${id}-${review.id}`}>{review.feature ?? `Модель v${version.number} · ${source}${withCode ? " и код" : ""}`}</h3>
            <div className="review__origin">
              {withCode && <span>Исходный снимок{commit && <> · <code>{commit}</code></>}</span>}
              <time dateTime={review.created_at}>{new Date(review.created_at).toLocaleString("ru-RU", {
                day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
              })}</time>
            </div>
            {review.findings.length > 0
              ? <details className="review__summary"><summary>Заключение агента</summary><p>{review.summary}</p></details>
              : <p>{review.summary}</p>}
            <ul className="review__findings">
              {review.findings.map((finding, index) => {
                const element = findElement(version, finding.element_id);
                const location = finding.location;
                const subject = location || finding.source_ref.source_id === review.source_id ? "исходный код" : source;
                const otherSnapshot = location && finding.source_ref.source_id !== review.source_id;
                return (
                  <li key={index}>
                    <details open={review.mode === "impact" || !element}>
                      <summary>
                        <strong>{KIND[finding.kind]} · {subject}</strong>
                        {element && <span className="review__subject">{element.name}</span>}
                        {location && <code className="review__location">
                          {location.path}:{location.start_line}{otherSnapshot && location.commit_sha && ` · ${location.commit_sha.slice(0, 8)}`}
                        </code>}
                      </summary>
                      <p>{finding.text}</p>
                      {element && <button type="button" className="link-button" onClick={() => context.select(element.ref)}>{element.name}</button>}
                      <p className="review__quote">
                        <RepositoryQuote citation={finding.source_ref} source={workspace.detail.data?.sources.find((item) => item.id === finding.source_ref.source_id)} />
                      </p>
                    </details>
                  </li>
                );
              })}
            </ul>
            {review.mode === "impact" && <>
              {error?.applyId === review.id ? notice :
                <p>Замечания войдут в новую версию. Утвердить её можно отдельно{context.capabilities.coding && " во вкладке «Код»"}.</p>}
              <button type="button" className="button button--primary" disabled={busy !== null || blocked !== null}
                ref={error?.applyId === review.id ? revealRetry : undefined}
                onClick={() => void apply(review)}>Согласовать и построить новую версию</button>
            </>}
          </article>
        );
      })}
    </div>
  );
}
