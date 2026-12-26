import { createContext, useContext, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, isAbort, requiresSignIn } from "../api/errors";
import { HttpApi, type AuthSession, type AuthUser } from "../api/http";
import { ErrorNotice, QuietStatus } from "../components/Notice";
import { AccountDialog } from "../components/auth/AccountDialog";
import { AccountForm, type AccountFormMode, type AccountValues } from "../components/auth/AccountForm";
import type { AccountAction } from "../components/auth/AccountMenu";
import { loadLastSession } from "../state/persist";
import { clearGraphDrafts } from "../extensions/load";
import { formatRoute, parseRoute } from "./route";

type SignedIn = { kind: "signedIn"; user: AuthUser; api: HttpApi; locked: boolean; resume: number };

export const AccountResume = createContext(0);

/** Refresh data that was already loaded when this workspace resumed. */
export function useAccountResume(refresh: () => void) {
  const resume = useContext(AccountResume);
  const previous = useRef(resume);
  useEffect(() => {
    if (previous.current === resume) return;
    previous.current = resume;
    refresh();
  }, [resume]);
}

type BookmarkAccess = { kind: "bookmark"; account: SignedIn; hash: string; sessionId: string; error?: unknown };

type Access =
  | { kind: "checking" | "local" | "signedOut" }
  | { kind: "failed"; error: unknown }
  | BookmarkAccess
  | SignedIn;

function bookmarkedSession(hash: string): string | null {
  try {
    return parseRoute(hash).sessionId;
  } catch (error) {
    if (error instanceof URIError) return null;
    throw error;
  }
}

function workspaceHash(api: HttpApi, rejectedSession?: string) {
  const last = loadLastSession(api);
  return formatRoute({ sessionId: last === rejectedSession ? null : last });
}

export interface WorkspaceAccount {
  user: AuthUser;
  onAction(action: AccountAction): void;
}

interface Props {
  transport: HttpApi;
  baseUrl: string;
  recovery: { token: string | null } | null;
  onDemo(): void;
  onConnection(): void;
  children(api: HttpApi, account?: WorkspaceAccount): ReactNode;
}

export function AuthGate({ transport, baseUrl, recovery, onDemo, onConnection, children }: Props) {
  const [access, setAccess] = useState<Access>({ kind: recovery ? "signedOut" : "checking" });
  const [token, setToken] = useState(recovery?.token ?? null);
  const [screen, setScreen] = useState<AccountFormMode>(recovery ? recovery.token ? "reset" : "request" : "login");
  const [notice, setNotice] = useState(recovery && !recovery.token ? "Ссылка недействительна. Запросите новую." : "");
  const [email, setEmail] = useState("");
  const [action, setAction] = useState<AccountAction | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<unknown>(null);
  const titleId = useId();

  function accountAccess(session: AuthSession): SignedIn {
    const api = new HttpApi(baseUrl, undefined, {
      ownerId: session.user.id,
      csrfToken: session.csrf_token,
      onAuthError: () => {
        setAction(null);
        setAccess((current) => current.kind === "signedIn" && current.api === api ? { ...current, locked: true } : current);
      },
    });
    return { kind: "signedIn", user: session.user, api, locked: false, resume: 0 };
  }

  const workspaceApi = access.kind === "signedIn" ? access.api : null;
  useLayoutEffect(() => workspaceApi?.mountWorkspace(), [workspaceApi]);
  // Capture pending reads in the resume render before allowing them to finish.
  const pendingLogin = useRef<AuthSession | null>(null);
  useLayoutEffect(() => {
    if (access.kind !== "signedIn" || access.locked || !pendingLogin.current) return;
    access.api.resumeAccount(pendingLogin.current);
    pendingLogin.current = null;
  }, [access]);

  const checking = access.kind === "checking";
  useEffect(() => {
    if (!checking) return;
    const controller = new AbortController();
    transport.me(controller.signal).then(
      (session) => { if (!controller.signal.aborted) setAccess(accountAccess(session)); },
      (error: unknown) => {
        if (controller.signal.aborted || isAbort(error)) return;
        if (error instanceof ApiError && error.status === 404) setAccess({ kind: "local" });
        else if (error instanceof ApiError && error.status === 401) setAccess({ kind: "signedOut" });
        else setAccess({ kind: "failed", error });
      },
    );
    return () => controller.abort();
  }, [transport, checking]);

  const openingBookmark = access.kind === "bookmark" && access.error === undefined ? access : null;
  useEffect(() => {
    if (!openingBookmark) return;
    const { account, sessionId, hash } = openingBookmark;
    const controller = new AbortController();
    const open = (target: string) => {
      window.history.replaceState(null, "", target);
      setAccess(account);
    };
    account.api.getSession(sessionId, controller.signal).then(
      () => { if (!controller.signal.aborted) open(hash); },
      (error: unknown) => {
        if (controller.signal.aborted || isAbort(error)) return;
        if (error instanceof ApiError && error.status === 404) open(workspaceHash(account.api, sessionId));
        else if (requiresSignIn(error)) setAccess({ kind: "signedOut" });
        else setAccess({ ...openingBookmark, error });
      },
    );
    return () => controller.abort();
  }, [openingBookmark]);

  const present = (mode: AccountFormMode, message = "") => {
    setScreen(mode);
    setNotice(message);
    if (mode !== "reset") setToken(null);
  };

  const login = async (values: AccountValues) => {
    const session = await transport.login(values.email, values.password);
    setActionError(null);
    if (access.kind === "signedIn" && access.user.id === session.user.id) {
      pendingLogin.current = session;
      setAccess({ ...access, user: session.user, locked: false, resume: access.resume + 1 });
    } else {
      if (access.kind === "signedIn") access.api.suspendAccount();
      const next = accountAccess(session);
      const hash = window.location.hash;
      const sessionId = access.kind === "signedOut" ? bookmarkedSession(hash) : null;
      if (sessionId) {
        setAccess({ kind: "bookmark", account: next, hash, sessionId });
      } else {
        window.history.replaceState(null, "", workspaceHash(next.api));
        setAccess(next);
      }
    }
  };

  const submit = async (values: AccountValues) => {
    switch (screen) {
      case "register":
        await transport.register(values.email, values.password);
        setEmail(values.email);
        present("login", "Аккаунт создан. Войдите с новым паролем.");
        break;
      case "request":
        await transport.requestPasswordReset(values.email);
        setNotice("Если такой аккаунт существует, мы отправим ссылку на указанную почту.");
        break;
      case "reset":
        if (!token) return;
        await transport.resetPassword(token, values.password);
        present("login", "Пароль обновлён. Войдите с новым паролем.");
        break;
      default:
        await login(values);
    }
  };

  if (access.kind === "local") return children(transport);
  if (access.kind === "checking") return <main className="auth-screen"><QuietStatus busy>Подключение к серверу</QuietStatus></main>;
  if (access.kind === "bookmark") return (
    <main className="auth-screen">
      {access.error === undefined ? <QuietStatus busy>Открываем чат</QuietStatus> : (
        <section className="auth-card">
          <ErrorNotice title="Не удалось открыть чат" error={access.error}
            action={<button type="button" className="button button--small" onClick={() => setAccess({ ...access, error: undefined })}>Повторить</button>} />
        </section>
      )}
    </main>
  );
  if (access.kind === "failed") return (
    <main className="auth-screen"><section className="auth-card">
      <ErrorNotice title="Не удалось подключиться к Проверялке" error={access.error} />
      <div className="auth-links">
        <button type="button" className="button" onClick={() => setAccess({ kind: "checking" })}>Повторить</button>
        <button type="button" className="button button--ghost" onClick={onConnection}>Подключение</button>
        <button type="button" className="button button--ghost" onClick={onDemo}>Посмотреть демо (без входа)</button>
      </div>
    </section></main>
  );

  if (access.kind === "signedIn") {
    const finish = (mode: "login" | "request" = "login", message = "") => {
      access.api.suspendAccount();
      // Leaving a locked dialog must keep the bookmark for the next sign-in.
      if (!access.locked) window.history.replaceState(null, "", window.location.pathname + window.location.search);
      setAction(null);
      setEmail(access.user.email);
      present(mode, message);
      setAccess({ kind: "signedOut" });
    };
    const logout = async (all: boolean) => {
      if (busy) return;
      setBusy(true);
      setActionError(null);
      try {
        await access.api.logout(all);
        clearGraphDrafts(access.api);
        finish();
      } catch (error) {
        setActionError(error);
      } finally {
        setBusy(false);
      }
    };
    const onAction = (next: AccountAction) => {
      setActionError(null);
      if (next === "logout") void logout(false);
      else setAction(next);
    };
    return <>
      <div className="account-workspace" inert={access.locked || action !== null || busy || undefined}>
        <AccountResume.Provider value={access.resume}>
          {children(access.api, { user: access.user, onAction })}
        </AccountResume.Provider>
        {!access.locked && action === null && actionError !== null &&
          <div className="account-error"><ErrorNotice title="Не удалось выйти" error={actionError}
            action={<button type="button" className="button button--small" onClick={() => setActionError(null)}>Закрыть</button>} /></div>}
      </div>
      {access.locked ? (
        <AccountForm key="reauth" mode="login" dialog={{ title: "Войдите снова", onClose: () => finish() }}
          initialEmail={access.user.email} onSubmit={login}>
          <button type="button" className="text-link" onClick={() => finish("request")}>Забыли пароль?</button>
        </AccountForm>
      ) : action === "change" ? (
        <AccountForm key="change" mode="change" dialog={{ title: "Смена пароля", onClose: () => setAction(null) }}
          onSubmit={async (values) => {
            await access.api.changePassword(values.current_password, values.new_password);
            finish("login", "Пароль обновлён. Войдите с новым паролем.");
          }} />
      ) : action === "all" ? (
        <AccountDialog titleId={titleId} onCancel={busy ? undefined : () => setAction(null)}>
          <header className="dialog__header"><h1 id={titleId}>Завершить все сессии?</h1></header>
          <p>Вы выйдете из аккаунта на всех устройствах.</p>
          {actionError !== null && <ErrorNotice title="Не удалось завершить сессии" error={actionError} />}
          <footer className="dialog__footer">
            <button type="button" className="button button--ghost" onClick={() => setAction(null)} disabled={busy}>Отмена</button>
            <button type="button" className="button button--primary" onClick={() => void logout(true)} disabled={busy}>
              {busy ? "Завершение…" : "Завершить все сессии"}
            </button>
          </footer>
        </AccountDialog>
      ) : null}
    </>;
  }

  return (
    <AccountForm key={screen} mode={screen} initialEmail={email} notice={notice} onSubmit={submit}>
      {screen === "login" ? <>
        <button type="button" className="text-link" onClick={() => present("register")}>Зарегистрироваться</button>
        <button type="button" className="text-link" onClick={() => present("request")}>Забыли пароль?</button>
        <button type="button" className="button button--ghost auth-demo" onClick={onDemo}>Посмотреть демо (без входа)</button>
      </> : <>
        <button type="button" className="text-link" onClick={() => present("login")}>Вернуться ко входу</button>
        {screen === "reset" && <button type="button" className="text-link" onClick={() => present("request")}>Запросить новую ссылку</button>}
      </>}
    </AccountForm>
  );
}
