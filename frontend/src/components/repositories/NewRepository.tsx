import { useEffect, useRef, useState } from "react";
import type { GitConnectionsApi, RepositoryApi, RepositoryImport as ImportBody } from "../../api/repositories";
import type { Session } from "../../api/types";
import { RepositoryDialog } from "./RepositoryDialog";
import { RepositoryImport } from "./RepositoryImport";
import { Branch } from "../icons";

export function NewRepository({ repositories, connections, disabled, onImported }: {
  repositories: RepositoryApi;
  connections?: GitConnectionsApi;
  disabled: boolean;
  onImported(session: Session, snapshotId: string): void;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const lifetime = useRef(new AbortController());
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, []);

  async function submit(body: ImportBody, key: string) {
    const signal = lifetime.current.signal;
    const { session, snapshot } = await repositories.createSession(body, key, signal);
    if (!signal.aborted) onImported(session, snapshot.id);
  }

  return <>
    <button type="button" className="button button--ghost project-button" disabled={disabled} onClick={() => setOpen(true)}
      aria-label="Подключить репозиторий" title="Подключить репозиторий">
      <Branch size={18} />Подключить репозиторий
    </button>
    {open && <RepositoryDialog title="Подключить репозиторий" onClose={() => setOpen(false)} busy={busy}>
      <RepositoryImport branches={repositories.branches} connections={connections} submit={submit} onBusy={setBusy} />
    </RepositoryDialog>}
  </>;
}
