import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ApiCapabilities, ProveryalkaApi } from "./api/api";
import { ApiError, isAbort } from "./api/errors";
import { HttpApi } from "./api/http";
import type { ReadyInfo, Session } from "./api/types";
import { clearGraphDrafts, configureFilesForAdapter, setGraphDraftOwner } from "./extensions/load";
import { AuthGate, useAccountResume, type WorkspaceAccount } from "./app/AuthGate";
import { parseRoute, useRoute, type Route } from "./app/route";
import { ConnectionDialog } from "./components/ConnectionDialog";
import { DeleteSessionDialog } from "./components/DeleteSessionDialog";
import { NewChat } from "./components/NewChat";
import { ErrorNotice, QuietStatus } from "./components/Notice";
import { SessionView } from "./components/SessionView";
import { PaneSeparator, usePaneWidth } from "./components/PaneSeparator";
import { Sidebar } from "./components/Sidebar";
import { GitConnections } from "./components/repositories/GitConnections";
import { RepositoryDialog } from "./components/repositories/RepositoryDialog";
import { clearLocal, loadLastSession, loadPrefs, saveLastSession, savePrefs, type Prefs } from "./state/persist";
import { useTheme } from "./state/theme";
import type { Loadable } from "./state/types";

const DEFAULT_PREFS: Prefs = {
  adapter: import.meta.env.VITE_PROVERYALKA_ADAPTER === "demo" ? "demo" : "http",
  baseUrl: import.meta.env.VITE_API_BASE_URL ?? "",
  sidebarOpen: true,
};

type ApiReadiness = { api: ProveryalkaApi; ready: Loadable<ReadyInfo> };
const normalizeBaseUrl = (value: string) => value.trim().replace(/\/+$/, "");
const unknownReadiness: Loadable<ReadyInfo> = { data: null, error: null, loading: true };

function useLoad<T>(load: (signal: AbortSignal) => Promise<T>, deps: unknown[]): [Loadable<T>, () => void] {
  const [state, setState] = useState<Loadable<T>>({ data: null, error: null, loading: true });
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState((s) => ({ ...s, loading: true }));
    load(controller.signal).then(
      (data) => { if (!controller.signal.aborted) setState({ data, error: null, loading: false }); },
      (error: unknown) => { if (!isAbort(error) && !controller.signal.aborted) setState((s) => ({ data: s.data, error, loading: false })); },
    );
    return () => controller.abort();
  }, [...deps, tick]);
  return [state, useCallback(() => setTick((t) => t + 1), [])];
}

function readRecovery() {
  const { hash, pathname } = window.location;
  if (pathname !== "/reset-password" && !hash.startsWith("#token=")) return null;
  const token = new URLSearchParams(hash.slice(1)).get("token");
  return { token: token && token.length >= 32 && token.length <= 128 ? token : null };
}

export function App({ initialApi }: { initialApi?: ProveryalkaApi } = {}) {
  const theme = useTheme();
  const [recovery, setRecovery] = useState(readRecovery);
  const [prefs, setPrefs] = useState<Prefs>(() => {
    const saved = loadPrefs(DEFAULT_PREFS);
    return recovery ? { ...saved, adapter: "http", baseUrl: "" } : saved;
  });
  const activeBaseUrl = normalizeBaseUrl(prefs.baseUrl);
  const demoMode = !initialApi && prefs.adapter === "demo";
  const [demo, retryDemo] = useLoad(async () => {
    if (!demoMode) return null;
    const { DemoApi } = await import("./api/demo");
    return new DemoApi();
  }, [demoMode]);
  const http = useMemo(() => demoMode ? null : new HttpApi(activeBaseUrl), [activeBaseUrl, demoMode]);
  const api = initialApi ?? (demoMode ? demo.data : http);
  const [connectionOpen, setConnectionOpen] = useState(false);
  const [loadedReady, setLoadedReady] = useState<ApiReadiness | null>(null);
  const [activeProbe, setActiveProbe] = useState<ApiReadiness | null>(null);
  useEffect(() => {
    if (!api) return;
    const controller = new AbortController();
    api.ready(controller.signal).then(
      (data) => { if (!controller.signal.aborted) setLoadedReady({ api, ready: { data, error: null, loading: false } }); },
      (error: unknown) => {
        if (!controller.signal.aborted && !isAbort(error)) {
          setLoadedReady({ api, ready: { data: null, error, loading: false } });
        }
      },
    );
    return () => controller.abort();
  }, [api]);
  const initialReady = loadedReady?.api === api ? loadedReady.ready : unknownReadiness;
  const ready = activeProbe?.api === api
    ? { ...activeProbe.ready, data: activeProbe.ready.data ?? initialReady.data }
    : initialReady;

  const checkReady = useCallback((targetUrl: string, signal: AbortSignal): Promise<ReadyInfo> => {
    const normalized = targetUrl.trim().replace(/\/+$/, "");
    const isActiveHttp = api !== null && prefs.adapter === "http" && normalized === activeBaseUrl;
    const probeApi = isActiveHttp ? api : new HttpApi(normalized);
    return probeApi.ready(signal).then(
      (info) => {
        if (isActiveHttp && !signal.aborted) setActiveProbe({ api, ready: { data: info, error: null, loading: false } });
        return info;
      },
      (error: unknown) => {
        if (isActiveHttp && !signal.aborted && !isAbort(error)) {
          setActiveProbe((previous) => ({
            api,
            ready: { data: previous?.api === api ? previous.ready.data : null, error, loading: false },
          }));
        }
        throw error;
      },
    );
  }, [api, prefs.adapter, activeBaseUrl]);

  useLayoutEffect(() => {
    if (recovery) {
      window.history.replaceState(null, "", "/" + window.location.search);
      savePrefs(prefs);
      setRecovery(null);
    }
  }, [recovery, prefs]);

  const update = (patch: Partial<Prefs>) => setPrefs((p) => {
    const next = { ...p, ...patch };
    savePrefs(next);
    return next;
  });
  const openConnection = useCallback(() => setConnectionOpen(true), []);
  const closeConnection = useCallback(() => setConnectionOpen(false), []);
  const applyConnection = (adapter: Prefs["adapter"], baseUrl: string) => {
    setConnectionOpen(false);
    baseUrl = normalizeBaseUrl(baseUrl);
    if (adapter === prefs.adapter && baseUrl === activeBaseUrl) return;
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    update({ adapter, baseUrl });
  };
  const renderWorkspace = (workspace: ProveryalkaApi, account?: WorkspaceAccount) => (
    <Workspace key={JSON.stringify([workspace.ownerId, workspace.id])} api={workspace} prefs={prefs} baseUrl={activeBaseUrl}
      account={account} ready={ready} onConnection={openConnection}
      onToggleSidebar={() => update({ sidebarOpen: !prefs.sidebarOpen })}
      resolvedTheme={theme.resolved} onToggleTheme={theme.toggle} />
  );

  return <>
    {!api ? (
      demo.error ? <ErrorNotice title="Не удалось загрузить демо" error={demo.error}
        action={<><button onClick={retryDemo}>Повторить</button><button onClick={openConnection}>Подключение</button></>} />
        : <QuietStatus busy>Загрузка демо</QuietStatus>
    ) : !initialApi && api instanceof HttpApi ? (
      <AuthGate key={activeBaseUrl} transport={api} baseUrl={activeBaseUrl} recovery={recovery}
        onDemo={() => applyConnection("demo", prefs.baseUrl)} onConnection={openConnection}>
        {renderWorkspace}
      </AuthGate>
    ) : renderWorkspace(api)}
    {connectionOpen && (
      <ConnectionDialog adapter={prefs.adapter} baseUrl={activeBaseUrl} ready={ready} onCheckReady={checkReady}
        onClose={closeConnection} onApply={applyConnection}
        theme={theme.preference} systemTheme={theme.systemTheme} onThemeChange={theme.setPreference} />
    )}
  </>;
}

interface WorkspaceProps {
  api: ProveryalkaApi;
  prefs: Prefs;
  baseUrl: string;
  account?: WorkspaceAccount;
  ready: Loadable<ReadyInfo>;
  onConnection(): void;
  onToggleSidebar(): void;
  resolvedTheme: "dark" | "light";
  onToggleTheme(): void;
}

function Workspace({ api, prefs, baseUrl, account, ready, onConnection, onToggleSidebar, resolvedTheme, onToggleTheme }: WorkspaceProps) {
  const sidebarPane = usePaneWidth("proveryalka:sidebar-width", .20, 200, 660, .32);
  useLayoutEffect(() => {
    setGraphDraftOwner(api);
    return () => setGraphDraftOwner(null);
  }, [api]);
  useLayoutEffect(() => {
    configureFilesForAdapter(api.id === "demo" ? "demo" : "http", baseUrl, api instanceof HttpApi ? api.fetchWithSession : undefined);
    return () => configureFilesForAdapter("demo");
  }, [api, baseUrl]);
  const [route, navigate] = useRoute();
  // On narrow screens the session list is an overlay: closed by default, closed after a choice.
  const [narrow, setNarrow] = useState(() => window.matchMedia?.("(max-width: 900px)").matches ?? false);
  const [overlayOpen, setOverlayOpen] = useState(false);
  useEffect(() => {
    const query = window.matchMedia?.("(max-width: 900px)");
    if (!query) return;
    const onChange = () => setNarrow(query.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);
  const sidebarOpen = narrow ? overlayOpen : prefs.sidebarOpen;
  const [deleteTarget, setDeleteTarget] = useState<Session | null>(null);
  const [deleted, setDeleted] = useState<string[]>([]);
  const lastPlace = useRef(new Map<string, Route>());
  useEffect(() => {
    if (route.sessionId && !route.error) lastPlace.current.set(route.sessionId, route);
  }, [route]);
  const newChatButton = useRef<HTMLButtonElement>(null);
  const [gitConnectionsOpen, setGitConnectionsOpen] = useState(false);
  const [gitConnectionsBusy, setGitConnectionsBusy] = useState(false);
  const [capabilities, retryCapabilities] = useLoad<ApiCapabilities>((signal) => api.capabilities(signal), [api]);
  const [loadedSessions, reloadSessions] = useLoad<Session[]>((signal) => api.listSessions(signal), [api]);
  useAccountResume(() => { if (!loadedSessions.loading) reloadSessions(); });
  const sessions = useMemo(() => ({ ...loadedSessions, data: loadedSessions.data?.filter((item) => !deleted.includes(item.id)) ?? null }), [loadedSessions, deleted]);

  // Reopen only this owner's last session when there is no explicit route.
  useEffect(() => {
    if (window.location.hash) return;
    navigate({ sessionId: loadLastSession(api) }, { replace: true });
  }, [api, navigate]);

  const knownSession = sessions.data?.some((session) => session.id === route.sessionId);
  useEffect(() => {
    if (!route.error && route.sessionId && (knownSession || !api.ownerId)) saveLastSession(api, route.sessionId);
  }, [route.error, route.sessionId, api, knownSession]);

  const deleteSession = async (id: string) => {
    try {
      await api.deleteSession!(id);
    } catch (failure) {
      // Already deleted in another tab: the goal is reached.
      if (!(failure instanceof ApiError && failure.status === 404)) throw failure;
    }
  };
  const onSessionDeleted = (id: string) => {
    lastPlace.current.delete(id);
    clearLocal(api, id);
    clearGraphDrafts(api, id);
    if (parseRoute(window.location.hash).sessionId === id) navigate({ sessionId: null }, { replace: true });
    setDeleted((current) => [...current, id]);
    reloadSessions();
    setDeleteTarget(null);
    newChatButton.current?.focus();
  };

  const returnToChats = () => {
    if (narrow) setOverlayOpen(true);
    else if (!prefs.sidebarOpen) onToggleSidebar();
    navigate({ sessionId: null });
  };

  const caps = capabilities.data;
  const connectionError = capabilities.error ?? ready.error;
  const tone = prefs.adapter === "demo" ? "demo" : connectionError !== null ? "error" : caps ? "ok" : "pending";
  const connectionLabel = tone === "demo" ? "Демо: записанные данные"
    : tone === "error" ? (connectionError instanceof ApiError && connectionError.kind === "network" ? "Нет связи" : "Ошибка подключения")
      : caps ? (prefs.baseUrl ? `Сервер ${prefs.baseUrl}` : "Сервер подключён") : "Подключение…";

  let main;
  if (route.error) {
    main = (
      <div className="session session--loading">
        <ErrorNotice
          title="Некорректная ссылка"
          detail={route.error.message}
          action={
            <>
              <button type="button" className="button button--small" onClick={returnToChats}>
                Вернуться в список чатов
              </button>
              {route.sessionId && (
                <button type="button" className="button button--small button--ghost" onClick={() => navigate({ sessionId: route.sessionId })}>
                  Открыть чат
                </button>
              )}
            </>
          }
        />
      </div>
    );
  } else if (!caps) {
    main = (
      <div className="session session--loading">
        {capabilities.error !== null ? (
          <ErrorNotice error={capabilities.error} title="Сервер Проверялки недоступен"
            action={
              <>
                <button type="button" className="button button--small" onClick={() => { retryCapabilities(); reloadSessions(); }}>Повторить</button>
                <button type="button" className="button button--small button--ghost" onClick={onConnection}>Подключение</button>
              </>
            } />
        ) : <QuietStatus busy>Подключение к серверу</QuietStatus>}
      </div>
    );
  } else if (route.sessionId) {
    main = (
      <SessionView key={`${api.id}:${route.sessionId}`} api={api} capabilities={{...caps, agent: caps.agent && ready.data?.agent_configured !== false}} sessionId={route.sessionId}
        listed={sessions.data?.find((s) => s.id === route.sessionId)} route={route} navigate={navigate} onReturnToChats={returnToChats} />
    );
  } else {
    main = (
      <NewChat key={api.id} api={api} capabilities={{...caps, agent: caps.agent && ready.data?.agent_configured !== false}}
        onCreated={(session, snapshotId) => { saveLastSession(api, session.id); reloadSessions(); navigate({ sessionId: session.id, snapshotId }); }} />
    );
  }

  return (
    <div ref={sidebarPane.container} style={sidebarPane.style} className={`app${sidebarOpen ? " app--sidebar" : ""}${prefs.adapter === "demo" ? " app--demo" : ""}`}>
      <Sidebar open={sidebarOpen} onToggle={() => (narrow ? setOverlayOpen((v) => !v) : onToggleSidebar())}
        sessions={sessions} currentId={route.error ? null : route.sessionId} onRetry={reloadSessions}
        onSelect={(id) => { setOverlayOpen(false); navigate(lastPlace.current.get(id) ?? { sessionId: id }); }}
        onDelete={caps?.deleteSessions && api.deleteSession ? setDeleteTarget : undefined} newChatRef={newChatButton}
        onNew={() => { setOverlayOpen(false); navigate({ sessionId: null }); }}
        onGitConnections={caps?.gitConnections && api.gitConnections ? () => setGitConnectionsOpen(true) : undefined}
        connectionLabel={connectionLabel} connectionTone={tone} onConnection={onConnection} account={account}
        theme={resolvedTheme} onToggleTheme={onToggleTheme} />
      {sidebarOpen && <PaneSeparator pane={sidebarPane} label="Ширина списка сессий"/>}
      <main className="main">{main}</main>
      {deleteTarget && (
        <DeleteSessionDialog title={deleteTarget.title} sessionId={deleteTarget.id} coding={caps?.coding ? api.coding : undefined} onDelete={() => deleteSession(deleteTarget.id)}
          onDeleted={() => onSessionDeleted(deleteTarget.id)} onDismiss={() => setDeleteTarget(null)} />
      )}
      {gitConnectionsOpen && caps?.gitConnections && api.gitConnections && (
        <RepositoryDialog title="Приватные подключения" busy={gitConnectionsBusy} onClose={() => setGitConnectionsOpen(false)}>
          <GitConnections api={api.gitConnections} onBusy={setGitConnectionsBusy} />
        </RepositoryDialog>
      )}
    </div>
  );
}
