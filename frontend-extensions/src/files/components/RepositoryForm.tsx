import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/http";
import type { Publication, VersionRef } from "../contract";
import { codegenErrorMessage, type CodegenProvider } from "../provider";

/** Запись файлов версии в новую ветку репозитория GitHub или GitLab. */
export function RepositoryForm({ provider, version, sessionId, generationId, onClose }: {
  provider: CodegenProvider;
  version: VersionRef;
  sessionId: string | null;
  generationId: string | null;
  onClose: () => void;
}) {
  const [remote, setRemote] = useState("");
  const [branch, setBranch] = useState(`proveryalka/v${version.number}`);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<Publication | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  // Репозиторий, который уже читали в этом чате, подставляется сам.
  useEffect(() => {
    if (!sessionId || !provider.comparisons) return;
    const controller = new AbortController();
    provider.comparisons.listSnapshots(sessionId, controller.signal).then(
      (list) => {
        const known = list.at(-1)?.remote_url;
        if (known && !controller.signal.aborted) setRemote((value) => value || known);
      },
      () => undefined,
    );
    return () => controller.abort();
  }, [provider, sessionId]);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await provider.publish!(version, {
        remote_url: remote.trim(),
        branch: branch.trim(),
        token: token.trim(),
        ...(generationId ? { generation_id: generationId } : {}),
      });
      if (!alive.current) return;
      setToken("");
      setSaved(result);
    } catch (cause) {
      if (!alive.current) return;
      setError(cause instanceof ApiError && cause.code === "INVALID_REQUEST"
        ? "Проверьте адрес репозитория, имя ветки и токен."
        : codegenErrorMessage(cause));
    } finally {
      if (alive.current) setBusy(false);
    }
  };

  if (saved)
    return (
      <section className="pv-repository" aria-label="Сохранение в репозиторий">
        <p role="status">
          Файлы записаны в ветку {saved.branch}, папка {saved.directory}.
        </p>
        <div className="pv-files__bar">
          <a href={saved.branch_url} target="_blank" rel="noreferrer">Открыть ветку</a>
          <a href={saved.review_url} target="_blank" rel="noreferrer">Создать запрос на слияние</a>
          <button type="button" className="pv-button" onClick={onClose}>Закрыть</button>
        </div>
      </section>
    );
  return (
    <form
      className="pv-repository"
      aria-label="Сохранение в репозиторий"
      onSubmit={(event) => {
        event.preventDefault();
        if (!busy) void submit();
      }}
    >
      <p>
        {generationId
          ? "Спецификация TLA+ и код на Python запишутся в новую ветку."
          : "Спецификация TLA+ запишется в новую ветку."}
      </p>
      <div className="pv-repository__fields">
        <label>
          Адрес репозитория *
          <input type="url" required value={remote} placeholder="https://github.com/команда/проект"
            onChange={(event) => setRemote(event.target.value)} />
        </label>
        <label>
          Новая ветка *
          <input required maxLength={100} value={branch} spellCheck={false}
            onChange={(event) => setBranch(event.target.value)} />
        </label>
        <label>
          Токен доступа *
          <input type="password" required minLength={10} autoComplete="off" value={token}
            onChange={(event) => setToken(event.target.value)} />
        </label>
      </div>
      <details>
        <summary>Где взять токен</summary>
        <p>
          GitHub: Settings, Developer settings, Fine-grained tokens. Выберите репозиторий
          и право Contents: Read and write.
        </p>
        <p>GitLab: Settings проекта, Access tokens, роль Developer и право api.</p>
        <p>Токен используется для одной записи и на сервере не сохраняется.</p>
      </details>
      {error && <p role="alert" className="pv-codegen-error">{error}</p>}
      <div className="pv-files__bar">
        <button type="submit" className="pv-button pv-button--primary" disabled={busy}>
          {busy ? "Запись…" : "Записать файлы"}
        </button>
        <button type="button" className="pv-button" disabled={busy} onClick={onClose}>Отмена</button>
      </div>
    </form>
  );
}
