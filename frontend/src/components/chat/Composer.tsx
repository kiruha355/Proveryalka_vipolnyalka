import { forwardRef, useId, useImperativeHandle, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { newKey } from "../../api/api";
import { ApiError, describeError, requiresSignIn } from "../../api/errors";
import { IMAGE_ACCEPT, imageFileError, isImageFile } from "../images/imageFile";
import { Close, Paperclip, Picture, Send } from "../icons";

export interface ComposerHandle {
  focus(): void;
  prefill(text: string): void;
}

interface Props {
  value: string;
  onChange(value: string): void;
  onSubmit(): void;
  placeholder: string;
  label: string;
  sendLabel?: string;
  /** Why sending is unavailable; shown under the field. */
  blockedReason?: string | null;
  busy?: boolean;
  canSendEmpty?: boolean;
  reply?: { text: string; onClear(): void } | null;
  attach?: { onFile(file: File): void; onFiles?(files: File[]): void; busy: boolean } | null;
  attachImage?: (file: File, key: string) => Promise<void>;
  tools?: ReactNode;
  footer?: ReactNode;
}

export const Composer = forwardRef<ComposerHandle, Props>(function Composer(props, ref) {
  const { value, onChange, onSubmit, blockedReason, busy = false, reply, attach } = props;
  const area = useRef<HTMLTextAreaElement>(null);
  const reasonId = useId();
  const file = useRef<HTMLInputElement>(null);
  const image = useRef<HTMLInputElement>(null);
  const uploading = useRef(false);
  const [dragging, setDragging] = useState(false);
  const [imageBusy, setImageBusy] = useState(false);
  const [imageError, setImageError] = useState<{ text: string; retry?: { file: File; key: string } } | null>(null);

  const uploadImage = async (chosen: File, key: string) => {
    if (!props.attachImage || uploading.current) return;
    const invalid = imageFileError(chosen);
    if (invalid) { setImageError({ text: invalid }); return; }
    uploading.current = true;
    setImageError(null);
    setImageBusy(true);
    try {
      await props.attachImage(chosen, key);
    } catch (error) {
      const canRetry = error instanceof ApiError && (error.retryable || requiresSignIn(error));
      setImageError({ text: describeError(error), retry: canRetry ? { file: chosen, key } : undefined });
    } finally {
      uploading.current = false;
      setImageBusy(false);
    }
  };
  /** One entry point for the button, drop and paste: pictures go to image analysis, everything else to text extraction. */
  const attachFile = (chosen: File) => {
    if (busy || imageBusy || attach?.busy) return;
    if (props.attachImage && isImageFile(chosen)) void uploadImage(chosen, newKey());
    else attach?.onFile(chosen);
  };
  const canAttach = Boolean(attach || props.attachImage);
  useImperativeHandle(ref, () => ({
    focus: () => area.current?.focus(),
    prefill: (text) => {
      onChange(value.trim() ? `${value}\n\n${text}` : text);
      area.current?.focus();
    },
  }), [value, onChange]);

  // Grow with the text up to a limit; the composer stays pinned to the bottom.
  useLayoutEffect(() => {
    const el = area.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, Math.round(window.innerHeight * 0.4))}px`;
  }, [value]);

  const canSend = !blockedReason && !busy && !imageBusy && !attach?.busy && (value.trim().length > 0 || Boolean(props.canSendEmpty));
  const [fileHint, setFileHint] = useState("");
  function chooseFiles(files: FileList, imagesOnly = false) {
    if (busy || attach?.busy || imageBusy) return;
    if (imagesOnly) {
      for (const file of Array.from(files)) {
        const invalid = imageFileError(file);
        if (invalid) { setImageError({ text: invalid }); return; }
      }
      setImageError(null);
    }
    if (attach?.onFiles) {
      attach.onFiles(Array.from(files));
      return;
    }
    if (files.length !== 1) {
      setFileHint("Выберите один файл или одно изображение. Ничего не прикреплено.");
      return;
    }
    setFileHint("");
    if (files[0]) attachFile(files[0]);
  }
  const submit = () => {
    if (canSend) onSubmit();
  };

  return (
    <div className="composer">
      {reply && (
        <div className="composer__reply">
          <div className="composer__reply-content">
            <span className="composer__reply-label">Ответ на вопрос</span>
            <p className="composer__reply-text">{reply.text}</p>
          </div>
          <button type="button" className="icon-button icon-button--small" onClick={reply.onClear} aria-label="Отвязать ответ от вопроса">
            <Close size={14} />
          </button>
        </div>
      )}
      <div className={`composer__box${busy ? " composer__box--busy" : ""}${dragging ? " composer__box--drop" : ""}`}
        onDragOver={(event) => {
          if (!canAttach || !event.dataTransfer.types.includes("Files")) return;
          event.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          setDragging(false);
          const dropped = event.dataTransfer.files[0];
          if (!canAttach || !dropped) return;
          event.preventDefault();
          chooseFiles(event.dataTransfer.files);
        }}>
        <textarea
          ref={area}
          className="composer__input"
          rows={1}
          value={value}
          aria-label={props.label}
          placeholder={props.placeholder}
          onChange={(e) => onChange(e.target.value)}
          onPaste={(e) => {
            const pasted = e.clipboardData.files[0];
            // Office puts a picture of the copied text next to the text itself.
            if (!canAttach || !pasted || e.clipboardData.types.includes("text/plain")) return;
            e.preventDefault();
            chooseFiles(e.clipboardData.files);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              submit();
            }
          }}
          aria-describedby={blockedReason ? reasonId : undefined}
        />
        <div className="composer__tools">
          {attach && (
            <>
              <button type="button" className="icon-button" onClick={() => file.current?.click()} disabled={busy || attach.busy || imageBusy}
                aria-label="Приложить файл" title="Приложить файл">
                <Paperclip />
              </button>
              <input ref={file} type="file" multiple={Boolean(attach?.onFiles)} hidden
                onChange={(e) => {
                  if (e.target.files?.length) chooseFiles(e.target.files);
                  e.target.value = "";
                }} />
            </>
          )}
          {props.attachImage && (
            <>
              <button type="button" className="icon-button" disabled={busy || imageBusy || attach?.busy} onClick={() => image.current?.click()}
                aria-label="Приложить изображение PNG, JPEG или WebP" title="Приложить изображение PNG, JPEG или WebP">
                {imageBusy ? <span className="spinner" aria-hidden="true" /> : <Picture />}
              </button>
              <input ref={image} type="file" multiple={Boolean(attach?.onFiles)} hidden accept={IMAGE_ACCEPT} onChange={(event) => {
                if (event.target.files?.length) chooseFiles(event.target.files, true);
                event.target.value = "";
              }} />
            </>
          )}
          {props.tools}
          <button type="button" className="send-button" onClick={submit} disabled={!canSend}
            aria-label={busy ? "Отправка" : props.sendLabel ?? "Отправить"} title={`${props.sendLabel ?? "Отправить"} (Enter)`}>
            {busy ? <span className="spinner spinner--light" aria-hidden="true" /> : <Send size={22} />}
          </button>
        </div>
      </div>
      {imageBusy && <span className="quiet" role="status">Загрузка изображения</span>}
      {fileHint && <span className="quiet" role="alert">{fileHint}</span>}
      {imageError && <div className="image-upload-error" role="alert">
        <span>Изображение не загружено. {imageError.text}</span>
        {imageError.retry && <button type="button" className="link-button" disabled={busy}
          onClick={() => { const retry = imageError.retry; if (retry) void uploadImage(retry.file, retry.key); }}>Повторить</button>}
      </div>}
      {blockedReason && <p className="composer__blocked" id={reasonId}>{blockedReason}</p>}
      {props.footer}
    </div>
  );
});
