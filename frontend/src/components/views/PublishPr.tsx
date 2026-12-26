import { useState } from "react";
import type { CodingApi, CodingSessionView } from "../../api/coding";
import { describeCode } from "../../api/errors";
import { ErrorNotice } from "../Notice";

interface Props {
  api: CodingApi;
  session: CodingSessionView;
  onUpdate: (fresh: CodingSessionView) => void;
  baseBranch?: string | null;
}

type Publication = Awaited<ReturnType<CodingApi["publishPr"]>>;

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

export function PublishPr({ api, session, onUpdate, baseBranch }: Props) {
  const [error, setError] = useState<unknown>(null);
  const [publishing, setPublishing] = useState(false);
  const [result, setResult] = useState<Publication>();
  const draftRequired = session.verification_summary.recommended_pr_draft;
  const branch = session.branch || `proveryalka/v${session.model_ref.version_number}-${session.coding_session_id.slice(3, 9)}`;

  async function submit(form: HTMLFormElement) {
    if (publishing || result) return;
    const values = new FormData(form);
    const field = (name: string) => String(values.get(name) ?? "").trim();
    setPublishing(true);
    setError(null);
    try {
      const published = await api.publishPr(session.coding_session_id, {
        remote_url: field("remote"), token: field("token"), branch: field("branch"), base_branch: field("base") || undefined,
        pr_title: field("title") || undefined, create_pr: true, draft: draftRequired || values.has("draft"),
      });
      setResult(published);
      onUpdate(await api.getSession(session.coding_session_id));
    } catch (err) {
      setError(err);
    } finally {
      setPublishing(false);
    }
  }

  return <section className="card coding-publish">
    {error != null && <ErrorNotice error={error} title={result ? "Состояние сессии не обновилось" : "Не удалось опубликовать изменения"}/>}
    {result ? <PublicationStatus result={result}/> : <form autoComplete="off" onSubmit={e => {
      e.preventDefault();
      void submit(e.currentTarget);
    }}>
      <fieldset disabled={publishing}>
        <legend>Публикация в GitHub или GitLab</legend>
        <label>Репозиторий
          <input type="url" required name="remote" defaultValue={session.remote_url ?? ""} readOnly={Boolean(session.remote_url)}
            placeholder="https://github.com/org/repo" />
        </label>
        <label>Ветка изменений<input required name="branch" defaultValue={branch} maxLength={100} /></label>
        <label>Целевая ветка
          <input name="base" defaultValue={session.branch ? "" : baseBranch ?? ""} maxLength={100}
            placeholder={session.branch ? "Как при первой публикации" : "Основная ветка репозитория"}/>
        </label>
        <label>Заголовок PR/MR <input name="title" placeholder="Необязательно" maxLength={256} /></label>
        <label>Токен с правом записи
          <input required type="password" autoComplete="off" name="token" minLength={10} placeholder="Не сохраняется"/>
        </label>
        <label className="coding-publish__draft">
          <input name="draft" type="checkbox" disabled={draftRequired} defaultChecked={draftRequired}/>
          {!draftRequired ? "Создать черновик PR/MR" : session.approved === false
            ? "Только черновик · версия модели ещё не утверждена"
            : "Только черновик · не все проверки пройдены"}
        </label>
        <button type="submit" className="button button--primary">
          {publishing ? "Публикация…" : session.pr_url ? "Отправить изменения и обновить PR/MR" : "Отправить изменения и создать PR/MR"}
        </button>
      </fieldset>
    </form>}
  </section>;
}
