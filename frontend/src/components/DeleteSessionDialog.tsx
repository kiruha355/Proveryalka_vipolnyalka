import { useCallback, useEffect, useRef, useState } from "react";
import { ErrorNotice } from "./Notice";
import { ProjectZip } from "./ProjectZip";
import type { CodingApi, CodingSessionView } from "../api/coding";

interface Props {
  title: string;
  sessionId?: string;
  coding?: CodingApi;
  onDelete(): Promise<void>;
  onDeleted(): void;
  onDismiss(): void;
}

export function DeleteSessionDialog({ title, sessionId, coding, onDelete, onDeleted, onDismiss }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [projects, setProjects] = useState<CodingSessionView[]>([]);
  const [projectError, setProjectError] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const request = useRef<AbortController | null>(null);
  const loadProjects = useCallback(async () => {
    if (!coding || !sessionId) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    try {
      const rows = await coding.listSessions(sessionId, controller.signal);
      if (controller.signal.aborted) return;
      setProjects(rows);
      setProjectError(false);
      return rows;
    } catch {
      if (!controller.signal.aborted) setProjectError(true);
    }
  }, [coding, sessionId]);
  useEffect(() => {
    void loadProjects();
    return () => request.current?.abort();
  }, [loadProjects]);

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);

  async function confirmDelete() {
    setBusy(true);
    setError(null);
    try {
      await onDelete();
    } catch (error) {
      setError(error);
      setBusy(false);
      return;
    }
    dialog.current?.close();
    onDeleted();
  }

  return (
    <dialog ref={dialog} className="dialog delete-chat-dialog"
      aria-labelledby="delete-chat-title" aria-describedby="delete-chat-description"
      onCancel={(event) => { if (busy) event.preventDefault(); }}
      onClose={(event) => { if (!event.currentTarget.open) onDismiss(); }}>
      <header className="dialog__header"><h2 id="delete-chat-title">Удалить чат?</h2></header>
      <p id="delete-chat-description">Чат «{title}», его история, модели, результаты проверок и локальные копии кода будут удалены без возможности восстановления.</p>
      {projectError && <p className="warn-text">Список локальных проектов загрузить не удалось.</p>}
      {coding && projects.length > 0 && <div className="project-backups">
        <strong>Скачать код перед удалением</strong>
        {projects.map((s, i) => {
          const number = projects.slice(i).filter(p => p.model_ref.version_id === s.model_ref.version_id).length;
          const label = `Сессия ${number} · версия ${s.model_ref.version_number} · ${s.target_stack}`;
          if (s.status !== "ready" || s.workspace_file_count === 0)
            return <span key={s.coding_session_id}>{label} · {s.workspace_file_count === 0 ? "нет файлов" : "архив пока недоступен"}</span>;
          return <ProjectZip key={s.coding_session_id} api={coding} session={s} backupLabel={label + " · ZIP"}
            disabled={busy || downloading} onBusy={setDownloading}
            refresh={async () => (await loadProjects())?.find(row => row.coding_session_id === s.coding_session_id)} />;
        })}
      </div>}
      {(projectError || projects.some(s => s.status !== "ready")) && <button className="text-link" type="button"
        disabled={busy || downloading} onClick={() => void loadProjects()}>Обновить список проектов</button>}
      {error !== null && <ErrorNotice error={error} title="Не удалось удалить чат" />}
      <footer className="dialog__footer">
        <button type="button" className="button" autoFocus disabled={busy} onClick={() => dialog.current?.close()}>Отмена</button>
        <button type="button" className="button button--danger" disabled={busy || downloading} onClick={() => void confirmDelete()}>
          {busy ? "Удаление…" : "Удалить"}
        </button>
      </footer>
    </dialog>
  );
}
