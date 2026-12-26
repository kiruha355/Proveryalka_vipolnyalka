import { useEffect, useRef, useState } from "react";
import type { CodingApi, CodingSessionView } from "../api/coding";
import { ApiError } from "../api/errors";
import { Download } from "./icons";
import { ErrorNotice } from "./Notice";

interface Props {
  api: CodingApi;
  session: CodingSessionView;
  refresh(): Promise<CodingSessionView | undefined>;
  backupLabel?: string;
  disabled?: boolean;
  onBusy?: (active: boolean) => void;
}

export function ProjectZip({ api, session, refresh, backupLabel, disabled, onBusy }: Props) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const request = useRef<AbortController | null>(null);
  const notice = useRef<HTMLDivElement>(null);
  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    if (backupLabel && error) notice.current?.scrollIntoView({ block: "nearest" });
  }, [backupLabel, error]);

  async function download() {
    if (disabled || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    onBusy?.(true);
    setError(null);
    try {
      await api.downloadProjectZip(session.coding_session_id, session.workspace_tree_hash, controller.signal);
    } catch (err) {
      if (controller.signal.aborted) return;
      if (err instanceof ApiError && (err.code === "WORKSPACE_CHANGED" || err.code === "CODING_TURN_BUSY")) {
        const fresh = await refresh();
        if (!fresh || controller.signal.aborted) return;
        if (err.code === "WORKSPACE_CHANGED" && fresh.workspace_tree_hash !== session.workspace_tree_hash) {
          setError(new Error(backupLabel ? "Проект изменился. Повторите скачивание перед удалением чата."
            : "Проект изменился. Проверьте обновлённый список файлов и повторите скачивание."));
          return;
        }
      }
      setError(err);
    } finally {
      request.current = null;
      setBusy(false);
      onBusy?.(false);
    }
  }

  return <>
    <a className={backupLabel ? "text-link" : "button button--small button--soft"} download aria-disabled={busy || disabled}
      href={api.projectZipUrl(session.coding_session_id, session.workspace_tree_hash)}
      aria-label={backupLabel ?? "Скачать проект в ZIP"}
      onClick={event => { event.preventDefault(); void download(); }}>
      {!backupLabel && <Download size={16}/>}{busy ? "Скачивание…" : backupLabel ?? "Проект ZIP"}
    </a>
    {error != null && <div ref={notice}><ErrorNotice error={error} title="Архив не скачан" action={
      <button type="button" className="text-link" disabled={disabled || busy} onClick={() => void download()}>Повторить скачивание</button>
    }/></div>}
  </>;
}
