import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { AgentFiles, AgentFilesApi, AgentProject, VersionRef } from "../contract";
import { allFolderPaths, buildFileTree } from "../tree";
import { CodeViewer } from "./CodeViewer";
import { FileTree } from "./FileTree";
import { ProjectSourcePane } from "./ProjectSourcePane";

const STACK: Record<string, string> = { node: "Node.js", python: "Python", go: "Go", java: "Java", rust: "Rust" };
const forms = new Intl.PluralRules("ru-RU");

function errorCode(error: unknown) {
  return error && typeof error === "object" && "code" in error ? error.code : null;
}

function sessionLabel(project: AgentProject, number: number) {
  const count = project.total_changed;
  const form = forms.select(count);
  const files = form === "one" ? "файл" : form === "few" ? "файла" : "файлов";
  const changes = count ? `${count} ${files} с правками` : "Без правок";
  return `Сессия ${number} · ${STACK[project.sandbox_profile] ?? project.target_stack} · ${changes}`;
}

export function useAgentProjects(api: AgentFilesApi | undefined, sessionId: string | null, version: VersionRef, pauseWhenEmpty: boolean) {
  const [list, setList] = useState<AgentProject[] | null>(null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const polling = useRef(false);
  const hidden = pauseWhenEmpty && list?.length === 0;
  const retry = useCallback(() => { setError(false); setAttempt(i => i + 1); }, []);
  const markBusy = useCallback((id: string) => {
    polling.current = true;
    setList(rows => rows?.map(p => p.coding_session_id === id ? { ...p, status: "busy" } : p) ?? null);
    retry();
  }, [retry]);
  useEffect(() => {
    if (!api || !sessionId) {
      polling.current = false;
      setList(null);
      setError(false);
      return;
    }
    if (hidden) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    let loading = false;
    const load = async () => {
      if (document.hidden || loading) return;
      loading = true;
      clearTimeout(timer);
      try {
        const rows = await api.listProjects(sessionId, signal);
        if (signal.aborted) return;
        const matching = rows.filter(p => p.model_id === version.model_id && p.version_number === version.number);
        setList(matching);
        setError(false);
        // Только сводки, пока код меняется. Файлы запрашиваем один раз после завершения.
        polling.current = matching.some(p => p.status !== "ready");
      } catch {
        if (!signal.aborted) setError(true);
      } finally {
        loading = false;
        if (polling.current && !signal.aborted && !document.hidden) timer = setTimeout(load, 2500);
      }
    };
    void load();
    window.addEventListener("focus", load);
    document.addEventListener("visibilitychange", load);
    return () => {
      controller.abort();
      clearTimeout(timer);
      window.removeEventListener("focus", load);
      document.removeEventListener("visibilitychange", load);
    };
  }, [api, sessionId, version.model_id, version.number, attempt, hidden]);
  return { list, error, retry, markBusy };
}

export function AgentProjectFiles({ api, state, selectedId, onSelect, onOpen }: {
  api: AgentFilesApi;
  state: ReturnType<typeof useAgentProjects>;
  selectedId?: string;
  onSelect?: (id: string) => void;
  onOpen?: () => void;
}) {
  const { list, error, retry } = state;
  const failure = error && <p role="alert">Не удалось загрузить список проектов. <button className="pv-link-button" onClick={retry}>Повторить</button></p>;
  if (failure && !list) return failure;
  if (!list) return <p role="status">Загрузка проектов…</p>;
  const selected = selectedId ? list.find(p => p.coding_session_id === selectedId) : list[0];
  if (!list.length && !selectedId) return (
    <div className="pv-agent-empty">
      {failure}
      <strong>Проект агента</strong>
      <p>Поручите агенту изменить репозиторий или создать проект с нуля. Здесь появятся его файлы.</p>
      <button type="button" className="pv-button pv-button--primary" onClick={onOpen}>Перейти к кодинг-агенту</button>
    </div>
  );
  return <>
    {failure}
    <div className="pv-files__bar pv-agent-bar">
      {list.length > 0 && (
        <select aria-label="Сессия кодинг-агента" value={selected?.coding_session_id ?? ""}
          onChange={e => onSelect?.(e.target.value)}>
          {!selected && <option disabled value="">Выберите сессию</option>}
          {list.map((p, i) => <option key={p.coding_session_id} value={p.coding_session_id}>{sessionLabel(p, list.length - i)}</option>)}
        </select>
      )}
      <button type="button" className="pv-link-button" onClick={() => {
        if (selected && !selectedId) onSelect?.(selected.coding_session_id);
        onOpen?.();
      }}>К агенту</button>
    </div>
    {!selected ? <p role="alert">Выбранная сессия недоступна для этой версии модели.</p>
      : selected.status !== "ready" ? <p role="status">Агент работает. Файлы обновятся автоматически.</p>
        : <AgentTree key={selected.coding_session_id} api={api} id={selected.coding_session_id} markBusy={state.markBusy} />}
  </>;
}

const ZIP_NOTICE = {
  changed: "Проект изменился. Обновите список файлов перед скачиванием.",
  updated: "Проект изменился. Проверьте обновлённый список файлов и повторите скачивание.",
  unreadable: "Не удалось прочитать все файлы проекта. Архив не скачан.",
  failed: "Не удалось скачать проект. Повторите скачивание.",
};

function AgentTree({ api, id, markBusy }: { api: AgentFilesApi; id: string; markBusy(id: string): void }) {
  const [index, setIndex] = useState<AgentFiles | null>(null);
  const [error, setError] = useState(false);
  const [notice, setNotice] = useState<keyof typeof ZIP_NOTICE | null>(null);
  const [attempt, setAttempt] = useState(0);
  const refresh = () => { setError(false); setAttempt(i => i + 1); };
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let loading = false;
    const load = async () => {
      if (document.hidden || loading) return;
      loading = true;
      try {
        const files = await api.listFiles(id, signal);
        if (signal.aborted) return;
        setIndex(previous => previous?.workspace_tree_hash === files.workspace_tree_hash ? previous : files);
        setNotice(previous => previous === "changed" ? "updated" : null);
        setError(false);
      } catch (error) {
        if (signal.aborted) return;
        if (errorCode(error) === "CODING_TURN_BUSY") markBusy(id);
        else setError(true);
      } finally {
        loading = false;
      }
    };
    void load();
    window.addEventListener("focus", load);
    document.addEventListener("visibilitychange", load);
    return () => {
      controller.abort();
      window.removeEventListener("focus", load);
      document.removeEventListener("visibilitychange", load);
    };
  }, [api, id, attempt, markBusy]);
  const failure = error && <p role="alert">Не удалось получить файлы проекта. <button className="pv-link-button" onClick={refresh}>Повторить</button></p>;
  if (failure && !index) return failure;
  if (!index) return <p role="status">Загрузка файлов…</p>;
  if (!index.files.length) return failure || <p>В этой сессии пока нет файлов. Отправьте задачу агенту.</p>;

  return <>
    {failure}
    {notice && <p role="alert">{ZIP_NOTICE[notice]}</p>}
    <WorkspaceFiles key={index.workspace_tree_hash} api={api} id={id} index={index} refresh={refresh}
      markBusy={markBusy} setNotice={setNotice} />
  </>;
}

function WorkspaceFiles({ api, id, index, refresh, markBusy, setNotice }: {
  api: AgentFilesApi;
  id: string;
  index: AgentFiles;
  refresh: () => void;
  markBusy(id: string): void;
  setNotice: (notice: keyof typeof ZIP_NOTICE | null) => void;
}) {
  const entries = useMemo(() => index.files.map(file => ({
    ...file, role: "source" as const, media_type: "text/plain", requirement_ids: [], elements: [], explanation: "",
  })), [index]);
  const tree = useMemo(() => buildFileTree(entries), [entries]);
  const [expanded, setExpanded] = useState(() => new Set(allFolderPaths(tree)));
  const [path, setPath] = useState(() => (
    index.files.find(f => f.change === "updated") ??
    index.files.find(f => f.change && !f.path.includes("conformance_driver")) ??
    index.files[0]!
  ).path);
  const [view, setView] = useState<"files" | "code">("files");
  const codeButton = useRef<HTMLButtonElement>(null);
  const [file, setFile] = useState<{ path: string; text?: string | null; error?: string } | null>(null);
  const request = useRef<AbortController | null>(null);
  const [downloading, setDownloading] = useState(false);
  useEffect(() => () => request.current?.abort(), []);
  async function download() {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setDownloading(true);
    setNotice(null);
    try {
      await api.downloadProjectZip(id, index.workspace_tree_hash, controller.signal);
    } catch (error) {
      if (controller.signal.aborted) return;
      const code = errorCode(error);
      if (code === "CODING_TURN_BUSY") markBusy(id);
      else if (code === "WORKSPACE_CHANGED") {
        setNotice("changed");
        refresh();
      } else setNotice(code === "WORKSPACE_UNREADABLE" ? "unreadable" : "failed");
    } finally {
      request.current = null;
      setDownloading(false);
    }
  }
  const entry = entries.find(f => f.path === path)!;
  const change = entry.change;
  const changes = useMemo(() => new Map(index.files.filter(f => f.change).map(f =>
    [f.path, f.change === "created" ? "Создан" : "Изменён"])), [index]);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    api.getFile(id, path, signal).then(
      value => {
        if (signal.aborted) return;
        setFile(value.path === path && value.sha256 === entry.sha256
          ? { path, text: value.content }
          : { path, error: "Файл изменился после открытия проекта." });
      },
      () => { if (!signal.aborted) setFile({ path, error: "Не удалось открыть файл." }); },
    );
    return () => controller.abort();
  }, [api, id, path, entry.sha256]);

  return <>
    <div className="pv-files__bar pv-agent-stats">
      <span>Файлов {entries.length} · с правками {changes.size}</span>
      <a className="pv-button" href={api.projectZipUrl(id, index.workspace_tree_hash)} download aria-disabled={downloading}
        onClick={event => { event.preventDefault(); void download(); }}>{downloading ? "Скачивание…" : "Скачать проект ZIP"}</a>
    </div>
    <div className="pv-files__content pv-agent-source">
      <ProjectSourcePane view={view} onViewChange={setView} hasFile codeButtonRef={codeButton}>
        {[
          <FileTree key="tree" root={tree} rootLabel="Проект" selectedPath={path} expanded={expanded} changes={changes}
            onOpen={next => { setPath(next); setView("code"); codeButton.current?.focus(); }}
            onToggle={(p, open) => setExpanded(current => {
              const next = new Set(current);
              if (open ?? !next.has(p)) next.add(p);
              else next.delete(p);
              return next;
            })} />,
          <div key="code" className="pv-viewer">
            <header className="pv-viewer__head">
              <strong>{entry.path}</strong>
              {change && <span>{changes.get(path)}</span>}
            </header>
            {file?.path !== path ? <p role="status">Загрузка файла…</p>
              : file.error ? <p role="alert">{file.error} <button type="button" className="pv-link-button" onClick={refresh}>Обновить проект</button></p>
                : file.text == null ? <p>Двоичный файл доступен в архиве.</p>
                  : <CodeViewer key={path} entry={entry} text={file.text} highlight={null} onHighlight={() => undefined} />}
          </div>,
        ]}
      </ProjectSourcePane>
    </div>
  </>;
}
