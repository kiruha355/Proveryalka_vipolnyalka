import { useState, useSyncExternalStore } from "react";
import type { ProveryalkaApi } from "../../api/api";
import type { CodingApi, CodingSessionView } from "../../api/coding";
import { Close, Paperclip, Picture, Stop } from "../icons";
import { imageFileError, isImageFile } from "../images/imageFile";
import { Composer } from "./Composer";
import "./coding-composer.css";

interface Props {
  api: ProveryalkaApi;
  session: CodingSessionView;
  number: number;
  openProject(): void;
  onSend(body: Parameters<CodingApi["startTurn"]>[1]): Promise<boolean>;
  busy: boolean;
  onStop?: () => void;
}

interface Draft { text: string; files: File[] }
const MAX_FILES = 8;
const empty: Draft = { text: "", files: [] };

// Keep unsent files in this window only, scoped to the current account and implementation.
const drafts = new WeakMap<ProveryalkaApi, Map<string, Draft>>();
const listeners = new Set<() => void>();
function subscribe(notify: () => void) {
  listeners.add(notify);
  return () => { listeners.delete(notify); };
}

export function CodingComposer({ api, session, number, openProject, busy, onStop, onSend }: Props) {
  const [notice, setNotice] = useState("");
  const [retry, setRetry] = useState(false);
  const id = session.coding_session_id;
  const current = () => drafts.get(api)?.get(id) ?? empty;
  const draft = useSyncExternalStore(subscribe, current);
  const project = session.remote_url?.replace(/\/$/, "").split("/").pop()?.replace(/\.git$/, "");
  const target = [project || session.target_stack, session.base_commit_sha?.slice(0, 7),
    `Модель v${session.model_ref.version_number}`].filter(Boolean).join(" · ");
  const tooLong = draft.text.trim().length > 20_000;

  function save(next: Draft) {
    let values = drafts.get(api);
    if (!values) {
      values = new Map();
      drafts.set(api, values);
    }
    values.set(id, next);
    setRetry(false);
    if (next.files !== draft.files) setNotice("");
    listeners.forEach(update => update());
  }

  function attach(files: File[]) {
    if (busy) return;
    if (draft.files.length + files.length > MAX_FILES) {
      setNotice(`За раз можно отправить до ${MAX_FILES} файлов. Новые файлы не добавлены.`);
      return;
    }
    for (const file of files) {
      const error = isImageFile(file) || file.type.startsWith("image/") ? imageFileError(file)
        : file.size === 0 ? "Файл пуст." : null;
      if (error) {
        setNotice(`${file.name} · ${error} Новые файлы не добавлены.`);
        return;
      }
    }
    save({ ...draft, files: [...draft.files, ...files] });
  }

  async function submit() {
    const message = draft.text.trim();
    if (busy || !message || notice || tooLong) return;
    setRetry(false);
    const sent = await onSend({ message, ...(draft.files.length ? { files: draft.files } : {}) });
    // A user may already be drafting the next message during upload.
    const next = current();
    if (!sent) setRetry(next === draft);
    else if (next === draft) save(empty);
    else if (draft.files.length && next.files === draft.files) save({ text: next.text, files: [] });
  }

  return (
    <div className="coding-composer">
      <div className="coding-composer__target">
        <button type="button" className="text-link" onClick={openProject} title="Открыть проект и проверки">Сессия {number}</button>
        <span title={target}>{project || session.target_stack}</span>
        <small>{session.base_commit_sha && session.base_commit_sha.slice(0, 7) + " · "}v{session.model_ref.version_number}</small>
      </div>
      {draft.files.length > 0 && <div className="coding-composer__files" aria-label="Вложения к задаче">
        {draft.files.map((file, i) => <span className="coding-composer__file" key={i}>
          {isImageFile(file) ? <Picture size={16} /> : <Paperclip size={16} />}
          <span title={file.name}>{file.name}</span>
          <button type="button" disabled={busy} aria-label={`Убрать ${file.name}`}
            onClick={() => save({ ...draft, files: draft.files.filter((_, n) => n !== i) })}><Close size={14} /></button>
        </span>)}
      </div>}
      <Composer value={draft.text} onChange={text => save({ ...draft, text })} onSubmit={submit}
        label="Задача для агента" sendLabel="Отправить кодинг-агенту" placeholder={session.turns.length ? "Что изменить в проекте?" : "Опишите задачу кодинг-агенту…"} busy={busy}
        blockedReason={notice || (tooLong ? "Сократите задачу до 20 000 символов." : null)}
        attach={{ busy, onFile: file => attach([file]), onFiles: attach }}
        attachImage={async file => attach([file])}
        tools={busy && onStop && <button type="button" className="send-button coding-composer__stop"
          title="Остановить" aria-label="Остановить" onClick={onStop}><Stop /></button>}
        footer={notice ? <button type="button" className="text-link" onClick={() => setNotice("")}>Закрыть</button>
          : retry && !busy ? <button type="button" className="text-link" onClick={submit}>Повторить отправку</button>
          : busy && !onStop && draft.files.length ? <span className="quiet" role="status">Загружаем вложения…</span> : null}
      />
    </div>
  );
}
