import { useEffect, useRef, useState } from "react";
import { ErrorNotice } from "./Notice";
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
  useEffect(() => {
    if (!coding || !sessionId) return;
    const controller = new AbortController();
    coding.listSessions(sessionId, controller.signal).then(result => {
      if (!controller.signal.aborted) setProjects(result);
    }, () => { if (!controller.signal.aborted) setProjectError(true); });
    return () => controller.abort();
  }, [coding, sessionId]);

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
          return <a className="text-link" key={s.coding_session_id}
            href={coding.projectZipUrl(s.coding_session_id, s.workspace_tree_hash)} download>{label} · ZIP</a>;
        })}
      </div>}
      {error !== null && <ErrorNotice error={error} title="Не удалось удалить чат" />}
      <footer className="dialog__footer">
        <button type="button" className="button" autoFocus disabled={busy} onClick={() => dialog.current?.close()}>Отмена</button>
        <button type="button" className="button button--danger" disabled={busy} onClick={() => void confirmDelete()}>
          {busy ? "Удаление…" : "Удалить"}
        </button>
      </footer>
    </dialog>
  );
}
