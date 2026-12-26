import { useEffect, useMemo, useRef, useState } from "react";
import { describeApiError, isApiError } from "../../api/http";
import type {
  AgentFilesApi,
  CodegenStatus,
  Generation,
  GeneratedFileRole,
  LineRange,
  ModelElementRef,
  Specification,
  VerificationState,
  VersionRef,
} from "../contract";
import { compareWithVersion, reviewManifest } from "../manifest";
import { codegenErrorMessage, type CodegenProvider } from "../provider";
import { decodeText } from "../text";
import { allFolderPaths, buildFileTree } from "../tree";
import { sha256Hex } from "../../util/sha256";
import { archiveBlockers, downloadProjectArchive, saveBytes, specificationArchive } from "../zip";
import { GenerationForm } from "./GenerationForm";
import { AgentProjectFiles, useAgentProjects } from "./AgentProjectFiles";
import { ProjectSourcePane } from "./ProjectSourcePane";
import { CodeViewer } from "./CodeViewer";
import { FileTree } from "./FileTree";
import { RepositoryForm } from "./RepositoryForm";
import { SandboxPanel } from "./SandboxPanel";
import { SpecificationFiles } from "./SpecificationFiles";
import "./project-files.css";

const SHOWN_ROLES = new Set<GeneratedFileRole>(["source", "config", "doc"]);
const createdWith: Record<Exclude<VerificationState, "holds">, string> = {
  violated: "Код создан по модели, в которой проверка нашла нарушение правила.",
  inconclusive: "Код создан по модели, проверка которой не дала вывода.",
  not_checked: "Код создан до проверки правил модели.",
};

export type ProjectFocus = {
  path: string;
  lines?: LineRange | null;
  generationId?: string;
  versionId?: string;
  sha256?: string;
};
export type ProjectFilesViewProps = {
  onAskFile?: ((generation: Generation, entry: Generation["files"][number]) => void) | undefined;
  provider: CodegenProvider;
  currentVersion: VersionRef | null;
  sessionId?: string | null;
  coding?: AgentFilesApi;
  codingSessionId?: string;
  onSelectSession?: (id: string) => void;
  onOpenCoding?: () => void;
  /** Согласует модель перед созданием кода; без него код создаётся только для согласованной версии. */
  onApprove?: (() => Promise<void>) | undefined;
  /** Названия правил и коды требований выбранной версии. */
  propertyName?: (id: string) => string;
  requirementCode?: (id: string) => string;
  focus?: ProjectFocus | null;
  onFocusChange?: (focus: ProjectFocus | null, expected: ProjectFocus) => void;
  onRuleSelect?: (ref: ModelElementRef) => void;
  onManifestLoaded?: (generation: Generation) => void;
  className?: string;
};
/** Перемена версии размонтирует все запросы/кеши и исключает смешение поколений. */
export function ProjectFilesView(props: ProjectFilesViewProps) {
  if (!props.currentVersion)
    return <p className="pv-root pv-note">Выберите версию модели.</p>;
  return (
    <VersionProjects
      key={`${props.currentVersion.id}:${props.currentVersion.spec_hash}`}
      {...props}
      currentVersion={props.currentVersion}
    />
  );
}

type Loaded<T> = { phase: "loading" } | { phase: "ready"; value: T } | { phase: "error"; message: string };
type Source = "agent" | "tla" | "template";

function VersionProjects({
  provider,
  currentVersion,
  sessionId = null,
  coding,
  codingSessionId,
  onSelectSession,
  onOpenCoding,
  onApprove,
  propertyName = (id) => id,
  requirementCode = (id) => id,
  focus,
  onFocusChange,
  onRuleSelect,
  onManifestLoaded,
  onAskFile,
  className,
}: ProjectFilesViewProps & { currentVersion: VersionRef }) {
  const [dismissedFocus, setDismissedFocus] = useState<ProjectFocus | null>(null);
  const activeFocus = focus !== dismissedFocus && (!focus?.versionId || focus.versionId === currentVersion.id)
    ? focus ?? null : null;
  const agent = coding && sessionId ? coding : undefined;
  const [choice, setChoice] = useState<Source | null>(activeFocus ? "template" : null);
  const agentProjects = useAgentProjects(
    choice && choice !== "agent" ? undefined : agent, sessionId, currentVersion, !choice && !codingSessionId,
  );
  const source = choice ?? (agent && (codingSessionId || !agentProjects.list || agentProjects.list.length)
    ? "agent" : provider.getSpecification ? "tla" : "template");
  const [specification, setSpecification] = useState<Loaded<Specification>>({ phase: "loading" });
  const [projects, setProjects] = useState<Generation[]>([]);
  const [phase, setPhase] = useState<"loading" | "ready" | "error">("loading");
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState<CodegenStatus | null>(null);
  const [verificationState, setVerificationState] = useState<VerificationState | null>(null);
  const [unavailable, setUnavailable] = useState<string | null>(null);
  const [operation, setOperation] = useState<"generation" | "publication" | null>(null);
  const busy = operation !== null;
  const publishing = operation === "publication";
  const generating = operation === "generation";
  const [showForm, setShowForm] = useState(false);
  const [saving, setSaving] = useState<{ generationId: string | null; source: Source; detached?: boolean } | null>(null);

  // Ссылка из чата или инспектора ведёт в код на Python.
  useEffect(() => {
    if (activeFocus) setChoice("template");
  }, [activeFocus]);

  useEffect(() => {
    if (!provider.getSpecification) return;
    const controller = new AbortController();
    const { signal } = controller;
    setSpecification({ phase: "loading" });
    provider.getSpecification(currentVersion, signal).then(
      (value) => {
        if (signal.aborted) return;
        if (value.version_id !== currentVersion.id || value.spec_hash !== currentVersion.spec_hash) {
          setSpecification({ phase: "error", message: "Спецификация не соответствует выбранной версии модели." });
          return;
        }
        setSpecification({ phase: "ready", value });
      },
      (cause) => {
        if (!signal.aborted) setSpecification({ phase: "error", message: codegenErrorMessage(cause) });
      },
    );
    return () => controller.abort();
  }, [provider, currentVersion.id, attempt]);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setPhase("loading");
    setError(null);
    setVerificationState(null);
    (async () => {
      const state = await provider.status(signal);
      if (signal.aborted) return;
      if (!state.available) {
        setUnavailable(state.reason);
        setStatus(null);
        setPhase("ready");
        return;
      }
      setUnavailable(null);
      setStatus(state.status);
      const all = await provider.listGenerations(currentVersion, signal, (verification) => {
        if (!signal.aborted) setVerificationState(verification);
      });
      if (signal.aborted) return;
      setProjects(all);
      setPhase("ready");
    })().catch((cause) => {
      if (signal.aborted) return;
      setError(codegenErrorMessage(cause));
      setPhase("error");
    });
    return () => controller.abort();
  }, [provider, currentVersion.id, attempt]);

  const latest = projects.at(-1);
  const requestedId = activeFocus?.generationId;
  const generation = requestedId
    ? projects.find((project) => project.generation_id === requestedId)
    : latest;
  const leaveLink = () => {
    setDismissedFocus(focus ?? null);
    if (activeFocus) onFocusChange?.(null, activeFocus);
  };
  const selectSource = (next: Source) => {
    if (next === source) return;
    if (activeFocus) leaveLink();
    setSaving(null);
    setChoice(next);
  };
  const specificationShown = source === "tla" && specification.phase === "ready";
  const generationShown = source === "template" && generation && !showForm;
  // Переход по ссылке из чата не должен прервать запрос и оставить переключатели заблокированными.
  const showGenerationForm = generating || (!busy && (!requestedId || generation) && (!latest || showForm));
  const generationId = generation && compareWithVersion(generation, currentVersion).kind === "same"
    && archiveBlockers(generation).length === 0 ? generation.generation_id : null;
  const validLink = !activeFocus || (generationId && generation?.files.some((file) =>
    file.path === activeFocus.path && (activeFocus.sha256 === undefined || file.sha256 === activeFocus.sha256)));
  const canPublish = specificationShown || !!(generationShown && generationId && validLink);
  // На вкладке TLA+ поздний ответ списка генераций не меняет состав открытой формы.
  const sameSelection = canPublish && source === saving?.source && (specificationShown || generationId === saving.generationId);
  useEffect(() => {
    if (saving && !saving.detached && !sameSelection)
      setSaving(publishing ? { ...saving, detached: true } : null);
  }, [publishing, saving, sameSelection]);
  const retry = <button type="button" className="pv-button" onClick={() => setAttempt((value) => value + 1)}>Повторить</button>;

  return (
    <div className={`pv-root pv-files ${className ?? ""}`}>
      <div className="pv-files__bar pv-files__actions">
        {(provider.getSpecification || agent) && (
          <div className="pv-segmented pv-files__language" role="group" aria-label="Источник файлов">
            {agent && <button type="button" disabled={busy} aria-pressed={source === "agent"} onClick={() => selectSource("agent")}>Проект агента</button>}
            {provider.getSpecification && <button type="button" disabled={busy} aria-pressed={source === "tla"} onClick={() => selectSource("tla")}>TLA+</button>}
            <button type="button" disabled={busy} aria-pressed={source === "template"} onClick={() => selectSource("template")}>Из шаблона</button>
          </div>
        )}
        {specificationShown && (
          <button type="button" className="pv-button" onClick={() =>
            saveBytes(specificationArchive(specification.value), `${specification.value.name}-tla-v${currentVersion.number}.zip`)}>
            Скачать TLA+ ZIP
          </button>
        )}
        {generationShown && (
          <DownloadProject key={generation.generation_id} provider={provider} generation={generation} allowed={!!generationId} />
        )}
        {provider.publish && !saving && canPublish && (
          <button type="button" className="pv-button" onClick={() => setSaving({ generationId, source })}>Сохранить в репозиторий</button>
        )}
        {generationShown && status && !saving && (
          <button type="button" className="pv-button pv-button--quiet" onClick={() => setShowForm(true)}>Создать заново</button>
        )}
      </div>
      {saving && (
        <RepositoryForm provider={provider} version={currentVersion} sessionId={sessionId}
          busy={publishing} onBusy={(active) => setOperation(active ? "publication" : null)}
          detached={!!saving.detached || !sameSelection}
          generationId={saving.generationId} onClose={() => setSaving(null)} />
      )}
      {provider.label && <p className="pv-note">{provider.label}</p>}
      {source === "agent" && agent ? (
        <AgentProjectFiles api={agent} state={agentProjects} selectedId={codingSessionId}
          onSelect={onSelectSession} onOpen={onOpenCoding} />
      ) : source === "tla" ? (
        <>
          {specification.phase === "loading" && <p role="status">Загрузка спецификации…</p>}
          {specification.phase === "error" && <p role="alert">{specification.message} {retry}</p>}
          {specification.phase === "ready" && <SpecificationFiles specification={specification.value} />}
        </>
      ) : (
        <>
          {phase === "loading" && <p role="status">Загрузка кода…</p>}
          {unavailable && <p role="status">{unavailable}</p>}
          {error && <p role="alert">{error} {retry}</p>}
          {phase === "ready" && !unavailable && requestedId && !generation && (
            <p role="alert">
              Кода, на который ведёт ссылка, у версии {currentVersion.number} нет.{" "}
              <button type="button" className="pv-button" disabled={busy} onClick={leaveLink}>Закрыть ссылку</button>
            </p>
          )}
          {generation && latest && generation !== latest && (
            <p className="pv-note">
              Открыт код от {new Date(generation.created_at).toLocaleString("ru-RU")}, позже создан новый.{" "}
              <button type="button" className="pv-link-button" disabled={busy} onClick={leaveLink}>Показать последний</button>
            </p>
          )}
          {phase === "ready" && !unavailable && status && showGenerationForm && (
            <GenerationForm
              provider={provider}
              onOpenCoding={agent ? onOpenCoding : undefined}
              version={currentVersion}
              status={status}
              verificationState={verificationState}
              propertyName={propertyName}
              onApprove={onApprove}
              onCancel={latest ? () => setShowForm(false) : undefined}
              busy={generating}
              onBusy={(active) => setOperation(active ? "generation" : null)}
              onVerificationState={setVerificationState}
              onCreated={(created) => {
                setProjects((old) => [...old.filter((project) => project.generation_id !== created.generation_id), created]);
                leaveLink();
                setShowForm(false);
              }}
            />
          )}
          {generation && (
            <GenerationFiles
              key={generation.generation_id}
              provider={provider}
              generation={generation}
              currentVersion={currentVersion}
              focus={activeFocus}
              onFocusChange={onFocusChange}
              onRuleSelect={onRuleSelect}
              onManifestLoaded={onManifestLoaded}
              onAskFile={onAskFile}
              sandbox={status?.sandbox_status === "ready"}
              requirementCode={requirementCode}
            />
          )}
        </>
      )}
    </div>
  );
}

function DownloadProject({ provider, generation, allowed }: {
  provider: CodegenProvider;
  generation: Generation;
  allowed: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  const download = async () => {
    setBusy(true);
    setError(null);
    try {
      const archive = await downloadProjectArchive(provider, generation);
      if (alive.current) saveBytes(archive.bytes, archive.fileName);
    } catch (cause) {
      if (alive.current)
        setError(isApiError(cause) && (cause.status === 401 || cause.status === 403)
          ? describeApiError(cause).title
          : cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setBusy(false);
    }
  };
  return (
    <>
      <button type="button" className="pv-button" disabled={!allowed || busy} onClick={() => void download()}>
        {busy ? "Подготовка…" : "Скачать код ZIP"}
      </button>
      {error && <p role="alert">{error}</p>}
    </>
  );
}

function GenerationFiles({
  provider,
  generation,
  currentVersion,
  focus,
  onFocusChange,
  onRuleSelect,
  onManifestLoaded,
  onAskFile,
  sandbox,
  requirementCode,
}: {
  provider: CodegenProvider;
  generation: Generation;
  currentVersion: VersionRef;
  focus: ProjectFocus | null | undefined;
  onFocusChange: ProjectFilesViewProps["onFocusChange"];
  onRuleSelect: ProjectFilesViewProps["onRuleSelect"];
  onManifestLoaded: ProjectFilesViewProps["onManifestLoaded"];
  onAskFile: ProjectFilesViewProps["onAskFile"];
  sandbox: boolean;
  requirementCode: (id: string) => string;
}) {
  const loadedCallback = useRef(onManifestLoaded);
  loadedCallback.current = onManifestLoaded;
  const activeFocus =
    !focus?.generationId || focus.generationId === generation.generation_id
      ? focus
      : null;
  const review = useMemo(() => reviewManifest(generation), [generation]);
  const [path, setPath] = useState(
    activeFocus?.path ??
      review.files.find((f) => f.path === "app/rules.py")?.path ??
      review.files.find((f) => f.role === "source")?.path ??
      null,
  );
  // Тесты и служебные записи остаются в архиве; в дереве они видны, только если открыты по ссылке.
  const tree = useMemo(
    () => buildFileTree(review.files.filter((f) =>
      (SHOWN_ROLES.has(f.role) && f.path !== "pytest.ini") || f.path === path)),
    [review, path],
  );
  const [opened, setOpened] = useState(() => new Set(allFolderPaths(tree)));
  const [highlight, setHighlight] = useState<LineRange | null>(
    activeFocus?.lines ?? null,
  );
  const [dismissedFocus, setDismissedFocus] = useState<ProjectFocus | null>(null);
  const [file, setFile] = useState<{
    path: string;
    text: string | null;
    error: string | null;
  } | null>(null);
  const [sandboxOpen, setSandboxOpen] = useState(false);
  const [sourceView, setSourceView] = useState<"files" | "code">(activeFocus ? "code" : "files");
  const codeButton = useRef<HTMLButtonElement>(null);
  const compatible =
    compareWithVersion(generation, currentVersion).kind === "same";
  const blockers = archiveBlockers(generation),
    valid = blockers.length === 0;
  const entry = review.files.find((f) => f.path === path) ?? null;
  const linkedHash = activeFocus !== dismissedFocus && activeFocus?.path === path
    ? activeFocus?.sha256
    : undefined;
  const linkHashMismatch = !!entry && linkedHash !== undefined && entry.sha256 !== linkedHash;
  useEffect(() => {
    if (valid) loadedCallback.current?.(generation);
  }, [generation, valid]);
  useEffect(() => {
    if (!activeFocus) return;
    setPath(activeFocus.path);
    setSourceView("code");
    setHighlight(activeFocus.lines ?? null);
    const parts = activeFocus.path.split("/");
    setOpened((old) => {
      const n = new Set(old);
      for (let i = 1; i < parts.length; i++) n.add(parts.slice(0, i).join("/"));
      return n;
    });
  }, [activeFocus]);
  useEffect(() => {
    if (!entry || !valid || linkHashMismatch) return;
    const ac = new AbortController();
    const expectedHash = linkedHash ?? entry.sha256;
    setFile(null);
    provider
      .readFile(generation.generation_id, entry.path, ac.signal)
      .then(({ bytes, sha256Header }) => {
        if (ac.signal.aborted) return;
        if (
          bytes.length !== entry.size ||
          sha256Hex(bytes) !== expectedHash ||
          (sha256Header !== null && sha256Header !== expectedHash)
        )
          throw new Error("Содержимое файла не прошло проверку целостности.");
        setFile({ path: entry.path, text: decodeText(bytes), error: null });
      })
      .catch((e) => {
        if (!ac.signal.aborted)
          setFile({
            path: entry.path,
            text: null,
            error:
              isApiError(e) && e.status === 404
                ? "Файл есть в списке, но на сервере его нет."
                : isApiError(e) && (e.status === 401 || e.status === 403)
                  ? describeApiError(e).title
                  : e instanceof Error
                    ? e.message
                    : String(e),
          });
      });
    return () => ac.abort();
  }, [provider, generation, entry, valid, linkHashMismatch, linkedHash]);
  const state = generation.verification.state;
  return (
    <>
      {state !== "holds" && <p className="pv-note">{createdWith[state]}</p>}
      {!compatible && (
        <p role="alert">Файлы созданы для другой версии модели. Скачать их отсюда нельзя.</p>
      )}
      {!valid && <p role="alert">{blockers.join("; ")}</p>}
      <div className="pv-files__content">
        <ProjectSourcePane view={sourceView} onViewChange={setSourceView} hasFile={path !== null} codeButtonRef={codeButton}>
          {[
            <FileTree
              key="tree"
              root={tree}
              rootLabel={generation.project_name}
              expanded={opened}
              selectedPath={path}
              onOpen={(p) => {
                setDismissedFocus(activeFocus ?? null);
                if (activeFocus) {
                  onFocusChange?.({ path: p, generationId: generation.generation_id, versionId: currentVersion.id }, activeFocus);
                }
                setPath(p);
                setHighlight(null);
                setSourceView("code");
                codeButton.current?.focus();
              }}
              onToggle={(p, open) =>
                setOpened((old) => {
                  const n = new Set(old);
                  if (open ?? !n.has(p)) n.add(p);
                  else n.delete(p);
                  return n;
                })
              }
            />,
            <div key="code" className="pv-viewer">
              <header className="pv-viewer__head">
                {entry?.path ?? "Выберите файл"}
                {onAskFile && valid && !linkHashMismatch && entry && file?.path === entry.path && !file.error && file.text != null && <button type="button" className="pv-button" disabled={entry.size>65536} title={entry.size>65536 ? "Объяснение доступно для файлов до 64 КиБ" : undefined} onClick={()=>onAskFile(generation,entry)}>Спросить аналитика о файле</button>}
              </header>
              {!valid ? null : linkHashMismatch ? (
                <p role="alert">Файл {path} отличается от того, на который ссылается чат.</p>
              ) : path && !entry ? (
                <p role="alert">Файла {path} в этом коде нет.</p>
              ) : entry && file?.path !== entry.path ? (
                <p role="status">Загрузка файла…</p>
              ) : file?.error ? (
                <p role="alert">{file.error}</p>
              ) : entry &&
                file?.text !== null &&
                file?.text !== undefined ? (
                <CodeViewer
                  entry={entry}
                  text={file.text}
                  highlight={highlight}
                  onHighlight={setHighlight}
                  onRuleSelect={onRuleSelect}
                  requirementCode={requirementCode}
                />
              ) : entry ? (
                <p>Двоичный файл доступен в архиве.</p>
              ) : null}
            </div>,
          ]}
        </ProjectSourcePane>
      </div>
      {sandbox && (
        <details className="pv-sandbox" onToggle={(event) => {
          if (event.target === event.currentTarget) setSandboxOpen(event.currentTarget.open);
        }}>
          <summary>Тесты кода и сравнение с репозиторием</summary>
          {sandboxOpen && (
            <SandboxPanel provider={provider} generation={generation} runnable={valid && compatible} />
          )}
        </details>
      )}
    </>
  );
}
