import { Component, Suspense, useCallback, useRef, useEffect, useMemo, useState, type KeyboardEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useCore } from "../../app/core";
import { Chevron } from "../icons";
import { workspaceViews, type WorkspaceViewDefinition } from "../../app/extensions";
import type { WorkspaceContextValue } from "../../app/workspace";
import type { ModelVersion } from "../../api/types";
import { latestByProperty } from "../../domain/checkHistory";
import type { VersionResolution } from "../SessionView";
import { ErrorNotice, QuietStatus } from "../Notice";
import { useHorizontalScrollCue } from "../ScrollCue";
import { ModelIssues } from "../views/ModelView";
import { CheckLauncher } from "./CheckLauncher";
import { Inspector } from "./Inspector";

async function reloadWorkspace() {
  const failed = document.querySelectorAll<HTMLLinkElement>('link[rel="modulepreload"][data-failed]');
  try {
    await Promise.allSettled(Array.from(failed, link => fetch(link.href, { cache: "reload", signal: AbortSignal.timeout(3000) })));
  } finally {
    window.location.reload();
  }
}

class ViewBoundary extends Component<{ children: ReactNode; chatHost?: HTMLElement | null }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }

  private status(notice: ReactNode) {
    const { chatHost } = this.props;
    return chatHost ? <>{notice}{createPortal(<div className="chat__body">{notice}</div>, chatHost)}</> : notice;
  }

  render() {
    if (this.state.failed) {
      return this.status(<ErrorNotice title="Не удалось открыть вкладку"
        detail="Проверьте соединение и сохраните черновики перед обновлением."
        action={<button type="button" className="button" onClick={reloadWorkspace}>Обновить страницу</button>} />);
    }
    return <Suspense fallback={this.status(<QuietStatus busy>Загрузка вкладки</QuietStatus>)}>{this.props.children}</Suspense>;
  }
}

interface Props {
  context: WorkspaceContextValue;
  viewId: string | undefined;
  versionState: VersionResolution;
  fallbackVersion: ModelVersion | null;
  onOpenFallback(): void;
  onReturnToChats(): void;
  fileOpenNotice?: ReactNode;
}

function missingVersionDetail(state: Extract<VersionResolution, { status: "missing" }>): string {
  if (state.requestedModelId && state.requestedVersion !== undefined) {
    return `В этой сессии нет модели «${state.requestedModelId}» версии ${state.requestedVersion}.`;
  }
  if (state.requestedModelId) {
    return `В этой сессии нет модели «${state.requestedModelId}».`;
  }
  if (state.requestedVersion !== undefined) {
    return `В этой сессии нет версии ${state.requestedVersion}.`;
  }
  return "Запрошенная модель или версия отсутствует в этой сессии.";
}

function VersionPicker({ context }: { context: WorkspaceContextValue }) {
  const core = useCore();
  const groups = core.workspace.models.data ?? [];
  if (!context.version) return null;
  const multiple = groups.length > 1;
  return (
    <label className="version-picker">
      <span className="visually-hidden">Версия модели</span>
      <select value={context.version.id} onChange={(e) => context.selectVersion(e.target.value)}>
        {groups.map((group) => {
          const options = group.versions.map((v) => (
            <option key={v.id} value={v.id}>
              Версия {v.number}
            </option>
          ));
          return multiple ? <optgroup key={group.model.id} label={group.model.name}>{options}</optgroup> : options;
        })}
      </select>
      <Chevron size={17} />
    </label>
  );
}

export function WorkspacePanel({ context, viewId, versionState, fallbackVersion, onOpenFallback, onReturnToChats, fileOpenNotice }: Props) {
  const [phone, setPhone] = useState(() => window.matchMedia?.("(max-width: 560px)").matches ?? false);
  useEffect(() => {
    const query = window.matchMedia?.("(max-width: 560px)");
    if (!query) return;
    const update = () => setPhone(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  const core = useCore();
  const { workspace } = core;
  const checkFailure = workspace.checkStart.failure;
  const isMissingVersion = versionState.status === "missing";
  const isLoadingVersion = versionState.status === "loading";
  const isReady = versionState.status === "ready";
  const views = workspaceViews().filter((v) => (v.available ? v.available(context) : true));
  const active: WorkspaceViewDefinition | undefined = views.find((v) => v.id === viewId) ?? (context.version ? views.find(v => v.id === "diagram") : undefined) ?? views.find((v) => v.id === (context.version ? "model" : "requirements")) ?? views[0];
  const title = isMissingVersion
    ? "Версия не найдена"
    : context.version?.spec.name ?? core.history?.dialogue?.analysis.subject ?? "Рабочая область";
  const dialogue = core.history?.dialogue;
  const sections = [
    { label: "ТЗ", ids: ["requirements", "review"] },
    { label: "Правила", ids: ["model", "check", "diagram"] },
    { label: "Код", ids: ["coding", "files"] },
  ].filter(section => views.some(view => section.ids.includes(view.id)));
  const group = sections.find(section => section.ids.includes(active?.id ?? ""));
  const compact = phone && group && sections.length > 1;
  const tabs = compact ? views.filter(view => group.ids.includes(view.id)) : views;

  const onTabKey = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const index = tabs.findIndex((v) => v.id === active?.id);
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
      : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    const target = tabs[next];
    if (target) {
      context.openView(target.id);
      requestAnimationFrame(() => document.getElementById(`tab-${target.id}`)?.focus());
    }
  };

  const ActiveView = active?.component;
  const [graphDraft, setDraft] = useState<ModelVersion["spec"] | null>(null);
  const [graphFormOpen, setGraphFormOpen] = useState(false);
  const setGraphDraft = useCallback((spec: ModelVersion["spec"] | null, editing = false) => {
    setDraft(spec);
    setGraphFormOpen(editing);
  }, []);
  const graphOpen = active?.id === "diagram";
  const draft = graphOpen ? graphDraft : null;
  const activeContext = useMemo(() => graphOpen && context.version ? {
    ...context, setGraphDraft, propertyResults: latestByProperty(context.checks, context.version),
  } : context, [context, graphOpen, setGraphDraft]);
  const CodingView = views.find(view => view.id === "coding")?.component;
  const codingSelected = active?.id === "coding";
  const nothing = !context.version && !dialogue && !context.selection.trace;
  const tabsRef = useRef<HTMLDivElement>(null);
  const tabsScroll = useHorizontalScrollCue(tabsRef, isReady && !nothing ? tabs.map((v) => v.id).join("|") : "", active?.id);
  const scrollTabsBy = (delta: number) => {
    const el = tabsRef.current;
    if (!el) return;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    if (typeof el.scrollBy === "function") el.scrollBy({ left: delta, behavior: reduced ? "auto" : "smooth" });
    else el.scrollLeft += delta;
  };

  return (
    <section className="workspace" aria-label="Рабочая область">
      <header className="workspace__header">
        <div className="workspace__top">
        <div className="workspace__title-row">
          <h1 className="workspace__title">{title}</h1>
        </div>
        <div className="workspace__toolbar">
          <VersionPicker context={context} />
          {context.version && (
            <CheckLauncher version={context.version} editing={Boolean(draft)} busy={workspace.checkStart.starting} onRun={core.runCheck} />
          )}
        </div>
        </div>
        {draft && context.version && (
          <p className="small tone--incomplete" role="note" id="draft-check-note">
            Проверка запустится для сохранённой версии {context.version.number}. Чтобы проверить изменения, создайте новую версию.
          </p>
        )}
        {checkFailure && checkFailure.versionId === context.version?.id && (
          <ErrorNotice error={checkFailure.error} title={checkFailure.retryable ? "Не удалось подтвердить запуск проверки" : "Проверка не запущена"}
            action={checkFailure.retryable
              ? <button type="button" className="button button--small" onClick={core.runCheck}>Повторить запуск</button>
              : undefined} />
        )}
        {isReady && !nothing && compact && (
          <div className="workspace-sections" role="group" aria-label="Область задачи">
            {sections.map(section => (
              <button type="button" key={section.label} aria-pressed={section === group} onClick={() => {
                const id = section.ids.find(id => views.some(view => view.id === id));
                if (id && section !== group) context.openView(id);
              }}>{section.label}</button>
            ))}
          </div>
        )}
        {isReady && views.length > 0 && !nothing && (
          <div className={`tabs-wrap${tabsScroll.canLeft ? " is-scroll-left" : ""}${tabsScroll.canRight ? " is-scroll-right" : ""}`}>
            {tabsScroll.canLeft && (
              <button type="button" className="tabs-wrap__cue tabs-wrap__cue--left" aria-label="Прокрутить вкладки влево" onClick={() => scrollTabsBy(-140)}>
                ‹
              </button>
            )}
            <div ref={tabsRef} className="tabs" role="tablist" aria-label="Разделы рабочей области" onKeyDown={onTabKey}>
              {tabs.map((view) => {
                const Icon = view.icon;
                const selected = view.id === active?.id;
                return (
                  <button key={view.id} id={`tab-${view.id}`} type="button" role="tab" aria-selected={selected}
                    aria-controls={`panel-${view.id}`} tabIndex={selected ? 0 : -1} className="tab"
                    onClick={() => context.openView(view.id)}>
                    {Icon && <Icon size={16} />} {view.id === "coding" && !compact ? "Код" : view.label}
                  </button>
                );
              })}
            </div>
            {tabsScroll.canRight && (
              <button type="button" className="tabs-wrap__cue tabs-wrap__cue--right" aria-label="Показать остальные вкладки" onClick={() => scrollTabsBy(140)}>
                ›
              </button>
            )}
          </div>
        )}
      </header>

      <div className={`workspace__body${isReady && active?.id === "diagram" ? " workspace__body--diagram" : ""}`}>
        {fileOpenNotice}
        {!fileOpenNotice && versionState.status === "error" && (
          <ErrorNotice error={workspace.models.error} title="Модели не загружены"
            action={<button type="button" className="button button--small" onClick={workspace.reloadModels}>Повторить</button>} />
        )}
        {!fileOpenNotice && isLoadingVersion && (
          <QuietStatus busy>Загрузка модели</QuietStatus>
        )}
        {isMissingVersion && (
          <ErrorNotice
            title="Запрошенная версия модели не найдена"
            detail={missingVersionDetail(versionState)}
            action={
              <>
                {fallbackVersion && (
                  <button type="button" className="button button--small" onClick={onOpenFallback}>
                    Открыть последнюю версию (v{fallbackVersion.number})
                  </button>
                )}
                <button type="button" className="button button--small button--ghost" onClick={onReturnToChats}>
                  Вернуться к чатам
                </button>
              </>
            }
          />
        )}
        {isReady && nothing && workspace.models.data && !fileOpenNotice && (
          <div className="view view--empty">
            <div className="empty">
              <h2 className="empty__title">Модель появится здесь</h2>
              <p className="empty__text">Агент построит её из описания; затем посмотрите процесс и правила и нажмите «Проверить правила».</p>
            </div>
          </div>
        )}
        {isReady && !context.version && dialogue && (
          <ModelIssues issues={dialogue.analysis.model_issues} missing={dialogue.analysis.missing_information}
            names={[...(dialogue.analysis.variables ?? []), ...(dialogue.analysis.events ?? []), ...dialogue.analysis.properties]} />
        )}
        {isReady && ActiveView && !codingSelected && !nothing && !(fileOpenNotice && active?.id === "files") && (
          <div role="tabpanel" id={`panel-${active!.id}`} aria-labelledby={`tab-${active!.id}`} className={`workspace__view${active!.id === "files" ? " workspace__view--files" : active!.id === "diagram" ? " workspace__view--diagram" : ""}`}>
            <ViewBoundary key={active!.id}><ActiveView context={activeContext} /></ViewBoundary>
          </div>
        )}
        {/* Keep the selected task alive when reading a file or a check next to its chat. */}
        {isReady && CodingView && (codingSelected || context.codingChatHost) && (
          <div role="tabpanel" hidden={!codingSelected} id="panel-coding" aria-labelledby="tab-coding" className="workspace__view">
            <ViewBoundary chatHost={context.codingChatHost}><CodingView context={context} /></ViewBoundary>
          </div>
        )}
      </div>
      {isReady && !(graphOpen && graphFormOpen) && <Inspector context={context} draft={draft} />}
    </section>
  );
}
