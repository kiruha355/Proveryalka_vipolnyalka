import { useEffect, useRef, useState } from "react";
import type { CodingApi, CodingSessionView } from "../../api/coding";
import { ApiError, describeCode } from "../../api/errors";
import { ErrorNotice } from "../Notice";

interface Props {
  api: CodingApi;
  session: CodingSessionView;
  onUpdate: (fresh: CodingSessionView) => void;
  refresh(): Promise<CodingSessionView | undefined>;
  publishing: boolean;
  onPublishing: (active: boolean) => void;
  disabled: boolean;
  baseBranch?: string | null;
  loadingBase: boolean;
  result?: Publication;
  onPublished(result: Publication): void;
}

export type Publication = Awaited<ReturnType<CodingApi["publishPr"]>>;

function PublicationStatus({ result }: { result: Publication }) {
  const { pr_error_code: reason, pr_url: url, pr_created: created } = result;
  const message = reason === "DRAFT_STATE_UNCHANGED" ? "Статус черновика не изменён"
    : reason === "PULL_REQUEST_PERMISSION_DENIED" ? "Нет разрешения на создание или обновление PR/MR"
    : reason === "PULL_REQUEST_REJECTED" ? "Хостинг отклонил запрос"
    : describeCode(reason) ?? reason;
  return <section className="coding-publication" role="status">
    <strong>Ветка отправлена</strong>
    <a className="text-link" target="_blank" rel="noreferrer" href={result.branch_url}>
      {result.branch} · {result.commit_sha.slice(0, 7)} ↗
    </a>
    {url && <a className="text-link" target="_blank" rel="noreferrer" href={url}>
      Открыть {result.draft && created && "черновик "}PR/MR {result.pr_number && "#" + result.pr_number} ↗
    </a>}
    {(!created || reason) && <p className="warn-text">
      {!url ? "PR/MR не создан" : created ? "Есть ограничение" : "Параметры PR/MR не обновлены"}{message && " · " + message}
    </p>}
    {!url && result.review_url && <a className="text-link" href={result.review_url} target="_blank" rel="noreferrer">
      Сравнить ветки на хостинге ↗
    </a>}
  </section>;
}

export function PublishPr({ api, session, onUpdate, refresh, baseBranch, loadingBase: loadingSnapshot, disabled, publishing, onPublishing,
  result, onPublished }: Props) {
  const [error, setError] = useState<unknown>(null);
  const draftRequired = session.verification_summary.recommended_pr_draft;
  const [draft, setDraft] = useState(draftRequired);
  const [repository, setRepository] = useState("");
  const remote = session.remote_url ?? repository;
  const [reviewed, setReviewed] = useState<string | null>(session.publication_revision);
  const needsReview = reviewed !== session.publication_revision;
  // Seeing a change invalidates confirmation even if the original tree is later restored.
  useEffect(() => { if (needsReview) setReviewed(null); }, [needsReview]);
  const preflight = useRef<AbortController | null>(null);
  useEffect(() => () => preflight.current?.abort(), []);
  const noChanges = session.has_unpublished_changes === false;
  const [customBranch, setCustomBranch] = useState<string>();
  const [customBase, setCustomBase] = useState<string>();
  const branch = customBranch ?? session.branch ?? `proveryalka/v${session.model_ref.version_number}-${session.coding_session_id.slice(3, 9)}`;
  const existing = branch.trim() === session.branch;
  const loadingBase = loadingSnapshot && !existing;

  async function submit(form: HTMLFormElement) {
    if (publishing || result || disabled || loadingBase || noChanges || needsReview || preflight.current) return;
    const ac = new AbortController();
    preflight.current = ac;
    const values = new FormData(form);
    const field = (name: string) => String(values.get(name) ?? "").trim();
    onPublishing(true);
    setError(null);
    try {
      // Continuing this particular read would submit the PR after sign-in.
      const current = await api.getSession(session.coding_session_id, ac.signal, false);
      if (ac.signal.aborted) return;
      if (current.status !== "ready" || current.publication_revision !== reviewed || current.has_unpublished_changes === false) {
        onUpdate(current);
        if (current.status !== "ready") setError(new Error("Проект занят. Повторите отправку после завершения работы."));
        return;
      }
      const published = await api.publishPr(session.coding_session_id, {
        expected_publication_revision: current.publication_revision,
        remote_url: field("remote"), token: field("token"), branch: field("branch"), base_branch: field("base") || undefined,
        pr_title: field("title") || undefined, create_pr: true, draft: draftRequired || draft,
      });
      onPublished(published);
      onUpdate(await api.getSession(session.coding_session_id));
    } catch (err) {
      setError(err);
      if (err instanceof ApiError && (err.code === "PUBLICATION_CHANGED" || err.code === "CODING_TURN_BUSY")) {
        if (err.code === "PUBLICATION_CHANGED") setReviewed(null);
        await refresh();
      }
    } finally {
      preflight.current = null;
      onPublishing(false);
    }
  }

  return <section className="card coding-publish">
    {error != null && <ErrorNotice error={error} title={result ? "Состояние сессии не обновилось" : "Не удалось опубликовать изменения"}/>}
    {result ? <PublicationStatus result={result}/> : <form autoComplete="off" onSubmit={e => {
      e.preventDefault();
      void submit(e.currentTarget);
    }}>
      <fieldset disabled={publishing || disabled}>
        <legend>Публикация в GitHub или GitLab</legend>
        <label>Репозиторий
          <input type="url" required name="remote" value={remote} onChange={event => setRepository(event.target.value)} readOnly={Boolean(session.remote_url)}
            placeholder="https://github.com/org/repo" />
        </label>
        <label>Ветка изменений
          <input required name="branch" value={branch} onChange={event => setCustomBranch(event.target.value)} maxLength={100} />
        </label>
        <label>Целевая ветка
          <input name="base" value={customBase ?? (existing ? "" : baseBranch ?? "")} maxLength={100}
            onChange={event => setCustomBase(event.target.value)}
            placeholder={existing ? "Как при первой публикации" : "Основная ветка репозитория"}/>
        </label>
        <label>Заголовок PR/MR <input name="title" placeholder="Необязательно" maxLength={256} /></label>
        <label>Токен с правом записи
          <input key={remote} required type="password" autoComplete="off" name="token" minLength={10} placeholder="Не сохраняется"/>
          <small>При смене репозитория введите токен заново.</small>
        </label>
        <label className="coding-publish__draft">
          <input name="draft" type="checkbox" disabled={draftRequired} checked={draftRequired || draft}
            onChange={event => setDraft(event.target.checked)} />
          {!draftRequired ? "Создать черновик PR/MR" : session.approved === false
            ? "Только черновик · версия модели ещё не утверждена"
            : session.latest_conformance?.verdict === "partial" ? "Только черновик · сверка неполная"
            : "Только черновик · не все проверки пройдены"}
        </label>
        {noChanges ? <p role="status">Изменений для публикации нет.</p> : needsReview && <div role="alert">
          <p>Проект или результаты проверок изменились. Проверьте код, ветки и режим черновика.</p>
          <button type="button" className="button" disabled={loadingBase} onClick={() => {
            setReviewed(session.publication_revision);
            setError(null);
          }}>Подтвердить изменения</button>
        </div>}
        <button type="submit" className="button button--primary" disabled={loadingBase || noChanges || needsReview}>
          {loadingBase ? "Ожидание целевой ветки…" : publishing ? "Публикация…" : existing && session.pr_url ? "Отправить изменения и обновить PR/MR" : "Отправить изменения и создать PR/MR"}
        </button>
      </fieldset>
    </form>}
  </section>;
}
