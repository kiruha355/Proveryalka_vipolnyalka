import { useEffect, useRef, useState } from "react";
import { ErrorNotice } from "./Notice";

interface Props {
  title: string;
  onDelete(): Promise<void>;
  onDeleted(): void;
  onDismiss(): void;
}

export function DeleteSessionDialog({ title, onDelete, onDeleted, onDismiss }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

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
      <p id="delete-chat-description">Чат «{title}», его история, модели и результаты проверок будут удалены без возможности восстановления.</p>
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
