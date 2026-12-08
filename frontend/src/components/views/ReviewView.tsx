import { useEffect, useId, useRef, useState } from "react";
import { useCore } from "../../app/core";
import type { WorkspaceViewProps } from "../../app/extensions";
import type { ElementRef } from "../../app/workspace";
import { newKey } from "../../api/api";
import { isAbort } from "../../api/errors";
import type { RepositorySnapshot } from "../../api/repositories";
import type { ModelReview, ReviewFinding } from "../../api/reviews";
import type { ModelVersion } from "../../api/types";
import { ErrorNotice, QuietStatus } from "../Notice";
import { RepositoryQuote } from "../repositories/RepositoryCitation";

const KIND: Record<ReviewFinding["kind"], string> = {
  missing: "Пропущено", unsupported: "Нет подтверждения в источнике", domain: "Область значений", source: "Источник",
  preserved: "Сохраняется", impact: "Изменение", conflict: "Противоречие", coverage: "Границы анализа",
};

// A review takes minutes; the request keeps running while the user looks at other tabs.
const running = new Map<string, { feature: boolean; result: Promise<ModelReview> }>();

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
  const [snapshots, setSnapshots] = useState<RepositorySnapshot[]>([]);
  const [snapshotId, setSnapshotId] = useState("");
  const [feature, setFeature] = useState("");
  const [busy, setBusy] = useState<"review" | "impact" | "apply" | null>(null);
  const [error, setError] = useState<{ title: string; cause: unknown } | null>(null);
  const mounted = useRef(true);

  const follow = (task: { feature: boolean; result: Promise<ModelReview> }) => {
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
    if (capabilities.repositories && api.repositories) {
      api.repositories.list(session.id, controller.signal).then((items) => {
        if (controller.signal.aborted) return;
        const newest = [...items].sort((a, b) => b.created_at.localeCompare(a.created_at));
        setSnapshots(newest);
        setSnapshotId(newest[0]?.id ?? "");
      }, fail("Репозитории не загружены"));
    }
    const task = running.get(key);
    if (task) follow(task);
    return () => { mounted.current = false; controller.abort(); };
  }, []);

  const start = (text?: string) => {
    if (running.has(key)) return;
    const result = reviewsApi.create(session.id, version.id,
      { ...(snapshotId ? { snapshot_id: snapshotId } : {}), ...(text ? { feature: text } : {}) }, newKey());
    const task = { feature: Boolean(text), result };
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
  const disabled = busy !== null || blocked !== null;

  return (
    <div className="view review-view">
      {error && <ErrorNotice error={error.cause} title={error.title} />}
      {blocked && <p role="status">{blocked}</p>}
      {snapshots.length > 1 && (
        <label className="review-field" htmlFor={`${id}-snapshot`}>Снимок репозитория
          <select id={`${id}-snapshot`} className="input" value={snapshotId} disabled={busy !== null} onChange={(event) => setSnapshotId(event.target.value)}>
            {snapshots.map((item) => <option key={item.id} value={item.id}>{item.remote_url} · {item.commit_sha.slice(0, 8)}</option>)}
          </select>
        </label>
      )}
      <section className="model-section" aria-labelledby={`${id}-model`}>
        <h3 id={`${id}-model`}>Модель и исходный текст</h3>
        <p>Агент перечитает описание и найдёт, что в модели пропущено, добавлено без основания или противоречит тексту.</p>
        <button type="button" className="button" disabled={disabled} onClick={() => start()}>Сверить с текстом</button>
        {busy === "review" && <QuietStatus busy>Агент сверяет модель с источниками</QuietStatus>}
      </section>
      <section className="model-section" aria-labelledby={`${id}-impact`}>
        <h3 id={`${id}-impact`}>Что затронет новая функция</h3>
        {snapshotId ? (
          <form className="review-form" onSubmit={(event) => { event.preventDefault(); if (feature.trim() && !disabled) start(feature.trim()); }}>
            <label className="review-field" htmlFor={`${id}-feature`}>Описание функции *
              <textarea id={`${id}-feature`} className="input" required rows={3} maxLength={2000} value={feature} disabled={busy !== null}
                onChange={(event) => setFeature(event.target.value)} />
            </label>
            <button className="button" disabled={disabled || !feature.trim()}>Оценить влияние</button>
          </form>
        ) : <p>Добавьте репозиторий кнопкой «Репозитории» в чате. Агент найдёт в коде места, которые затронет функция.</p>}
        {busy === "impact" && <QuietStatus busy>Агент ищет затронутые правила и код</QuietStatus>}
      </section>
      {reviews?.map((review) => (
        <article key={review.id} className="model-section review" aria-labelledby={`${id}-${review.id}`}>
          <h3 id={`${id}-${review.id}`}>{review.feature ?? "Результат сверки"}</h3>
          <p>{review.summary}</p>
          <ul className="review__findings">
            {review.findings.map((finding, index) => {
              const element = findElement(version, finding.element_id);
              return (
                <li key={index}>
                  <p><strong>{KIND[finding.kind]}.</strong> {finding.text}</p>
                  {element && <button type="button" className="link-button" onClick={() => context.select(element.ref)}>{element.name}</button>}
                  <p className="review__quote">
                    {finding.location && <code>{finding.location.path}:{finding.location.start_line}</code>}{" "}
                    <RepositoryQuote citation={finding.source_ref} source={workspace.detail.data?.sources.find((item) => item.id === finding.source_ref.source_id)} />
                  </p>
                </li>
              );
            })}
          </ul>
          {review.mode === "impact" && (
            <button type="button" className="button button--primary" disabled={disabled} onClick={() => void apply(review)}>Согласовать и построить новую версию</button>
          )}
        </article>
      ))}
    </div>
  );
}
