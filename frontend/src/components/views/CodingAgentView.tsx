import { useCallback, useEffect, useRef, useState } from "react";
import type {
  BYKModelConfigInput,
  CodingSandboxStatus,
  CodingSessionView,
  CodingTurnEvent,
} from "../../api/coding";
import type { RepositorySnapshot } from "../../api/repositories";
import type { WorkspaceViewProps } from "../../app/extensions";
import { ErrorNotice, QuietStatus } from "../Notice";

const STACK_PRESETS = [
  { value: "", label: "Автоопределение (по репозиторию или Python)" },
  { value: "python", label: "Python (FastAPI / pytest)" },
  { value: "typescript node", label: "TypeScript / Node.js" },
  { value: "go", label: "Go" },
  { value: "java", label: "Java (Maven / Gradle)" },
  { value: "rust", label: "Rust (Cargo)" },
];

const VERDICT_LABEL: Record<string, string> = {
  PASS: "PASS — подтверждено",
  PASS_WITH_LIMITATIONS: "PASS WITH LIMITATIONS — с честными ограничениями",
  CHANGES_REQUESTED: "CHANGES REQUESTED — нужны исправления",
  REJECTED_CHEATING: "REJECTED CHEATING — выявлено нарушение проверок",
};

function buildByk(
  enabled: boolean,
  baseUrl: string,
  model: string,
  apiKey: string,
  apiMode: "responses" | "chat_completions",
): BYKModelConfigInput | undefined {
  if (!enabled) return undefined;
  const out: BYKModelConfigInput = {
    provider: "openai_compatible",
    api_mode: apiMode,
  };
  if (baseUrl.trim()) out.base_url = baseUrl.trim();
  if (model.trim()) out.model = model.trim();
  if (apiKey.trim()) out.api_key = apiKey.trim();
  return out;
}

export function CodingAgentView({ context }: WorkspaceViewProps) {
  const api = context.api.coding;
  const version = context.version;
  const sessionId = context.session.id;

  const [sessions, setSessions] = useState<CodingSessionView[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [snapshots, setSnapshots] = useState<RepositorySnapshot[]>([]);
  const [sandboxStatus, setSandboxStatus] = useState<CodingSandboxStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);

  // Create session form
  const [snapshotId, setSnapshotId] = useState<string>("");
  const [stackPreset, setStackPreset] = useState<string>("");
  const [customStack, setCustomStack] = useState<string>("");
  const [creating, setCreating] = useState(false);

  // Interactive turn chat
  const [prompt, setPrompt] = useState("Реализуй модель строго по Spec Bundle, добавь тонкий драйвер proveryalka-conformance/1.0 (stdio-jsonl-v1), напиши тесты и прогони проверки.");
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [liveEvents, setLiveEvents] = useState<CodingTurnEvent[]>([]);
  const streamAbort = useRef<AbortController | null>(null);

  // Optional BYK overrides (in-memory only, never persisted)
  const [showByk, setShowByk] = useState(false);
  const [coderBykEnabled, setCoderBykEnabled] = useState(false);
  const [coderBaseUrl, setCoderBaseUrl] = useState("");
  const [coderModel, setCoderModel] = useState("");
  const [coderApiKey, setCoderApiKey] = useState("");
  const [coderApiMode, setCoderApiMode] = useState<"responses" | "chat_completions">("responses");

  const [judgeBykEnabled, setJudgeBykEnabled] = useState(false);
  const [judgeBaseUrl, setJudgeBaseUrl] = useState("");
  const [judgeModel, setJudgeModel] = useState("");
  const [judgeApiKey, setJudgeApiKey] = useState("");
  const [judgeApiMode, setJudgeApiMode] = useState<"responses" | "chat_completions">("responses");

  // Diff + Judge + PR
  const [diffText, setDiffText] = useState<string | null>(null);
  const [judging, setJudging] = useState(false);
  const [showPrForm, setShowPrForm] = useState(false);
  const [prRemoteUrl, setPrRemoteUrl] = useState("");
  const [prToken, setPrToken] = useState("");
  const [prBranch, setPrBranch] = useState("");
  const [prTitle, setPrTitle] = useState("");
  const [prDraft, setPrDraft] = useState(true);
  const [publishing, setPublishing] = useState(false);
  const [prResult, setPrResult] = useState<string | null>(null);

  const selected = sessions.find((s) => s.coding_session_id === selectedId) ?? sessions[0] ?? null;

  const reload = useCallback(async () => {
    if (!api) return;
    setLoading(true);
    setError(null);
    try {
      const [list, sb] = await Promise.all([
        api.listSessions(sessionId),
        api.sandboxStatus("python").catch(() => null),
      ]);
      setSessions(list);
      if (sb) setSandboxStatus(sb);
      setSelectedId((prev) => (prev && list.some((x) => x.coding_session_id === prev) ? prev : list[0]?.coding_session_id ?? null));
      if (context.api.repositories) {
        const snaps = await context.api.repositories.list(sessionId).catch(() => []);
        setSnapshots(snaps);
      }
    } catch (err) {
      setError(err);
    } finally {
      setLoading(false);
    }
  }, [api, context.api.repositories, sessionId]);

  useEffect(() => {
    void reload();
    return () => {
      streamAbort.current?.abort();
    };
  }, [reload]);

  useEffect(() => {
    if (!selected) return;
    if (selected.remote_url && !prRemoteUrl) setPrRemoteUrl(selected.remote_url);
    if (!prBranch) setPrBranch(`proveryalka/v${selected.model_ref.version_number}-${selected.coding_session_id.slice(3, 9)}`);
    setPrDraft(selected.verification_summary.recommended_pr_draft);
  }, [selected?.coding_session_id]);

  if (!api || !version) {
    return (
      <div className="view">
        <p className="muted">Сначала постройте версию модели, чтобы запустить кодинг-агента и Judge.</p>
      </div>
    );
  }

  const onCreateSession = async () => {
    setCreating(true);
    setError(null);
    try {
      const targetStack = (customStack.trim() || stackPreset.trim()) || undefined;
      const created = await api.createSession(sessionId, {
        model_id: version.model_id,
        version_number: version.number,
        snapshot_id: snapshotId || undefined,
        target_stack: targetStack,
      });
      setSessions((prev) => [created, ...prev]);
      setSelectedId(created.coding_session_id);
      setDiffText(null);
      setPrResult(null);
    } catch (err) {
      setError(err);
    } finally {
      setCreating(false);
    }
  };

  const onSendTurn = async () => {
    if (!selected || !prompt.trim()) return;
    setError(null);
    setLiveEvents([]);
    streamAbort.current?.abort();
    const ac = new AbortController();
    streamAbort.current = ac;
    try {
      const started = await api.startTurn(selected.coding_session_id, {
        message: prompt.trim(),
        llm_config: buildByk(coderBykEnabled, coderBaseUrl, coderModel, coderApiKey, coderApiMode),
      });
      setActiveTurnId(started.turn_id);
      setPrompt("");
      for await (const ev of api.streamTurnEvents(selected.coding_session_id, started.turn_id, 0, ac.signal)) {
        setLiveEvents((prev) => [...prev.slice(-40), ev]);
        if (ev.type === "turn_finished") break;
      }
      const fresh = await api.getSession(selected.coding_session_id);
      setSessions((prev) => prev.map((s) => (s.coding_session_id === fresh.coding_session_id ? fresh : s)));
      const diff = await api.getDiff(selected.coding_session_id).catch(() => null);
      if (diff) setDiffText(diff.diff);
    } catch (err) {
      if (!ac.signal.aborted) setError(err);
    } finally {
      setActiveTurnId(null);
    }
  };

  const onCancelTurn = async () => {
    if (!selected || !activeTurnId) return;
    try {
      await api.cancelTurn(selected.coding_session_id, activeTurnId);
    } catch (err) {
      setError(err);
    }
  };

  const onLoadDiff = async () => {
    if (!selected) return;
    setError(null);
    try {
      const res = await api.getDiff(selected.coding_session_id);
      setDiffText(res.diff || "(нет изменений)");
    } catch (err) {
      setError(err);
    }
  };

  const onRunJudge = async () => {
    if (!selected) return;
    setJudging(true);
    setError(null);
    try {
      await api.runJudge(selected.coding_session_id, {
        llm_config: buildByk(judgeBykEnabled, judgeBaseUrl, judgeModel, judgeApiKey, judgeApiMode),
      });
      const fresh = await api.getSession(selected.coding_session_id);
      setSessions((prev) => prev.map((s) => (s.coding_session_id === fresh.coding_session_id ? fresh : s)));
    } catch (err) {
      setError(err);
    } finally {
      setJudging(false);
    }
  };

  const onPublishPr = async () => {
    if (!selected || !prRemoteUrl.trim() || !prToken.trim() || !prBranch.trim()) return;
    setPublishing(true);
    setError(null);
    setPrResult(null);
    try {
      const res = await api.publishPr(selected.coding_session_id, {
        remote_url: prRemoteUrl.trim(),
        token: prToken.trim(),
        branch: prBranch.trim(),
        pr_title: prTitle.trim() || undefined,
        create_pr: true,
        draft: prDraft,
      });
      setPrToken(""); // токен не удерживаем в состоянии
      setPrResult(res.pr_url || res.review_url);
      const fresh = await api.getSession(selected.coding_session_id);
      setSessions((prev) => prev.map((s) => (s.coding_session_id === fresh.coding_session_id ? fresh : s)));
    } catch (err) {
      setError(err);
    } finally {
      setPublishing(false);
    }
  };

  return (
    <div className="view" style={{ display: "flex", flexDirection: "column", gap: "1rem" }}>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "1rem", flexWrap: "wrap" }}>
        <div>
          <h2 style={{ margin: 0 }}>Кодинг-агент + независимый CodeJudge</h2>
          <p className="muted small" style={{ margin: "0.25rem 0 0" }}>
            Реализация в любой стек или прикреплённый репозиторий по неизменяемому Spec Bundle (v{version.number}).
            Детерминированный шаблон Python остаётся во вкладке «Код».
          </p>
        </div>
        <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
          <a
            className="button button--small button--ghost"
            href={api.specBundleZipUrl(version.model_id, version.number)}
            download
          >
            Скачать Spec Bundle (.zip)
          </a>
          <button type="button" className="button button--small button--ghost" onClick={() => setShowByk((v) => !v)}>
            {showByk ? "Скрыть BYK" : "Настройки BYK"}
          </button>
        </div>
      </header>

      {sandboxStatus && (
        <div className="notice" style={{ padding: "0.6rem 0.85rem", fontSize: "0.875rem" }}>
          <strong>Песочница ({sandboxStatus.provider}):</strong>{" "}
          {sandboxStatus.capabilities.available
            ? `доступна (${sandboxStatus.capabilities.tier}, образ ${sandboxStatus.capabilities.image})`
            : `${sandboxStatus.capabilities.tier} — ${sandboxStatus.capabilities.reason ?? "недоступна (код на хосте не запускается, TLC работает)"}`}
        </div>
      )}

      {error !== null && <ErrorNotice error={error} title="Ошибка кодинг-агента" />}

      {showByk && (
        <section className="card" style={{ padding: "0.85rem", display: "grid", gap: "0.75rem", gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))" }}>
          <fieldset style={{ border: "1px solid var(--border)", borderRadius: 8, padding: "0.75rem" }}>
            <legend className="small">BYK для Кодинг-агента (не сохраняется на сервере)</legend>
            <label style={{ display: "flex", gap: "0.5rem", alignItems: "center", marginBottom: "0.5rem" }}>
              <input type="checkbox" checked={coderBykEnabled} onChange={(e) => setCoderBykEnabled(e.target.checked)} />
              Использовать свой ключ/модель
            </label>
            {coderBykEnabled && (
              <div style={{ display: "grid", gap: "0.4rem" }}>
                <input placeholder="Base URL (https://...)" value={coderBaseUrl} onChange={(e) => setCoderBaseUrl(e.target.value)} />
                <input placeholder="Model ID" value={coderModel} onChange={(e) => setCoderModel(e.target.value)} />
                <input type="password" placeholder="API Key (в памяти запроса)" value={coderApiKey} onChange={(e) => setCoderApiKey(e.target.value)} />
                <select value={coderApiMode} onChange={(e) => setCoderApiMode(e.target.value as "responses" | "chat_completions")}>
                  <option value="responses">OpenAI Responses API</option>
                  <option value="chat_completions">OpenAI Chat Completions API</option>
                </select>
              </div>
            )}
          </fieldset>

          <fieldset style={{ border: "1px solid var(--border)", borderRadius: 8, padding: "0.75rem" }}>
            <legend className="small">BYK для независимого Judge (отдельная модель)</legend>
            <label style={{ display: "flex", gap: "0.5rem", alignItems: "center", marginBottom: "0.5rem" }}>
              <input type="checkbox" checked={judgeBykEnabled} onChange={(e) => setJudgeBykEnabled(e.target.checked)} />
              Отдельная модель/ключ для Judge
            </label>
            {judgeBykEnabled && (
              <div style={{ display: "grid", gap: "0.4rem" }}>
                <input placeholder="Base URL (https://...)" value={judgeBaseUrl} onChange={(e) => setJudgeBaseUrl(e.target.value)} />
                <input placeholder="Judge Model ID" value={judgeModel} onChange={(e) => setJudgeModel(e.target.value)} />
                <input type="password" placeholder="Judge API Key" value={judgeApiKey} onChange={(e) => setJudgeApiKey(e.target.value)} />
                <select value={judgeApiMode} onChange={(e) => setJudgeApiMode(e.target.value as "responses" | "chat_completions")}>
                  <option value="responses">OpenAI Responses API</option>
                  <option value="chat_completions">OpenAI Chat Completions API</option>
                </select>
              </div>
            )}
          </fieldset>
        </section>
      )}

      {/* New coding session */}
      <section className="card" style={{ padding: "0.85rem", display: "grid", gap: "0.6rem" }}>
        <div style={{ display: "flex", gap: "0.6rem", flexWrap: "wrap", alignItems: "center" }}>
          <select value={snapshotId} onChange={(e) => setSnapshotId(e.target.value)} aria-label="Репозиторий-основа">
            <option value="">С нуля (on-demand проект)</option>
            {snapshots.map((snap) => (
              <option key={snap.id} value={snap.id}>
                Репо: {snap.remote_url} ({snap.commit_sha.slice(0, 7)})
              </option>
            ))}
          </select>
          <select value={stackPreset} onChange={(e) => setStackPreset(e.target.value)} aria-label="Целевой стек">
            {STACK_PRESETS.map((p) => (
              <option key={p.value} value={p.value}>{p.label}</option>
            ))}
          </select>
          <input
            placeholder="Или свободный стек (напр. Kotlin + Spring)"
            value={customStack}
            onChange={(e) => setCustomStack(e.target.value)}
            style={{ minWidth: 220 }}
          />
          <button type="button" className="button button--primary" disabled={creating} onClick={() => void onCreateSession()}>
            {creating ? "Создаю сессию…" : "Новая кодинг-сессия"}
          </button>
        </div>

        {sessions.length > 0 && (
          <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap", alignItems: "center" }}>
            <span className="muted small">Сессии:</span>
            {sessions.map((s) => (
              <button
                key={s.coding_session_id}
                type="button"
                className={`button button--small ${selected?.coding_session_id === s.coding_session_id ? "button--primary" : "button--ghost"}`}
                onClick={() => { setSelectedId(s.coding_session_id); setDiffText(null); }}
              >
                v{s.model_ref.version_number} · {s.target_stack} · {s.diff_stat.total_changed} файл.
              </button>
            ))}
          </div>
        )}
      </section>

      {loading && !selected && <QuietStatus busy>Загрузка кодинг-сессий</QuietStatus>}

      {selected && (
        <>
          {/* Verification Ledger summary */}
          <section className="card" style={{ padding: "0.85rem", display: "grid", gap: "0.5rem" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "0.5rem" }}>
              <strong>Матрица верификации ({selected.verification_summary.capability_tier})</strong>
              <span className="muted small">
                tree: <code>{selected.workspace_tree_hash.slice(0, 12)}</code> · stack: <code>{selected.target_stack}</code>
              </span>
            </div>
            <div style={{ display: "flex", gap: "0.6rem", flexWrap: "wrap", fontSize: "0.875rem" }}>
              <span>TLC: <strong>{selected.verification_summary.verified_formally ? "verified_formally" : selected.verification_summary.tlc_state}</strong></span>
              <span>·</span>
              <span>Оракул: <strong>{selected.verification_summary.conformance_verdict}</strong></span>
              <span>·</span>
              <span>
                Эмпирически: <strong>{selected.verification_summary.empirical_passed_count} ok / {selected.verification_summary.empirical_failed_count} fail</strong>
                {selected.verification_summary.stale_receipts_count > 0 && ` (${selected.verification_summary.stale_receipts_count} stale)`}
              </span>
              <span>·</span>
              <span>Ограничения среды: <strong>{selected.limitations.length}</strong></span>
            </div>

            {selected.limitations.length > 0 && (
              <ul className="small" style={{ margin: "0.25rem 0 0", paddingLeft: "1.2rem" }}>
                {selected.limitations.map((lim) => (
                  <li key={lim.limitation_id}>
                    <code>{lim.category}</code> ({lim.scope}): {lim.reason}
                  </li>
                ))}
              </ul>
            )}

            <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginTop: "0.25rem" }}>
              <button type="button" className="button button--small" onClick={() => void onLoadDiff()}>
                Показать diff ({selected.diff_stat.total_changed})
              </button>
              <button
                type="button"
                className="button button--small button--primary"
                disabled={judging || selected.diff_stat.total_changed === 0}
                onClick={() => void onRunJudge()}
              >
                {judging ? "Judge проверяет…" : "Запустить независимый CodeJudge"}
              </button>
              <button
                type="button"
                className="button button--small button--ghost"
                disabled={selected.diff_stat.total_changed === 0}
                onClick={() => setShowPrForm((v) => !v)}
              >
                {selected.pr_url ? "Обновить PR/MR" : "Создать PR/MR"}
              </button>
              {selected.pr_url && (
                <a className="button button--small button--ghost" href={selected.pr_url} target="_blank" rel="noreferrer">
                  Открыть PR/MR ↗
                </a>
              )}
            </div>
          </section>

          {/* Interactive correction chat */}
          <section className="card" style={{ padding: "0.85rem", display: "flex", flexDirection: "column", gap: "0.6rem" }}>
            <strong>Интерактивный чат реализации и корректировок</strong>
            {selected.turns.length === 0 && (
              <p className="muted small" style={{ margin: 0 }}>
                Отправьте задачу агенту: он прочитает Spec Bundle, реализует код под выбранный стек/репозиторий, прогонит оракул и тесты.
              </p>
            )}
            <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem", maxHeight: 340, overflowY: "auto" }}>
              {selected.turns.map((t) => (
                <div key={t.turn_id} style={{ borderLeft: "2px solid var(--border)", paddingLeft: "0.75rem" }}>
                  <div className="small"><strong>Вы:</strong> {t.user_message}</div>
                  {t.assistant_reply && (
                    <div className="small" style={{ marginTop: "0.25rem", whiteSpace: "pre-wrap" }}>
                      <strong>Агент ({t.status}):</strong> {t.assistant_reply}
                    </div>
                  )}
                  {t.error_message && (
                    <div className="small" style={{ color: "var(--danger, #c43)", marginTop: "0.25rem" }}>
                      Ошибка ({t.error_code}): {t.error_message}
                    </div>
                  )}
                </div>
              ))}
            </div>

            {liveEvents.length > 0 && (
              <div className="small muted" style={{ fontFamily: "monospace", maxHeight: 120, overflowY: "auto", background: "var(--surface-2, rgba(0,0,0,0.04))", padding: "0.5rem", borderRadius: 6 }}>
                {liveEvents.map((ev) => (
                  <div key={ev.id}>
                    [{ev.type}] {JSON.stringify(ev.data).slice(0, 160)}
                  </div>
                ))}
              </div>
            )}

            <div style={{ display: "flex", gap: "0.5rem" }}>
              <textarea
                rows={2}
                style={{ flex: 1 }}
                placeholder="Попросите реализовать фичу, поправить замечание Judge или адаптировать под паттерн репо…"
                value={prompt}
                disabled={Boolean(activeTurnId)}
                onChange={(e) => setPrompt(e.target.value)}
              />
              {activeTurnId ? (
                <button type="button" className="button" onClick={() => void onCancelTurn()}>Остановить</button>
              ) : (
                <button type="button" className="button button--primary" disabled={!prompt.trim()} onClick={() => void onSendTurn()}>
                  Отправить
                </button>
              )}
            </div>
          </section>

          {/* CodeJudge verdict */}
          {selected.latest_judge && (
            <section className="card" style={{ padding: "0.85rem", display: "grid", gap: "0.5rem" }}>
              <div style={{ display: "flex", justifyContent: "space-between", flexWrap: "wrap", gap: "0.5rem" }}>
                <strong>Вердикт CodeJudge: {VERDICT_LABEL[selected.latest_judge.verdict] ?? selected.latest_judge.verdict}</strong>
                <span className="muted small">
                  {selected.latest_judge.model_label} · trust: <code>{selected.latest_judge.receipt_trust}</code>
                </span>
              </div>
              <p className="small" style={{ margin: 0 }}>{selected.latest_judge.summary}</p>
              <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }} className="small">
                {Object.entries(selected.latest_judge.anti_cheat_checks).map(([k, v]) => (
                  <span key={k} style={{ padding: "0.15rem 0.45rem", borderRadius: 4, border: "1px solid var(--border)" }}>
                    {k}: <strong>{v.status}</strong>
                  </span>
                ))}
              </div>
              {selected.latest_judge.findings.length > 0 && (
                <ul className="small" style={{ margin: 0, paddingLeft: "1.2rem" }}>
                  {selected.latest_judge.findings.map((f, idx) => (
                    <li key={idx}>
                      <strong>[{f.severity}]</strong> <code>{f.file}:{f.start_line}</code> ({f.category}): {f.mechanism}{" "}
                      <span className="muted">→ {f.recommendation}</span>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}

          {/* Publish PR/MR */}
          {showPrForm && (
            <section className="card" style={{ padding: "0.85rem", display: "grid", gap: "0.5rem" }}>
              <strong>Публикация PR / MR (GitHub / GitLab)</strong>
              <input placeholder="URL репозитория (https://github.com/org/repo)" value={prRemoteUrl} onChange={(e) => setPrRemoteUrl(e.target.value)} />
              <input type="password" placeholder="Персональный токен (не сохраняется)" value={prToken} onChange={(e) => setPrToken(e.target.value)} />
              <input placeholder="Ветка (напр. proveryalka/order-v1)" value={prBranch} onChange={(e) => setPrBranch(e.target.value)} />
              <input placeholder="Заголовок PR (опционально)" value={prTitle} onChange={(e) => setPrTitle(e.target.value)} />
              <label className="small" style={{ display: "flex", gap: "0.5rem", alignItems: "center" }}>
                <input type="checkbox" checked={prDraft} onChange={(e) => setPrDraft(e.target.checked)} />
                Создать как Draft PR (рекомендуется при ограничениях песочницы/TLC)
              </label>
              <div>
                <button
                  type="button"
                  className="button button--primary"
                  disabled={publishing || !prRemoteUrl.trim() || !prToken.trim() || !prBranch.trim()}
                  onClick={() => void onPublishPr()}
                >
                  {publishing ? "Публикую PR…" : "Опубликовать изменения и PR"}
                </button>
              </div>
              {prResult && (
                <p className="small" style={{ margin: 0 }}>
                  Готово: <a href={prResult} target="_blank" rel="noreferrer">{prResult}</a>
                </p>
              )}
            </section>
          )}

          {/* Diff preview */}
          {diffText !== null && (
            <section className="card" style={{ padding: "0.85rem" }}>
              <strong>Diff ({selected.diff_stat.changed_files.join(", ") || "без изменений"})</strong>
              <pre style={{ maxHeight: 360, overflow: "auto", fontSize: "0.78rem", marginTop: "0.5rem" }}>{diffText}</pre>
            </section>
          )}
        </>
      )}
    </div>
  );
}
