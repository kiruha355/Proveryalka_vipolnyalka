import { useMemo, type Ref } from "react";
import type { Session } from "../api/types";
import type { Loadable } from "../state/types";
import { ErrorNotice } from "./Notice";
import { Alert, Branch, Chat, Menu, Moon, Plus, Settings, Sun, Trash } from "./icons";
import { InterfaceUpdate } from "./InterfaceUpdate";
import { AccountMenu } from "./auth/AccountMenu";
import type { WorkspaceAccount } from "../app/AuthGate";

interface Props {
  open: boolean;
  onToggle(): void;
  sessions: Loadable<Session[]>;
  currentId: string | null;
  onSelect(id: string): void;
  onDelete?(session: Session): void;
  onNew(): void;
  newChatRef?: Ref<HTMLButtonElement>;
  onRetry(): void;
  connectionLabel: string;
  connectionTone: "ok" | "demo" | "error" | "pending";
  onConnection(): void;
  account?: WorkspaceAccount;
  onGitConnections?(): void;
  theme?: "dark" | "light";
  onToggleTheme?(): void;
}

const DAY = 24 * 60 * 60 * 1000;

function dayLabel(date: Date, now: Date): string {
  const start = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diff = Math.round((start(now) - start(date)) / DAY);
  if (diff === 0) return "Сегодня";
  if (diff === 1) return "Вчера";
  return date.toLocaleDateString("ru-RU", { day: "numeric", month: "long", year: date.getFullYear() === now.getFullYear() ? undefined : "numeric" });
}

export function groupSessions(sessions: Session[], now = new Date()): { label: string; items: Session[] }[] {
  const sorted = [...sessions].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const groups: { label: string; items: Session[] }[] = [];
  for (const session of sorted) {
    const date = new Date(session.created_at);
    const label = Number.isNaN(date.getTime()) ? "Без даты" : dayLabel(date, now);
    const group = groups.find((g) => g.label === label);
    if (group) group.items.push(session);
    else groups.push({ label, items: [session] });
  }
  return groups;
}

function time(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
}

export function Sidebar(props: Props) {
  const { open, sessions, connectionTone, connectionLabel } = props;
  const connectionText = connectionTone === "ok" ? "Подключение" : connectionLabel;
  const groups = useMemo(() => groupSessions(sessions.data ?? []), [sessions.data]);

  return (
    <nav className={`sidebar${open ? " sidebar--open" : ""}`} aria-label="Сессии">
      <div className="sidebar__top">
        {open && <strong className="wordmark sidebar__brand">Проверялка</strong>}
        <button type="button" className="icon-button" onClick={props.onToggle}
          aria-expanded={open} aria-controls="session-list" aria-label={open ? "Свернуть список сессий" : "Показать список сессий"}>
          <Menu size={21} />
        </button>
      </div>
      <button ref={props.newChatRef} type="button" className={open ? "button button--soft sidebar__new" : "icon-button"}
        onClick={props.onNew} aria-label="Новый чат" title="Новый чат">
        <Plus size={20} />{open && "Новый чат"}
      </button>
      {!open && <strong className="wordmark sidebar__compact-title">Проверялка</strong>}

      {open && (
        <div className="sidebar__list" id="session-list">
          {sessions.error !== null && !sessions.data && (
            <ErrorNotice error={sessions.error} title="Сессии не загружены"
              action={<button type="button" className="button button--small" onClick={props.onRetry}>Повторить</button>} />
          )}
          {sessions.loading && !sessions.data && <p className="quiet"><span className="spinner" aria-hidden="true" />Загрузка</p>}
          {sessions.data && sessions.data.length === 0 && <p className="sidebar__empty">Сессий пока нет</p>}
          {groups.map((group) => (
            <section key={group.label} className="sidebar__group" aria-label={group.label}>
              <h2 className="sidebar__day">{group.label}</h2>
              <ul>
                {group.items.map((session) => (
                  <li key={session.id} className="session-row">
                    <button type="button" className="session-link" title={session.title} aria-current={session.id === props.currentId ? "page" : undefined}
                      onClick={() => props.onSelect(session.id)}>
                      <Chat size={16} />
                      <span className="session-link__title">{session.title}</span>
                      <span className="session-link__time">{time(session.created_at)}</span>
                    </button>
                    {props.onDelete && (
                      <button type="button" className="icon-button session-delete" title="Удалить чат"
                        aria-label={`Удалить чат «${session.title}»`} onClick={() => props.onDelete?.(session)}>
                        <Trash size={16} />
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}

      <div className="sidebar__bottom">
        <InterfaceUpdate compact={!open} />
        {props.onGitConnections && <button type="button" className={`connection${open ? "" : " connection--rail"}`}
          onClick={props.onGitConnections} aria-label="Приватные подключения" title="Приватные подключения">
          <Branch />{open && <span>Приватные подключения</span>}
        </button>}
        {props.account && <AccountMenu email={props.account.user.email} compact={!open} onAction={props.account.onAction} />}
        {props.onToggleTheme && (
          <button
            type="button"
            className={`connection${open ? "" : " connection--rail"}`}
            onClick={props.onToggleTheme}
            aria-label={props.theme === "light" ? "Включить тёмную тему" : "Включить светлую тему"}
            title={props.theme === "light" ? "Тёмная тема" : "Светлая тема"}
          >
            {props.theme === "light" ? <Moon /> : <Sun />}
            {open && <span>{props.theme === "light" ? "Тёмная тема" : "Светлая тема"}</span>}
          </button>
        )}
        <button type="button" className={`connection connection--${connectionTone}${open ? "" : " connection--rail"}`}
          onClick={props.onConnection} aria-label={`Подключение: ${connectionLabel}`} title={connectionText}>
          {connectionTone === "error" ? <Alert /> : <Settings size={open ? 18 : 20} />}
          {open && <span>{connectionText}</span>}
        </button>
      </div>
    </nav>
  );
}
