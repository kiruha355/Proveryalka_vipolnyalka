import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useCore } from "../../app/core";
import type { WorkspaceViewProps } from "../../app/extensions";
import type { ElementRef } from "../../app/workspace";
import { newKey } from "../../api/api";
import { isAbort } from "../../api/errors";
import type { RepositorySnapshot } from "../../api/repositories";
import type { ModelReview, ReviewFinding } from "../../api/reviews";
import type { ModelVersion } from "../../api/types";
import { ErrorNotice, QuietStatus } from "../Notice";
import { repositoryCommit, RepositoryQuote } from "../repositories/RepositoryCitation";
import { useRepositoryLoad } from "../repositories/useRepositoryLoad";
import "./review.css";

const KIND: Record<ReviewFinding["kind"], string> = {
  missing: "Пропуск", unsupported: "Нет подтверждения в источнике", domain: "Область значений", source: "Источник",
  preserved: "Сохраняется", impact: "Изменение", conflict: "Противоречие", coverage: "Границы анализа",
};

// A review takes minutes; the request keeps running while the user looks at other tabs.
type PendingReview = { feature: boolean; snapshotId: string; result: Promise<ModelReview> };
const running = new Map<string, PendingReview>();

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
  const key = `${api.id}:${session.id}:${version.id}`;
  const [reviews, setReviews] = useState<ModelReview[] | null>(null);
  const repositories = useRepositoryLoad(useCallback(async (signal) => {
    if (!capabilities.repositories || !api.repositories) return [];
    const items = await api.repositories.list(session.id, signal);
    return [...items].sort((a, b) => b.created_at.localeCompare(a.created_at));
  }, [api.repositories, capabilities.repositories, session.id, context.snapshotId]));
  const snapshots = repositories.data ?? [];
  const [chosenId, setChosenId] = useState<string>();
  useEffect(() => setChosenId(undefined), [context.snapshotId]);
  const snapshotId = running.get(key)?.snapshotId ?? chosenId ?? context.snapshotId
    ?? (snapshots.length === 1 ? snapshots[0]!.id : "");
  const unavailable = Boolean(snapshotId) && !snapshots.some(item => item.id === snapshotId);
  const source = version.spec.sources.some(s => repositoryCommit(s.text)) ? "источники модели" : "ТЗ";
  const [feature, setFeature] = useState("");
  const [openingProject, setOpeningProject] = useState(false);
  const [busy, setBusy] = useState<"review" | "impact" | "apply" | null>(null);
  const [error, setError] = useState<{ title: string; cause: unknown } | null>(null);
  const mounted = useRef(true);

  const follow = (task: PendingReview) => {
    setChosenId(task.snapshotId);
    setBusy(task.feature ? "impact" : "review");
    setError(null);
    task.result.then(
      (review) => {
        if (!mounted.current) return;
        setReviews((items) => [review, ...(items ?? []).filter((item) => item.id !== review.id)]);
        if (task.feature) setFeature("");
        workspace.reloadDetail();
      },
      (cause: unknown) => { if (mounted.current) setError({ title: "Сверка не выполнена", cause }); },
    ).finally(() => { if (mounted.current) setBusy(null); });
  };

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    const fail = (title: string) => (cause: unknown) => { if (!isAbort(cause) && !controller.signal.aborted) setError({ title, cause }); };
    reviewsApi.list(session.id, version.id, controller.signal).then((items) => {
      if (!controller.signal.aborted) setReviews((current) => [...(current ?? []).filter((item) => !items.some((saved) => saved.id === item.id)), ...items]);
    }, fail("Прошлые сверки не загружены"));
    const task = running.get(key);
    if (task) follow(task);
    return () => { mounted.current = false; controller.abort(); };
  }, []);

  const start = (text?: string) => {
    if (running.has(key)) return;
    const result = reviewsApi.create(session.id, version.id,
      { ...(snapshotId ? { snapshot_id: snapshotId } : {}), ...(text ? { feature: text } : {}) }, newKey());
    const task = { feature: Boolean(text), snapshotId, result };
    running.set(key, task);
    const done = () => { running.delete(key); };
    result.then(done, done);
    follow(task);
  };

  const apply = async (review: ModelReview) => {
    setBusy("apply");
    setError(null);
    try {
      workspace.registerAgentRun(await reviewsApi.apply(session.id, version.id, review.id), review.feature ?? review.summary);
    } catch (cause) {
      if (mounted.current && !isAbort(cause)) setError({ title: "Новая версия не запущена", cause });
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const blocked = !capabilities.agent ? "Агент не настроен."
    : workspace.activeAgentRun || workspace.send.sending ? "Дождитесь ответа агента в чате."
      : workspace.history?.pending || workspace.send.outbox ? "Завершите или отмените сообщение в чате." : null;
  const disabled = busy !== null || blocked !== null || unavailable || repositories.loading;

  return (
    <div className="view review-view">
      {error && <ErrorNotice error={error.cause} title={error.title} />}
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
        <details className="model-section review__impact" open={busy === "impact" || !reviews?.length}>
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
      {reviews === null && !error && <QuietStatus busy>Загрузка прошлых сверок</QuietStatus>}
      {reviews?.map(review => {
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
            {review.mode === "impact" && (
              <button type="button" className="button button--primary" disabled={busy !== null || blocked !== null}
                onClick={() => void apply(review)}>Согласовать и построить новую версию</button>
            )}
          </article>
        );
      })}
    </div>
  );
}
