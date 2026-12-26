import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { newKey } from "../../api/api";
import { ApiError } from "../../api/errors";
import type { GitConnectionsApi, RepositoryApi, RepositoryBranches, RepositoryImport as ImportBody } from "../../api/repositories";
import { ErrorNotice, QuietStatus } from "../Notice";
import { GitConnections } from "./GitConnections";
import { useRepositoryLoad } from "./useRepositoryLoad";

function canonicalUrl(url: string) {
  return url.trim().replace(/\/$/, "").replace(/\.git$/, "");
}

export function RepositoryImport({ branches, connections, refreshUrl, previousBranch, submit, onBusy }: {
  branches?: RepositoryApi["branches"];
  connections?: GitConnectionsApi;
  refreshUrl?: string;
  previousBranch?: string | null;
  submit(body: ImportBody, key: string): Promise<void>;
  onBusy(busy: boolean): void;
}) {
  const [remote, setRemote] = useState(refreshUrl ?? "");
  const [ref, setRef] = useState("");
  const [manual, setManual] = useState(!branches);
  const [options, setOptions] = useState<(RepositoryBranches & { page: number }) | null>(null);
  const [branch, setBranch] = useState("");
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<unknown>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const [credential, setCredential] = useState("");
  const [manage, setManage] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const attempt = useRef<{ body: string; key: string } | null>(null);
  const list = useRepositoryLoad(useCallback(signal => connections ? connections.list(signal) : Promise.resolve([]), [connections]));
  const available = list.data?.filter(connection =>
    connection.state === "active" && (!remote.trim() || canonicalUrl(remote) === connection.remote_url)) ?? [];
  const chosen = available.some(connection => connection.id === credential) ? credential : "";
  const selected = options?.branches.find(item => item.name === branch);
  const source = { remote_url: remote.trim(), ...(chosen ? { credential_ref: chosen } : {}) };
  const pending = busy || (!!credential && !chosen);
  const changed = error instanceof ApiError && error.code === "REPOSITORY_BRANCH_CHANGED";
  const invalidRef = manual && error instanceof ApiError && error.code === "REPOSITORY_REVISION_INVALID";
  const refreshList = changed || options?.branches.length === 0;
  const invalid = invalidRef || (!!options && !selected && !refreshList) || (!!branches && manual && !ref.trim());
  const action = refreshList ? "Обновить ветки"
    : !manual && !options ? (loadError ? "Повторить" : "Показать ветки")
    : error !== null && !invalidRef ? "Повторить"
    : refreshUrl ? "Создать новый снимок" : "Загрузить снимок";

  function resetBranches() {
    request.current?.abort();
    setLoading(false);
    setOptions(null);
    setBranch("");
    setLoadError(null);
    setError(null);
  }

  async function discover(page = 1) {
    if (!branches || loading || pending) return;
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setLoadError(null);
    setError(null);
    if (page === 1) setOptions(null);
    try {
      const result = await branches({ ...source, page }, controller.signal);
      if (controller.signal.aborted) return;
      if (options && page > 1) {
        // A pinned default may appear on a later page. Keep the SHA that was originally shown.
        const seen = new Set(options.branches.map(item => item.name));
        const unique = [...options.branches, ...result.branches.filter(item => !seen.has(item.name))];
        setOptions({ ...options, page, has_more: result.has_more, branches: unique });
      } else {
        setOptions({ ...result, page });
        setBranch(branch || previousBranch || result.default_branch || "");
      }
    } catch (failure) {
      if (!controller.signal.aborted) setLoadError(failure);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || loading || invalid) return;
    if (!manual && (!options || refreshList)) return discover();
    if (!manual && !selected) return;
    const body = !manual && selected
      ? { ...source, ref: selected.name, expected_commit_sha: selected.commit_sha }
      : { ...source, ref: ref.trim() || "HEAD" };
    const encoded = JSON.stringify(body);
    if (attempt.current?.body !== encoded) attempt.current = { body: encoded, key: newKey() };
    setBusy(true);
    onBusy(true);
    setError(null);
    try {
      await submit(body, attempt.current.key);
      attempt.current = null;
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(false);
      onBusy(false);
    }
  }

  if (manage && connections) return <GitConnections api={connections} initialRemote={remote} fixedRemote={!!refreshUrl} onBusy={onBusy}
    onCreated={connection => {
      resetBranches();
      setRemote(connection.remote_url);
      setCredential(connection.id);
      setManage(false);
      list.reload();
    }}
    onBack={() => { setManage(false); list.reload(); }} />;

  return <form className="repository-form" onSubmit={event => void send(event)}>
    <label>URL репозитория *<input type="url" className="input" required maxLength={500} value={remote} readOnly={Boolean(refreshUrl)}
      placeholder="https://github.com/owner/project" disabled={busy}
      onChange={event => { resetBranches(); setRemote(event.target.value); setCredential(""); setRef(""); }} /></label>
    {connections && <>
      {(available.length > 0 || credential) && <label>Приватное подключение
        <select className="input" value={credential} disabled={busy || list.loading} onChange={event => {
          resetBranches();
          const connection = available.find(item => item.id === event.target.value);
          setCredential(connection?.id ?? "");
          if (connection && !remote.trim()) setRemote(connection.remote_url);
        }}>
          <option value="">Без подключения</option>
          {credential && !chosen && <option value={credential} disabled>{list.loading ? "Загрузка…" : "Подключение недоступно"}</option>}
          {available.map(connection => <option key={connection.id} value={connection.id}>{connection.remote_url}</option>)}
        </select>
      </label>}
      {list.error !== null && <ErrorNotice title="Подключения не загружены" error={list.error}
        action={<button type="button" className="button button--small" onClick={list.reload}>Повторить</button>} />}
      <button type="button" className="text-link" disabled={busy} onClick={() => { resetBranches(); setManage(true); }}>+ Добавить подключение</button>
    </>}
    {manual && <label>Ветка или коммит
      <input className="input" value={ref} required={!!branches} disabled={busy}
        maxLength={1024} placeholder={branches ? "Имя ветки или SHA коммита" : "HEAD"}
        onChange={event => { setRef(event.target.value); setError(null); }} />
    </label>}
    {options && (options.branches.length ? <>
      <label>Ветка<select className="input" value={selected?.name ?? ""} disabled={pending || loading}
        onChange={event => { setBranch(event.target.value); setError(null); }}>
        {!selected && <option value="" disabled>Выберите ветку</option>}
        {options.branches.map(item => <option key={item.name} value={item.name}>
          {item.name}{item.name === options.default_branch ? " · основная" : ""} · {item.commit_sha.slice(0, 8)}
        </option>)}
      </select></label>
      {previousBranch && !selected && <p className="muted small">Прежняя ветка «{previousBranch}» не найдена в списке.</p>}
      {options.has_more && <button className="text-link" type="button" disabled={pending || loading}
        onClick={() => void discover(options.page + 1)}>Загрузить ещё ветки</button>}
    </> : <QuietStatus>В репозитории пока нет веток. Создайте первый коммит и обновите список.</QuietStatus>)}
    {loadError instanceof ApiError && loadError.code === "REPOSITORY_SIZE_LIMIT"
      ? <ErrorNotice title="Список веток слишком большой" detail="Укажите ветку или коммит вручную." />
      : loadError !== null && <ErrorNotice title="Не удалось загрузить ветки" error={loadError} />}
    {error !== null && <ErrorNotice title={refreshUrl ? "Снимок не обновлён" : "Репозиторий не загружен"} error={error} />}
    {[error, loadError].some(value => value instanceof ApiError && value.code === "REPOSITORY_ACCESS_REQUIRED") && <p>{connections
      ? "Для закрытого репозитория выберите или добавьте подключение."
      : "Для закрытого репозитория скачайте его архив ZIP и приложите к чату как файл."}</p>}
    {busy || loading ? <QuietStatus busy>{busy ? "Загрузка снимка" : "Загрузка веток"}</QuietStatus>
      : <div className="repository-actions">
        <button className="button button--primary" disabled={pending || invalid}>{action}</button>
        {options && !refreshList && <button type="button" className="button button--small" disabled={pending}
          onClick={() => void discover()}>Обновить ветки</button>}
        {branches && <button type="button" className="text-link" disabled={pending}
          onClick={() => { resetBranches(); setManual(!manual); }}>
          {manual ? "Выбрать из списка" : "Указать ветку или коммит"}
        </button>}
      </div>}
  </form>;
}
