import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import { newKey } from "../../api/api";
import type { CodingApi, CodingSessionView, CodingTurnView } from "../../api/coding";
import type { RepositorySnapshot } from "../../api/repositories";
import { hasWorkspaceView, type WorkspaceViewProps } from "../../app/extensions";
import { projectTests, advanceCoding, STARTING } from "../../domain/codingProgress";
import { clearGeneratedFileFocus } from "../../extensions/load";
import { ErrorNotice, QuietStatus } from "../Notice";
import { Branch, Chevron, Download, Paperclip, Plus } from "../icons";
import { ApiError, describeCode } from "../../api/errors";
import { ProjectZip } from "../ProjectZip";
import { CodingComposer } from "../chat/CodingComposer";
import { AgentBlock, UserBubble, clock } from "../chat/entries";
import { SourceMessage } from "../chat/SourceMessage";
import { MessageText } from "../chat/MessageText";
import { SkippedFiles } from "../SkippedFiles";
import { CodingChecks, fileCount } from "./CodingChecks";
import { PublishPr, type Publication } from "./PublishPr";
import "./coding.css";

const STACK_PRESETS = [
  ["python", "Python"], ["typescript node", "TypeScript / Node.js"], ["go", "Go"],
  ["java", "Java"], ["rust", "Rust"], ["custom", "Другой стек…"],
];

const forms = new Intl.PluralRules("ru-RU");

function runningTurn(session: CodingSessionView) {
  const last = session.turns.at(-1);
  return last?.status === "queued" || last?.status === "running" ? last.turn_id : null;
}

function sessionLabel(session: CodingSessionView, number: number) {
  const { passed, failed, skipped, runs } = projectTests(session);
  const total = passed + failed + skipped;
  const form = forms.select(total);
  const tests = total && runs.length === 1 ? ` · ${total} ${form === "one" ? "тест" : form === "few" ? "теста" : "тестов"}` : "";
  const stack = session.sandbox_capabilities?.stack || session.target_stack;
  const title = stack === "node" ? "Node.js" : STACK_PRESETS.find(([id]) => id === stack)?.[1] ?? stack;
  if (session.status !== "ready" || runningTurn(session)) return `Сессия ${number} · ${title} · В работе`;
  return `Сессия ${number} · ${title} · ${fileCount(session.diff_stat.total_changed)}${tests}`;
}

function modelLabel(model: string | null | undefined) {
  const name = model?.split(":").at(-1);
  return name === "deepseek-v4.1-flash" ? "DeepSeek V4.1 Flash" : name;
}

function SpecificationZip({ context }: WorkspaceViewProps) {
  const { model_id, number } = context.version!;
  return <a className="button button--small button--ghost" download
    href={context.api.coding!.specBundleZipUrl(model_id, number)}
    aria-label="Скачать спецификацию в ZIP"><Download size={16}/>Спецификация ZIP</a>;
}

function ModelApproval({ context }: WorkspaceViewProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  async function approve() {
    if (!context.approveVersion || busy) return;
    setBusy(true);
    setError(null);
    try {
      await context.approveVersion();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }
  return <details>
    <summary>Утвердить модель v{context.version!.number}</summary>
    <p>Утверждение нельзя отменить. Для публикации обычного PR/MR также нужны успешные проверки.</p>
    <button className="button button--small" type="button" disabled={busy} onClick={() => void approve()}>
      {busy ? "Утверждение…" : "Утвердить модель без создания сервиса"}
    </button>
    {error != null && <ErrorNotice error={error} title="Не удалось утвердить модель" />}
  </details>;
}

export function CodingAgentView({ context }: WorkspaceViewProps) {
  if (!context.api.coding || !context.version) return <p className="muted">Сначала создайте модель.</p>;
  return <CodingWorkspace key={context.version.id} context={context} api={context.api.coding} />;
}

function CodingWorkspace({ context, api }: WorkspaceViewProps & { api: CodingApi }) {
  const version = context.version!;
  const sessionId = context.session.id;
  const repositories = context.api.repositories;
  const [sessions, setSessions] = useState<CodingSessionView[]>([]);
  const [listError, setListError] = useState<unknown>(null);
  const latestList = useRef(sessions);
  latestList.current = sessions;
  const listRequest = useRef<AbortController | null>(null);
  const lastSync = useRef<string | null>(null);
  const [snapshots, setSnapshots] = useState<RepositorySnapshot[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [loadingProjects, setLoadingProjects] = useState(Boolean(repositories));
  const [projectError, setProjectError] = useState<unknown>(null);
  const [retry, setRetry] = useState(0);
  const [projectRetry, setProjectRetry] = useState(0);
  const [showSetup, setShowSetup] = useState(false);
  const [snapshotId, setSnapshotId] = useState<string>();
  const [stackPreset, setStackPreset] = useState("");
  const [customStack, setCustomStack] = useState("");
  const [creating, setCreating] = useState(false);
  const createAttempt = useRef<{ key: string; project?: string; stack?: string } | null>(null);
  const [createError, setCreateError] = useState<unknown>(null);
  const [localId, setLocalId] = useState<string>();
  const selectedId = context.codingSessionId ?? localId;
  const selected = selectedId ? sessions.find(s => s.coding_session_id === selectedId)
    : context.snapshotId ? sessions.find(s => s.snapshot_id === context.snapshotId) : sessions[0];
  const setup = showSetup || !sessions.length || (!selectedId && !selected);
  const selectedSnapshot = snapshots.find(s => s.id === selected?.snapshot_id);
  const waitingForBase = !!repositories && !!selected?.snapshot_id && !selectedSnapshot;
  const activeId = setup ? undefined : selected?.coding_session_id;
  const project = snapshotId ?? context.snapshotId ?? (projectError || snapshots.length > 1 ? undefined : snapshots[0]?.id ?? "");
  const available = project === "" || snapshots.some(s => s.id === project);
  const lastSnapshot = useRef(context.snapshotId);
  const { selectCodingSession } = context;

  useEffect(() => {
    const ac = new AbortController();
    setLoading(true);
    setError(null);
    api.listSessions(sessionId, ac.signal).then(list => {
      if (!ac.signal.aborted) setSessions(list.filter(s => s.model_ref.version_id === version.id));
    }).catch(err => {
      if (!ac.signal.aborted) setError(err);
    }).finally(() => {
      if (!ac.signal.aborted) setLoading(false);
    });
    return () => ac.abort();
  }, [api, sessionId, version.id, retry]);

  // The selected project refreshes independently, including local optimistic turns.
  const resume = useCallback(async () => {
    if (document.hidden || loading || error != null || creating || listRequest.current) return;
    const ac = new AbortController();
    listRequest.current = ac;
    const { signal } = ac;
    try {
      const rows = await api.listProjects(sessionId, signal);
      if (signal.aborted) return;
      const known = new Map(latestList.current.map(s => [s.coding_session_id, s]));
      const changed = rows.filter(row => {
        const previous = known.get(row.coding_session_id);
        return row.model_id === version.model_id && row.version_number === version.number
          && row.coding_session_id !== activeId
          && (!previous || previous.status !== row.status || previous.updated_at !== row.updated_at);
      });
      const fresh = await Promise.all(changed.map(row => api.getSession(row.coding_session_id, signal)));
      if (signal.aborted) return;
      setListError(null);
      if (fresh.length) setSessions(prev => {
        const all = new Map([...prev, ...fresh].map(s => [s.coding_session_id, s]));
        return rows.flatMap(row => all.get(row.coding_session_id) ?? []);
      });
    } catch (err) {
      if (!signal.aborted) setListError(err);
    } finally {
      if (listRequest.current === ac) listRequest.current = null;
    }
  }, [api, sessionId, version.model_id, version.number, activeId, creating, loading, error]);

  useEffect(() => {
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    return () => {
      listRequest.current?.abort();
      listRequest.current = null;
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [resume]);

  // A link from another tab can point to a project created since this list loaded.
  useEffect(() => {
    if (selectedId && !selected && !error) void resume();
  }, [selectedId, selected, error, resume]);

  useEffect(() => {
    if (!version.approved && sessions.some(s => s.approved && s.model_ref.version_id === version.id
      && s.model_ref.spec_hash === version.spec_hash)) context.recordApproval?.();
  }, [sessions, version, context.recordApproval]);

  useEffect(() => {
    if (!repositories) return;
    const ac = new AbortController();
    setLoadingProjects(true);
    setProjectError(null);
    repositories.list(sessionId, ac.signal).then(snaps => {
      if (!ac.signal.aborted) setSnapshots(snaps);
    }).catch(err => {
      if (!ac.signal.aborted) setProjectError(err);
    }).finally(() => {
      if (!ac.signal.aborted) setLoadingProjects(false);
    });
    return () => ac.abort();
  }, [repositories, sessionId, context.snapshotId, projectRetry]);

  useEffect(() => {
    if (!context.codingSessionId && selected) selectCodingSession?.(selected.coding_session_id);
  }, [selected, context.codingSessionId, selectCodingSession]);

  useEffect(() => {
    if (context.snapshotId && lastSnapshot.current !== context.snapshotId) chooseProject(context.snapshotId);
    lastSnapshot.current = context.snapshotId;
  }, [context.snapshotId]);

  function chooseProject(id: string) {
    setSnapshotId(id);
    // The repository picker can select the same snapshot automatically.
    if (createAttempt.current?.project !== id) resetSetup(true);
  }

  function resetSetup(open: boolean) {
    createAttempt.current = null;
    setCreateError(null);
    setShowSetup(open);
  }

  function select(id: string) {
    resetSetup(false);
    setLocalId(id);
    selectCodingSession?.(id);
  }

  const updateSession = useCallback((fresh: CodingSessionView) => {
    setSessions(prev => prev.map(s => s.coding_session_id === fresh.coding_session_id ? fresh : s));
  }, []);

  const canCreate = available && !loadingProjects && !creating && (stackPreset !== "custom" || customStack.trim() !== "");
  async function create(form: HTMLFormElement) {
    if (!canCreate) return;
    const route = window.location.hash;
    const stack = stackPreset === "custom" ? customStack.trim() : stackPreset || undefined;
    const previous = createAttempt.current;
    const attempt = previous && previous.project === project && previous.stack === stack
      ? previous : { key: newKey(), project, stack };
    createAttempt.current = attempt;
    setCreating(true);
    setCreateError(null);
    try {
      const created = await api.createSession(sessionId, {
        model_id: version.model_id, version_number: version.number,
        snapshot_id: project || undefined, target_stack: stack,
      }, attempt.key);
      if (!form.isConnected) return;
      setSessions(prev => [created, ...prev.filter(s => s.coding_session_id !== created.coding_session_id)]);
      if (createAttempt.current !== attempt) return;
      // The coding chat may still be mounted beside another tab.
      if (window.location.hash !== route) return resetSetup(false);
      select(created.coding_session_id);
      context.openCodingChat?.();
    } catch (err) {
      if (!form.isConnected) return;
      if (createAttempt.current === attempt) {
        setShowSetup(true);
        setCreateError(err);
      }
      // The server may have created the project even if the form has since changed.
      await resume();
    } finally {
      setCreating(false);
    }
  }

  function openRepository() {
    setShowSetup(true);
    context.openView("coding");
    context.openRepository?.();
  }

  const status = loading ? <QuietStatus busy>Загрузка сессий</QuietStatus> : error != null &&
    <ErrorNotice error={error} title="Сессии не загружены"
      action={<button className="text-link" onClick={() => setRetry(n => n + 1)}>Повторить</button>} />;
  if (status) return <>{status}{context.codingChatHost && createPortal(<div className="chat__body">{status}</div>, context.codingChatHost)}</>;
  return <div className="view coding-view">
    {listError != null && <ErrorNotice error={listError} title="Не удалось обновить список сессий" action={
      <button type="button" className="text-link" onClick={() => void resume()}>Повторить</button>
    }/>}
    {sessions.length > 0 && <div className="coding-session-bar">
      <div className="coding-session-picker">
      <select aria-label="Сессия кодинг-агента" value={selected?.coding_session_id ?? ""} disabled={creating}
        onChange={e => select(e.target.value)}>
        {!selected && <option value="" disabled>Выберите сессию</option>}
        {sessions.map((s, i) => <option key={s.coding_session_id} value={s.coding_session_id}>
          {sessionLabel(s, sessions.length - i)}
        </option>)}
      </select>
      <Chevron size={17}/>
      </div>
      <button type="button" className="button button--small button--ghost" disabled={creating} aria-expanded={showSetup}
        aria-label={showSetup ? "Закрыть настройки новой сессии" : "Новая сессия"} onClick={() => resetSetup(!showSetup)}>
        {showSetup ? "Отмена" : <><Plus size={16}/>Новая</>}
      </button>
    </div>}
    {selectedId && !selected && <ErrorNotice title="Сессия из ссылки недоступна для этой версии" />}
    {!version.approved && !selected?.approved && context.approveVersion && <ModelApproval context={context} />}
    {context.codingChatHost && (setup || !selected) && createPortal(
      <div className="chat__body"><div className="empty empty--chat">
        <h2 className="empty__title">{setup ? "Новая задача" : "Сессия недоступна"}</h2>
        <p className="empty__text">{setup ? "Выберите проект и стек для модели v" + version.number + "." : "Выберите другую сессию для этой версии модели."}</p>
        <button type="button" className="button" onClick={() => context.openView("coding")}>К настройкам проекта</button>
      </div></div>, context.codingChatHost)}
    {(setup ? projectError != null : waitingForBase && !loadingProjects) &&
      <ErrorNotice error={projectError} title={setup ? "Не удалось загрузить проекты" : "Не удалось определить целевую ветку"} action={
        <button type="button" className="text-link" onClick={() => setProjectRetry(n => n + 1)}>Повторить</button>
      }/>}
    {setup && <section className="card coding-setup">
      <div className="coding-step__pair">
        <strong>Новая сессия · модель v{version.number}</strong>
        {context.openRepository && <button className="text-link" type="button" disabled={creating} onClick={openRepository}>
          <Branch size={16} /> Подключить репозиторий
        </button>}
      </div>
      {loadingProjects && <QuietStatus busy>Загрузка проектов</QuietStatus>}
      {createError instanceof ApiError && createError.retryable && !createError.code
        ? <QuietStatus>Не удалось подтвердить создание сессии. Повтор с теми же настройками не создаст копию.</QuietStatus>
        : createError != null && <ErrorNotice error={createError} title="Не удалось создать сессию" />}
      <form className="coding-setup__form" onSubmit={event => {event.preventDefault(); void create(event.currentTarget);}}>
        <label>Проект
          <select value={available ? project : "?"} disabled={creating || loadingProjects}
            onChange={e => chooseProject(e.target.value)}>
            {!available && <option disabled value="?">{project ? "Снимок недоступен" : "Выберите проект"}</option>}
            {snapshots.map(s => <option key={s.id} value={s.id}>
              {s.remote_url.replace(/^https?:\/\/[^/]+\//, "")} · {s.branch && s.branch + " · "}{s.commit_sha.slice(0, 7)}
            </option>)}
            <option value="">С нуля</option>
          </select>
        </label>
        <label>Стек
          <select value={stackPreset} disabled={creating} onChange={e => setStackPreset(e.target.value)}>
            <option value="">{project === "" ? "Python по умолчанию" : "По файлам проекта"}</option>
            {STACK_PRESETS.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select>
        </label>
        {stackPreset === "custom" && <label>Свой стек
          <input required maxLength={120} disabled={creating} placeholder="Kotlin + Spring" value={customStack}
            onChange={e => setCustomStack(e.target.value)} />
        </label>}
        <button type="submit" className="button button--primary" disabled={!canCreate}>
          {creating ? "Создаю…" : "Создать сессию"}
        </button>
      </form>
    </section>}
    {setup && <div className="coding-actions"><SpecificationZip context={context}/></div>}
    {selected && !setup && <CodingSession key={selected.coding_session_id} api={api} session={selected} lastSync={lastSync}
      loadingBase={waitingForBase} baseBranch={selectedSnapshot?.branch}
      context={context} onUpdate={updateSession} number={sessions.length - sessions.indexOf(selected)} />}
  </div>;
}

function CodingHistory({ turns }: { turns: CodingTurnView[] }) {
  const scroll = useRef<HTMLDivElement>(null);
  const last = turns.at(-1);
  useLayoutEffect(() => {
    const list = scroll.current;
    if (list) list.scrollTop = list.scrollHeight;
  }, [last?.turn_id, last?.status]);
  return <div className="chat__body" ref={scroll}>
    {!last && <div className="empty empty--chat">
      <h2 className="empty__title">Проект готов к работе</h2>
      <p className="empty__text">Опишите задачу. Агент внесёт изменения и проверит код.</p>
    </div>}
    <ol className="timeline" aria-label="История кодинг-агента">
      {turns.map(turn => <Fragment key={turn.turn_id}>
        <UserBubble time={clock(turn.created_at)} text={<SourceMessage text={turn.user_message}/>}>
          {turn.attachments?.map((file, i) => <div className="msg__note" key={i}>
            <Paperclip size={15}/> {file.filename}
            <SkippedFiles files={file.skipped}/>
          </div>)}
        </UserBubble>
        {(turn.assistant_reply || turn.error_message || turn.status === "cancelled") &&
          <AgentBlock time={clock(turn.finished_at)} author="Кодинг-агент">
            {turn.assistant_reply && (turn.assistant_reply.length > 360 ? <>
              <p className="coding-excerpt">{turn.assistant_reply.slice(0, 164).replace(/\s+\S*$/, "")}…</p>
              <details className="conversation-disclosure"><summary>Весь ответ</summary>
                <MessageText text={turn.assistant_reply}/>
              </details>
            </> : <MessageText text={turn.assistant_reply}/>)}
            {turn.error_message && <p className="warn-text">{describeCode(turn.error_code) ?? turn.error_message}</p>}
            {turn.status === "cancelled" && <p>Остановлено</p>}
          </AgentBlock>}
      </Fragment>)}
    </ol>
  </div>;
}

interface SessionProps {
  number: number;
  api: CodingApi;
  session: CodingSessionView;
  onUpdate: (fresh: CodingSessionView) => void;
  baseBranch?: string | null;
  loadingBase: boolean;
  lastSync: RefObject<string | null>;
}

function CodingSession({ context, api, session, onUpdate, number, baseBranch, loadingBase, lastSync }: SessionProps & WorkspaceViewProps) {
  const id = session.coding_session_id;
  const latest = session.turns.at(-1);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [showPr, setShowPr] = useState(false);
  const [publication, setPublication] = useState<Publication>();
  const [opening, setOpening] = useState(false);
  const [publishing, setPublishing] = useState(false);
  const [syncError, setSyncError] = useState<unknown>(null);
  const request = useRef<{ controller: AbortController; promise: Promise<CodingSessionView | undefined> } | null>(null);
  const [progress, setProgress] = useState(STARTING);
  const [retry, setRetry] = useState(0);
  const stream = useRef({ turnId: "", after: 0 });
  const active = runningTurn(session);
  const busy = pending || !!active;
  const editing = showPr && !publication;
  const refresh = useCallback(() => {
    if (request.current) return request.current.promise;
    const ac = new AbortController();
    const promise = api.getSession(id, ac.signal).then(fresh => {
      if (ac.signal.aborted) return;
      onUpdate(fresh);
      setSyncError(null);
      return fresh;
    }).catch(err => {
      if (!ac.signal.aborted) setSyncError(err);
      return undefined;
    }).finally(() => {
      if (request.current?.controller === ac) request.current = null;
    });
    request.current = { controller: ac, promise };
    return promise;
  }, [api, id, onUpdate]);

  useEffect(() => () => {
    request.current?.controller.abort();
    request.current = null;
  }, [refresh]);

  // The initial list already contains full views. Revalidate when switching projects or checks.
  const latestCheck = context.checks.find(check => check.results?.length)?.runId;
  const syncKey = JSON.stringify([id, latestCheck]);
  const approvalPending = context.version?.approved && !session.approved;
  useEffect(() => {
    lastSync.current ??= syncKey;
    if (busy || publishing || (lastSync.current === syncKey && !approvalPending)) return;
    let active = true;
    void refresh().then(fresh => {
      if (active && fresh) lastSync.current = syncKey;
    });
    return () => { active = false; };
  }, [lastSync, syncKey, approvalPending, busy, publishing, refresh]);

  useEffect(() => {
    if (busy || publishing) {
      request.current?.controller.abort();
      request.current = null;
      return;
    }
    const resume = () => { if (!document.hidden) void refresh(); };
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    return () => {
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [refresh, busy, publishing]);

  useEffect(() => {
    if (busy || publishing || (!editing && session.status === "ready")) return;
    const timer = window.setInterval(() => {
      if (!document.hidden && !request.current) void refresh();
    }, session.status === "ready" ? 8000 : 2500);
    return () => window.clearInterval(timer);
  }, [refresh, busy, publishing, editing, session.status]);

  function closePr() {
    setShowPr(false);
    setPublication(undefined);
  }

  // A new turn supersedes the last publication notice, including after a refresh.
  useLayoutEffect(() => {
    if (publication) closePr();
  }, [latest?.turn_id]);

  async function togglePr() {
    if (showPr) return closePr();
    setOpening(true);
    const fresh = await refresh();
    if (fresh?.status === "ready" && !runningTurn(fresh)) setShowPr(true);
    setOpening(false);
  }

  // An expired login can close an already open stream without a 401 or turn_finished.
  useEffect(() => {
    if (!active) return;
    const ac = new AbortController();
    if (stream.current.turnId !== active) {
      stream.current = { turnId: active, after: 0 };
      setProgress(STARTING);
    }
    const cursor = stream.current;
    let attempts = 0;
    let timer: number | undefined;
    function repeat(next: () => void, failure?: unknown) {
      if (ac.signal.aborted) return;
      if (attempts >= 3 || (failure instanceof ApiError && !failure.retryable)) {
        setError(failure ?? new Error("Поток событий прервался."));
        return;
      }
      timer = window.setTimeout(next, 500 * 2 ** attempts++);
    }
    async function check(streamError?: unknown) {
      if (ac.signal.aborted) return;
      try {
        const fresh = await api.getSession(id, ac.signal);
        if (ac.signal.aborted) return;
        onUpdate(fresh);
        if (runningTurn(fresh) === cursor.turnId) repeat(watch, streamError);
      } catch (err) {
        repeat(check, err);
      }
    }
    async function watch() {
      try {
        for await (const event of api.streamTurnEvents(id, cursor.turnId, cursor.after, ac.signal)) {
          if (ac.signal.aborted) return;
          if (event.id <= cursor.after) continue;
          cursor.after = event.id;
          attempts = 0;
          setProgress(prev => advanceCoding(prev, event));
          if (event.type === "turn_finished") break;
        }
      } catch (err) {
        return check(err);
      }
      return check();
    }
    void watch();
    return () => { ac.abort(); window.clearTimeout(timer); };
  }, [api, id, active, onUpdate, retry]);

  async function send(body: Parameters<CodingApi["startTurn"]>[1], key: string) {
    if (busy || publishing || session.status !== "ready" || !body.message.trim()) return false;
    setError(null);
    setPending(true);
    setProgress(STARTING);
    try {
      const turn = await api.startTurn(id, body, key);
      if (session.turns.some(previous => previous.turn_id === turn.turn_id)) return true;
      onUpdate({ ...session, turns: [...session.turns, {
        ...turn, user_message: body.message, assistant_reply: null, error_code: null, error_message: null, finished_at: null,
      }] });
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.code === "CODING_TURN_BUSY") await refresh();
      throw err;
    } finally {
      setPending(false);
    }
  }

  const model = modelLabel(session.model_label);
  const ready = !busy && session.status === "ready";
  const hasFiles = session.workspace_file_count != null
    ? session.workspace_file_count > 0 : Boolean(session.snapshot_id || session.diff_stat.created.length);
  const changed = session.has_unpublished_changes ?? session.diff_stat.total_changed > 0;
  const dock = context.codingChatHost;
  const activity = busy && <QuietStatus busy>{progress.repair && progress.repair !== progress.activity && progress.repair + " · "}{progress.activity}</QuietStatus>;
  function retryStream() {
    setError(null);
    setRetry(v => v + 1);
  }
  const issue = error != null && <ErrorNotice error={error} title="Ошибка кодинг-агента"
    action={active && <button className="text-link" type="button" onClick={retryStream}>Обновить</button>} />;
  const composer = <CodingComposer key={id} session={session} number={number} openProject={() => context.openView("coding")} api={context.api} busy={!ready || publishing} onSend={send}
    onStop={active ? () => {
      void api.cancelTurn(id, active).then(() => { if (error != null) retryStream(); }).catch(setError);
    } : undefined} />;

  return <>
    <div className="coding-meta">
      <span>{model && <strong>{model} · </strong>}Модель v{session.model_ref.version_number}{session.approved && " · утверждена"}</span>
      {context.openCodingChat && <button type="button" className={dock ? "text-link coding-jump" : "button button--small button--soft"}
        onClick={context.openCodingChat}>В чат кода</button>}
      {activity}
    </div>
    {!dock && issue}
    {syncError != null && <ErrorNotice error={syncError} title="Данные проекта могут быть устаревшими" action={
      <button type="button" className="text-link" onClick={() => void refresh()}>Обновить</button>
    }/>}
    {!busy && !ready && <QuietStatus busy>В проекте идёт работа. Результаты обновятся автоматически.</QuietStatus>}
    {!busy && latest?.status === "cancelled" && <QuietStatus>
      Остановлено{session.diff_stat.total_changed > 0 && " · частичные изменения сохранены"}
    </QuietStatus>}
    {!busy && latest?.status === "failed" && <ErrorNotice title="Не удалось закончить работу"
      detail={describeCode(latest.error_code) ?? latest.error_message ?? undefined} />}
    <CodingChecks api={api} session={session} context={context} live={busy ? progress : undefined} />

    <div className="coding-actions coding-delivery">
      {ready && hasFiles && <ProjectZip api={api} session={session} refresh={refresh} disabled={publishing} />}
      <SpecificationZip context={context}/>
      {ready && hasFiles && hasWorkspaceView("files") && <button className="text-link" type="button" onClick={() => {
        clearGeneratedFileFocus();
        context.openView("files");
      }}>Файлы</button>}
      {((ready && changed) || showPr) && <button type="button" className="button button--small button--ghost" aria-expanded={showPr}
        disabled={opening || publishing} onClick={() => void togglePr()}>
        {opening ? "Обновление…" : publication ? "Скрыть результат публикации" : editing ? "Закрыть форму публикации"
          : session.pr_url ? "Обновить PR/MR" : "Создать PR/MR"}
      </button>}
      {session.pr_url && !showPr && <a className="text-link" href={session.pr_url} target="_blank" rel="noreferrer">Открыть PR/MR ↗</a>}
    </div>
    {!showPr && session.branch && !session.pr_url && <p className="muted">
      Изменения отправлены в ветку <code>{session.branch}</code> · PR/MR не создан
    </p>}
    {showPr && <PublishPr api={api} session={session} onUpdate={onUpdate} refresh={refresh} baseBranch={baseBranch}
      loadingBase={loadingBase} result={publication} onPublished={setPublication}
      publishing={publishing} onPublishing={setPublishing} disabled={!ready || syncError != null}/>}

    {dock && createPortal(<>
      <CodingHistory turns={session.turns}/>
      <div className="chat__footer">
        {activity}
        {issue}
        {composer}
      </div>
    </>, dock)}
  </>;
}
