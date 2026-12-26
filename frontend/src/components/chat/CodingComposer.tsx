import { useState, useSyncExternalStore } from "react";
import { newKey, type ProveryalkaApi } from "../../api/api";
import type { CodingApi, CodingSessionView } from "../../api/coding";
import { ApiError, describeError } from "../../api/errors";
import { Close, Paperclip, Picture, Stop } from "../icons";
import { imageFileError, isImageFile } from "../images/imageFile";
import { ErrorNotice, QuietStatus } from "../Notice";
import { Composer } from "./Composer";
import "./coding-composer.css";

interface Props {
  api: ProveryalkaApi;
  session: CodingSessionView;
  number: number;
  openProject(): void;
  onSend(body: Parameters<CodingApi["startTurn"]>[1], key: string): Promise<boolean>;
  busy: boolean;
  onStop?: () => void;
}

interface Draft {
  text: string;
  files: File[];
  attempt?: { key: string; message: string; reattaching?: boolean };
  missingFiles?: boolean;
  unsaved?: boolean;
}
const MAX_FILES = 8;
const empty: Draft = { text: "", files: [] };

// Reloads restore the text within this tab. The files themselves only live in memory.
function restoreDraft(key: string): Draft {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return empty;
    const value = JSON.parse(raw);
    if (typeof value?.text === "string") return {
      text: value.text, files: [], missingFiles: !!value.hadFiles,
      attempt: typeof value.requestKey === "string"
        ? { key: value.requestKey, message: value.text.trim(), reattaching: !!value.hadFiles } : undefined,
    };
  } catch {
    // Private storage may be unavailable.
  }
  return empty;
}

const drafts = new WeakMap<ProveryalkaApi, Map<string, Draft>>();
const listeners = new Set<() => void>();
function subscribe(notify: () => void) {
  listeners.add(notify);
  return () => { listeners.delete(notify); };
}

export function CodingComposer({ api, session, number, openProject, busy, onStop, onSend }: Props) {
  const [notice, setNotice] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [previousError, setPreviousError] = useState<unknown>(null);
  const id = session.coding_session_id;
  const key = "proveryalka:coding:" + JSON.stringify([api.id, api.ownerId, id]);
  const [restored] = useState(() => restoreDraft(key));
  const current = () => drafts.get(api)?.get(id) ?? restored;
  const draft = useSyncExternalStore(subscribe, current);
  const project = session.remote_url?.replace(/\/$/, "").split("/").pop()?.replace(/\.git$/, "");
  const target = [project || session.target_stack, session.base_commit_sha?.slice(0, 7),
    `Модель v${session.model_ref.version_number}`].filter(Boolean).join(" · ");
  const tooLong = draft.text.trim().length > 20_000;
  const conflict = error instanceof ApiError && error.code === "IDEMPOTENCY_CONFLICT";

  function save(next: Draft) {
    let values = drafts.get(api);
    if (!values) {
      values = new Map();
      drafts.set(api, values);
    }
    const hadFiles = Boolean(next.files.length || next.missingFiles);
    const hasDraft = !!next.text || hadFiles;
    let unsaved = false;
    try {
      const requestKey = next.attempt?.message === next.text.trim() ? next.attempt.key : undefined;
      if (hasDraft) sessionStorage.setItem(key, JSON.stringify({ text: next.text, hadFiles, requestKey }));
      else sessionStorage.removeItem(key);
    } catch {
      unsaved = true;
    }
    values.set(id, hasDraft ? { ...next, unsaved } : empty);
    setError(null);
    if (next.files !== draft.files) setNotice("");
    listeners.forEach(update => update());
  }

  function updateFiles(files: File[]) {
    const attempt = draft.attempt?.reattaching ? draft.attempt : undefined;
    save({ text: draft.text, files, attempt, missingFiles: !!attempt && !files.length });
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
    updateFiles([...draft.files, ...files]);
  }

  async function submit(asNew = false) {
    const message = draft.text.trim();
    if (busy || !message || notice || draft.missingFiles || tooLong || (conflict && !asNew)) return;
    const attempt = !asNew && draft.attempt?.message === message ? draft.attempt : { message, key: newKey() };
    setPreviousError(null);
    save({ ...draft, attempt });
    try {
      const sent = await onSend({ message, ...(draft.files.length ? { files: draft.files } : {}) }, attempt.key);
      // A user may already be drafting the next message during upload.
      const next = current();
      if (sent && next.attempt === attempt) save(next.text.trim() === message ? empty : { text: next.text, files: [] });
    } catch (err) {
      const next = current();
      if (next.attempt === attempt && next.text.trim() === message) setError(err);
      else if (!next.attempt || next.attempt === attempt) {
        if (next.files === draft.files && next.files.length) save({ text: next.text, files: [] });
        setPreviousError(err);
      }
    }
  }

  const issue = error instanceof ApiError && error.retryable && !error.code
    ? <QuietStatus>Не удалось подтвердить отправку задачи. Повторите отправку без изменений.</QuietStatus>
    : error instanceof ApiError && error.code === "CODING_TURN_BUSY"
      ? <QuietStatus>{describeError(error)} Задача осталась в черновике.</QuietStatus>
      : error != null && !conflict && <ErrorNotice error={error} title="Не удалось отправить задачу" />;

  return (
    <div className="coding-composer">
      {previousError instanceof ApiError && previousError.retryable && !previousError.code
        ? <QuietStatus>Не удалось подтвердить отправку предыдущей задачи. Проверьте историю перед повтором.</QuietStatus>
        : previousError != null && <ErrorNotice error={previousError} title="Не удалось отправить предыдущую задачу" />}
      {issue}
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
            onClick={() => updateFiles(draft.files.filter((_, n) => n !== i))}><Close size={14} /></button>
        </span>)}
      </div>}
      {draft.files.length > 0 && <span className="quiet">После перезагрузки файлы нужно будет приложить заново.</span>}
      {draft.unsaved && <span className="quiet" role="alert">Браузер не сохранил черновик. Скопируйте текст перед перезагрузкой.</span>}
      <Composer value={draft.text} onChange={text => save({ ...draft, text })} onSubmit={submit}
        label="Задача для агента" sendLabel="Отправить кодинг-агенту" placeholder={session.turns.length ? "Что изменить в проекте?" : "Опишите задачу кодинг-агенту…"} busy={busy}
        blockedReason={notice || (conflict ? "Задача уже отправлена с другими данными. Для повтора приложите исходные файлы в прежнем порядке."
          : draft.missingFiles ? "Приложите файлы заново после перезагрузки в прежнем порядке."
          : tooLong ? "Сократите задачу до 20 000 символов." : null)}
        attach={{ busy, onFile: file => attach([file]), onFiles: attach }}
        attachImage={async file => attach([file])}
        tools={busy && onStop && <button type="button" className="send-button coding-composer__stop"
          title="Остановить" aria-label="Остановить" onClick={onStop}><Stop /></button>}
        footer={notice ? <button type="button" className="text-link" onClick={() => setNotice("")}>Закрыть</button>
          : draft.missingFiles ? <button type="button" className="text-link" onClick={() => save({ text: draft.text, files: [] })}>Продолжить без вложений</button>
          : error != null && !busy ? <button type="button" className="text-link" onClick={() => void submit(conflict)}>
            {conflict ? "Отправить как новую задачу" : "Повторить отправку"}</button>
          : busy && !onStop && draft.files.length ? <span className="quiet" role="status">Загружаем вложения…</span> : null}
      />
    </div>
  );
}
