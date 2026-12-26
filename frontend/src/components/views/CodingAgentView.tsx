import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { CodingApi, CodingSessionView, CodingTurnView } from "../../api/coding";
import type { RepositorySnapshot } from "../../api/repositories";
import type { WorkspaceViewProps } from "../../app/extensions";
import { projectTests, advanceCoding, STARTING } from "../../domain/codingProgress";
import { clearGeneratedFileFocus } from "../../extensions/load";
import { ErrorNotice, QuietStatus } from "../Notice";
import { Branch, Chevron, Download, Paperclip, Plus } from "../icons";
import { describeCode } from "../../api/errors";
import { CodingComposer } from "../chat/CodingComposer";
import { AgentBlock, UserBubble, clock } from "../chat/entries";
import { SourceMessage } from "../chat/SourceMessage";
import { MessageText } from "../chat/MessageText";
import { SkippedFiles } from "../SkippedFiles";
import { CodingChecks, fileCount } from "./CodingChecks";
import { PublishPr } from "./PublishPr";
import "./coding.css";

const STACK_PRESETS = [
  ["python", "Python"], ["typescript node", "TypeScript / Node.js"], ["go", "Go"],
  ["java", "Java"], ["rust", "Rust"], ["custom", "Другой стек…"],
];

const forms = new Intl.PluralRules("ru-RU");

function sessionLabel(session: CodingSessionView, number: number) {
  const { passed, failed, skipped, runs } = projectTests(session);
  const total = passed + failed + skipped;
  const form = forms.select(total);
  const tests = total && runs.length === 1 ? ` · ${total} ${form === "one" ? "тест" : form === "few" ? "теста" : "тестов"}` : "";
  const stack = session.sandbox_capabilities?.stack || session.target_stack;
  const title = stack === "node" ? "Node.js" : STACK_PRESETS.find(([id]) => id === stack)?.[1] ?? stack;
  const last = session.turns.at(-1);
  if (last?.status === "queued" || last?.status === "running") return `Сессия ${number} · ${title} · В работе`;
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

export function CodingAgentView({ context }: WorkspaceViewProps) {
  if (!context.api.coding || !context.version) return <p className="muted">Сначала создайте модель.</p>;
  return <CodingWorkspace key={context.version.id} context={context} api={context.api.coding} />;
}

function CodingWorkspace({ context, api }: WorkspaceViewProps & { api: CodingApi }) {
  const version = context.version!;
  const sessionId = context.session.id;
  const repositories = context.api.repositories;
  const [sessions, setSessions] = useState<CodingSessionView[]>([]);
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
  const [createError, setCreateError] = useState<unknown>(null);
  const [localId, setLocalId] = useState<string>();
  const selectedId = context.codingSessionId ?? localId;
  const selected = selectedId ? sessions.find(s => s.coding_session_id === selectedId)
    : context.snapshotId ? sessions.find(s => s.snapshot_id === context.snapshotId) : sessions[0];
  const setup = showSetup || !sessions.length || (!selectedId && !selected);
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
    if (context.snapshotId && lastSnapshot.current !== context.snapshotId) {
      setSnapshotId(context.snapshotId);
      setShowSetup(true);
    }
    lastSnapshot.current = context.snapshotId;
  }, [context.snapshotId]);

  function select(id: string) {
    setLocalId(id);
    selectCodingSession?.(id);
    setShowSetup(false);
    setCreateError(null);
  }

  const updateSession = useCallback((fresh: CodingSessionView) => {
    setSessions(prev => prev.map(s => s.coding_session_id === fresh.coding_session_id ? fresh : s));
  }, []);

  const canCreate = available && !loadingProjects && !creating && (stackPreset !== "custom" || customStack.trim() !== "");
  async function create() {
    if (!canCreate) return;
    setCreating(true);
    setCreateError(null);
    try {
      const created = await api.createSession(sessionId, {
        model_id: version.model_id, version_number: version.number,
        snapshot_id: project || undefined,
        target_stack: stackPreset === "custom" ? customStack.trim() : stackPreset || undefined,
      });
      setSessions(prev => [created, ...prev]);
      select(created.coding_session_id);
      context.openCodingChat?.();
    } catch (err) {
      setCreateError(err);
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
        aria-label={showSetup ? "Закрыть настройки новой сессии" : "Новая сессия"} onClick={() => setShowSetup(!showSetup)}>
        {showSetup ? "Отмена" : <><Plus size={16}/>Новая</>}
      </button>
    </div>}
    {selectedId && !selected && <ErrorNotice title="Сессия из ссылки недоступна для этой версии" />}
    {context.codingChatHost && (setup || !selected) && createPortal(
      <div className="chat__body"><div className="empty empty--chat">
        <h2 className="empty__title">{setup ? "Новая задача" : "Сессия недоступна"}</h2>
        <p className="empty__text">{setup ? "Выберите проект и стек для модели v" + version.number + "." : "Выберите другую сессию для этой версии модели."}</p>
        <button type="button" className="button" onClick={() => context.openView("coding")}>К настройкам проекта</button>
      </div></div>, context.codingChatHost)}
    {setup && <section className="card coding-setup">
      <div className="coding-step__pair">
        <strong>Новая сессия · модель v{version.number}</strong>
        {context.openRepository && <button className="text-link" type="button" disabled={creating} onClick={openRepository}>
          <Branch size={16} /> Подключить репозиторий
        </button>}
      </div>
      {loadingProjects && <QuietStatus busy>Загрузка проектов</QuietStatus>}
      {projectError != null && <ErrorNotice error={projectError} title="Не удалось загрузить проекты" action={
        <button type="button" className="text-link" onClick={() => setProjectRetry(n => n + 1)}>Повторить</button>
      }/>}
      {createError != null && <ErrorNotice error={createError} title="Не удалось создать сессию" />}
      <form className="coding-setup__form" onSubmit={event => {event.preventDefault(); void create();}}>
        <label>Проект
          <select value={available ? project : "?"} disabled={creating || loadingProjects}
            onChange={e => setSnapshotId(e.target.value)}>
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
    {selected && !setup && <CodingSession key={selected.coding_session_id} api={api} session={selected}
      baseBranch={snapshots.find(s => s.id === selected.snapshot_id)?.branch}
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
}

function CodingSession({ context, api, session, onUpdate, number, baseBranch }: SessionProps & WorkspaceViewProps) {
  const id = session.coding_session_id;
  const latest = session.turns.at(-1);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [showPr, setShowPr] = useState(false);
  const [progress, setProgress] = useState(STARTING);
  const [retry, setRetry] = useState(0);
  const active = latest?.status === "queued" || latest?.status === "running" ? latest.turn_id : null;
  const busy = pending || !!active;

  // Reopening this tab replays the running turn, including any automatic repairs.
  useEffect(() => {
    if (!active) return;
    const ac = new AbortController();
    async function watch(turnId: string) {
      setProgress(STARTING);
      try {
        for await (const event of api.streamTurnEvents(id, turnId, 0, ac.signal)) {
          if (ac.signal.aborted) return;
          setProgress(prev => advanceCoding(prev, event));
          if (event.type === "turn_finished") break;
        }
        if (ac.signal.aborted) return;
        const fresh = await api.getSession(id, ac.signal);
        if (ac.signal.aborted) return;
        onUpdate(fresh);
        if (fresh.turns.some(t => t.turn_id === turnId && (t.status === "running" || t.status === "queued"))) {
          setError(new Error("Поток событий прервался."));
        }
      } catch (err) {
        if (!ac.signal.aborted) setError(err);
      }
    }
    void watch(active);
    return () => ac.abort();
  }, [api, id, active, onUpdate, retry]);

  async function send(body: Parameters<CodingApi["startTurn"]>[1]) {
    if (busy || !body.message.trim()) return false;
    setError(null);
    setPending(true);
    setShowPr(false);
    setProgress(STARTING);
    try {
      const turn = await api.startTurn(id, body);
      onUpdate({ ...session, turns: [...session.turns, {
        ...turn, user_message: body.message, assistant_reply: null, error_code: null, error_message: null, finished_at: null,
      }] });
      return true;
    } catch (err) {
      setError(err);
      return false;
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
  const issue = error != null && <ErrorNotice error={error} title="Ошибка кодинг-агента"
    action={active && <button className="text-link" type="button" onClick={() => {
      setError(null);
      setRetry(v => v + 1);
    }}>Обновить</button>} />;
  const composer = <CodingComposer key={id} session={session} number={number} openProject={() => context.openView("coding")} api={context.api} busy={busy} onSend={send}
    onStop={active ? () => { void api.cancelTurn(id, active).catch(setError); } : undefined} />;

  return <>
    <div className="coding-meta">
      <span>{model && <strong>{model} · </strong>}Модель v{session.model_ref.version_number}</span>
      {context.openCodingChat && <button type="button" className={dock ? "text-link coding-jump" : "button button--small button--soft"}
        onClick={context.openCodingChat}>В чат кода</button>}
      {activity}
    </div>
    {!dock && issue}
    {!busy && latest?.status === "cancelled" && <QuietStatus>
      Остановлено{session.diff_stat.total_changed > 0 && " · частичные изменения сохранены"}
    </QuietStatus>}
    {!busy && latest?.status === "failed" && <ErrorNotice title="Не удалось закончить работу"
      detail={describeCode(latest.error_code) ?? latest.error_message ?? undefined} />}
    <CodingChecks api={api} session={session} context={context} live={busy ? progress : undefined} />

    <div className="coding-actions coding-delivery">
      {ready && hasFiles && <a className="button button--small button--soft" download
        href={api.projectZipUrl(id, session.workspace_tree_hash)} aria-label="Скачать проект в ZIP">
        <Download size={16}/>Проект ZIP
      </a>}
      <SpecificationZip context={context}/>
      {ready && hasFiles && <button className="text-link" type="button" onClick={() => {
        clearGeneratedFileFocus();
        context.openView("files");
      }}>Файлы</button>}
      {ready && changed && <button type="button" className="button button--small button--ghost" aria-expanded={showPr}
        onClick={() => setShowPr(v => !v)}>{session.pr_url ? "Обновить PR/MR" : "Создать PR/MR"}</button>}
      {session.pr_url && !showPr && <a className="text-link" href={session.pr_url} target="_blank" rel="noreferrer">Открыть PR/MR ↗</a>}
    </div>
    {!showPr && session.branch && !session.pr_url && <p className="muted">
      Изменения отправлены в ветку <code>{session.branch}</code> · PR/MR не создан
    </p>}
    {showPr && ready && <PublishPr api={api} session={session} onUpdate={onUpdate} baseBranch={baseBranch}/>}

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
