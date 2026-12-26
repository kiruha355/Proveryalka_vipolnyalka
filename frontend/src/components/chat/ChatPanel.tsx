import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useCore } from "../../app/core";
import { hasWorkspaceView } from "../../app/extensions";
import type { WorkspaceContextValue } from "../../app/workspace";
import { describeCode } from "../../api/errors";
import { isTerminal, type FileContextRef, type Question } from "../../api/types";
import { RUN_STATE } from "../../domain/status";
import { boundResults } from "../../domain/checkHistory";
import { loadLocal, updateLocal, type DraftImageAttachment } from "../../state/persist";
import { ErrorNotice, QuietStatus } from "../Notice";
import { Composer, type ComposerHandle } from "./Composer";
import { AgentBlock, AnalysisEntry, CheckCard, clock, UserBubble, QuestionCard, assumptionReply } from "./entries";
import { Stop, Doc, Code } from "../icons";
import { MessageText } from "./MessageText";
import { AgentTrace } from "./AgentTrace";
import type { AgentRunView } from "../../state/types";
import { DemoAnswers } from "./DemoAnswers";
import { ImageSourceLink } from "../images/ImageCitation";
import { repositoryCommit } from "../repositories/RepositoryCitation";
import { SourceMessage } from "./SourceMessage";
import { SkippedFiles } from "../SkippedFiles";
import { SessionImages, useSessionImages } from "../images/SessionImages";
import "./conversation.css";

interface Props {
  context: WorkspaceContextValue;
  fileContext: FileContextRef | null;
  onClearFile(): void;
  replyQuestionId: string | null;
  onReply(questionId: string | null): void;
  composerRef: React.RefObject<ComposerHandle | null>;
  repositoryAction?: ReactNode;
  codeChat?: boolean;
  onChatChange?(chat: "tz" | "code"): void;
  codingHostRef?: React.Ref<HTMLDivElement>;
}

export function ChatPanel({ fileContext, onClearFile, context, replyQuestionId, onReply, composerRef, repositoryAction, codeChat, onChatChange, codingHostRef }: Props) {
  const core = useCore();
  const { workspace, history } = core;
  const { api, capabilities, session } = context;
  const images = useSessionImages(api, session.id, Boolean(capabilities.images));
  const [draft, setDraft] = useState(() => loadLocal(api, session.id).draft);
  const draftRevRef = useRef(loadLocal(api, session.id).draftRevision ?? 0);
  const [attachedImage, setAttachedImage] = useState<DraftImageAttachment | null>(() => loadLocal(api, session.id).draftImageAttachment ?? null);
  const attachedImageRef = useRef(attachedImage);
  attachedImageRef.current = attachedImage;
  const fileContextRef = useRef(fileContext);
  fileContextRef.current = fileContext;
  const replyQuestionIdRef = useRef(replyQuestionId);
  replyQuestionIdRef.current = replyQuestionId;
  const list = useRef<HTMLOListElement>(null);
  const followLatest = useRef(true);
  const lastScroll = useRef(0);
  const active = workspace.activeAgentRun;
  const pending = history?.pending ?? null;
  const last = workspace.lastAgentRun;
  const allowDocuments = capabilities.documents && (capabilities.sourceAttachments || workspace.dialogue?.status === "not_started");
  const analyzedDocuments = new Set<string>();
  for (const entry of workspace.dialogue?.entries ?? []) {
    if (entry.status === "discarded") continue;
    if (entry.source_id) analyzedDocuments.add(entry.source_id);
    if (entry.attachment_source_id) analyzedDocuments.add(entry.attachment_source_id);
  }
  const pendingDocuments = workspace.upload.documents.filter((document) => !analyzedDocuments.has(document.id));
  const { selectedId } = workspace.upload;
  const attachedDocument = attachedImage || fileContext || !allowDocuments ? null
    : selectedId === undefined ? pendingDocuments.at(-1) : pendingDocuments.find(document => document.id === selectedId);

  const setDraftPersist = (value: string) => {
    draftRevRef.current += 1;
    setDraft(value);
    updateLocal(api, session.id, (local) => ({ ...local, draft: value, draftRevision: draftRevRef.current }));
  };

  const setAttachedImagePersist = (value: DraftImageAttachment | null) => {
    attachedImageRef.current = value;
    setAttachedImage(value);
    updateLocal(api, session.id, (local) => ({ ...local, draftImageAttachment: value }));
  };

  const openQuestions = (workspace.dialogue?.questions ?? history?.dialogue?.questions ?? []).filter((q) => q.status === "open");
  const replyQuestion = openQuestions.find((q) => q.id === replyQuestionId) ?? null;

  // A version chosen in the workspace or edited in the graph becomes the base of the next message.
  const currentVersionId = workspace.dialogue?.model?.version_id;
  const base = capabilities.sourceAttachments && !fileContext && !replyQuestion && currentVersionId
    && context.version && context.version.id !== currentVersionId ? context.version : null;

  const scrollToOpenQuestion = () => {
    const target = list.current?.querySelector<HTMLElement>('[data-question-open="true"]');
    target?.scrollIntoView({ block: "start" });
  };

  // Measure before more messages arrive. A long reply can be taller than the viewport.
  const completed = workspace.checks.filter(check => check.results?.length || check.resultsError).length;
  useLayoutEffect(() => {
    const el = list.current?.parentElement;
    if (!el) return;
    const scroll = () => {
      if (!followLatest.current || !el.clientHeight) return;
      el.scrollTop = el.scrollHeight;
      lastScroll.current = el.scrollTop;
    };
    scroll();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(scroll);
    observer.observe(el);
    return () => observer.disconnect();
  }, [history?.entries.length, workspace.checks.length, completed, workspace.agentRuns.length,
    context.versions.length, active?.events.length, codeChat]);

  const answer = (question: Question, prefill: string | null) => {
    if (question.assumption) {
      const current = [assumptionReply(question, true), assumptionReply(question, false)].find(text => draft.includes(text));
      if (current) {
        setDraftPersist(draft.replace(current, () => prefill ?? "").trim());
        composerRef.current?.focus();
        return;
      }
    }
    // One message can answer several questions. It then names each of them and is not bound to a single one.
    const named = (item: Question) => draft.includes(item.text) || Boolean(item.assumption && draft.includes(item.assumption));
    const other = openQuestions.find((item) => item.id !== question.id && (item.id === replyQuestionId || named(item)));
    if (draft.trim() && other) {
      const written = other.id === replyQuestionId && !named(other) ? `На вопрос «${other.text}»: ${draft.trim()}` : draft.trim();
      if (!named(question)) setDraftPersist(`${written}\n\n${prefill ?? `На вопрос «${question.text}»: `}`);
      onReply(null);
      composerRef.current?.focus();
      return;
    }
    onReply(capabilities.questionId ? question.id : null);
    if (prefill !== null) composerRef.current?.prefill(prefill);
    else composerRef.current?.focus();
  };

  const sendDraft = async (send: () => Promise<boolean>, revision: number | undefined, clearImage = false) => {
    const sentFile = fileContext;
    const sentReplyId = replyQuestionId;
    const sentImage = attachedImage;
    if (await send()) {
      if (clearImage && attachedImageRef.current === sentImage) setAttachedImagePersist(null);
      if (draftRevRef.current === revision
        && fileContextRef.current === sentFile && replyQuestionIdRef.current === sentReplyId) {
        setDraftPersist("");
        onClearFile();
        onReply(null);
      }
    }
  };

  const submit = () => {
    if (workspace.upload.uploading) return;
    const text = draft.trim();
    const revision = draftRevRef.current;
    if (attachedImage) {
      void sendDraft(
        () => workspace.useImageAnalysis(attachedImage.sourceId, attachedImage.analysisId, `Изображение ${attachedImage.filename}`, {
          text,
          questionId: replyQuestion?.id ?? null,
          baseVersionId: base?.id ?? null,
          draftRevision: revision,
        }),
        revision,
        true,
      );
      return;
    }
    if (attachedDocument && allowDocuments) {
      if (text) {
        void sendDraft(
          () => workspace.sendMessage(text, replyQuestion?.id ?? null, null, revision, base?.id, attachedDocument.id),
          revision,
        );
      } else {
        void workspace.analyzeDocument(attachedDocument, base?.id);
      }
      return;
    }
    if (text) void sendDraft(() => workspace.sendMessage(text, fileContext ? null : replyQuestion?.id ?? null, fileContext, revision, base?.id), revision);
  };

  const retryOutbox = () => {
    const outbox = workspace.send.outbox;
    const sameImage = Boolean(outbox?.imageAnalysis && attachedImage
      && outbox.imageAnalysis.sourceId === attachedImage.sourceId
      && outbox.imageAnalysis.analysisId === attachedImage.analysisId);
    const fromComposer = !!outbox && !outbox.autoSend && !outbox.sourceOnly && !outbox.pendingRetry
      && (!outbox.imageAnalysis || sameImage)
      && (outbox.imageAnalysis && !outbox.imageAnalysis.withText ? draft.trim() === "" : outbox.text === draft.trim())
      && outbox.questionId === replyQuestionId
      && JSON.stringify(outbox.fileContext ?? null) === JSON.stringify(fileContext);
    void sendDraft(workspace.retryOutbox, fromComposer ? outbox.draftRevision : undefined, sameImage);
  };
  const needsManualSend = workspace.send.outbox && !workspace.send.outbox.autoSend && !workspace.send.sending;

  let blocked: string | null = null;
  if (!capabilities.agent) blocked = capabilities.adapter === "demo" ? "Записанные данные: агент не вызывается." : "Агент не настроен. Проверьте подключение.";
  else if (!workspace.detail.data && selectedId) blocked = workspace.detail.error ? "Не удалось восстановить вложение." : "Загрузка вложения…";
  else if (active) blocked = "Агент ещё работает в этой сессии.";
  else if (workspace.send.outbox) blocked = "Повторите или отмените неотправленное сообщение.";
  else if (pending) blocked = "Повторите или отмените незавершённый разбор.";
  else if (history?.dialogue?.status === "limit_reached" && !fileContext) blocked = "Лимит уточняющих раундов исчерпан. Начните новый чат с уточнённым описанием.";

  const fileLink = (ref?: FileContextRef | null) => {
    if (!ref) return null;
    const label = `Файл ${ref.path} · версия ${ref.version_number ?? ref.version_id}`;
    const open = context.openGeneratedFile;
    return open && hasWorkspaceView("files")
      ? <button type="button" className="text-link small" onClick={() => open(ref)}>{label}</button>
      : <span className="small">{label}</span>;
  };
  const trace = (view: AgentRunView, action?: ReactNode) => <AgentTrace key={view.runId} trace={{
    runId: view.runId, run: view.run, events: view.events,
    createdAt: view.trace?.created_at, finishedAt: view.trace?.finished_at,
    eventsTruncated: view.trace?.events_truncated, stream: view.stream, cancelRequested: view.cancelRequested,
  }} action={action}/>;
  // Chronological timeline of dialogue entries and checks.
  const items: { at: string; node: ReactNode; key: string; after?: string;
    report?: { versionId: string; statuses: Map<string, string> } }[] = [];
  for (const entry of history?.entries ?? []) {
    if (entry.kind === "user") {
      const isPending = entry.status === "pending" && !active;
      const failure = isPending && last && last.text === entry.text && last.run && isTerminal(last.run.state) ? last.failure : null;
      const material = <SourceMessage text={entry.text}
        document={workspace.upload.documents.find((item) => item.id === entry.sourceId)} />;
      const content = entry.sourceId && capabilities.images
        ? <ImageSourceLink sourceId={entry.sourceId} fallback={material} />
        : material;
      const attachedDoc = entry.attachmentSourceId
        ? workspace.upload.documents.find((item) => item.id === entry.attachmentSourceId)
        : undefined;
      const commit = entry.attachmentSourceId && !attachedDoc
        ? repositoryCommit(workspace.detail.data?.sources.find(s => s.id === entry.attachmentSourceId)?.text ?? "")
        : undefined;
      items.push({
        at: entry.createdAt, key: entry.key,
        node: (
          <UserBubble key={entry.key} text={content} time={clock(entry.createdAt)}>
            {attachedDoc && (
              <p className="msg__note">Файл {attachedDoc.filename}</p>
            )}
            {commit && <p className="msg__note">Репозиторий · {commit.slice(0, 12)}</p>}
            {!attachedDoc && !commit && entry.attachmentSourceId && capabilities.images && (
              <p className="msg__note"><ImageSourceLink sourceId={entry.attachmentSourceId} fallback="Прикреплённый материал" /></p>
            )}
            {fileLink(entry.fileContext)}
            {capabilities.adapter === "demo" && !session.recording_label && <p className="msg__note">Исходный текст записанного примера</p>}
            {entry.status === "discarded" && <p className="msg__note">Сообщение отменено и не разобрано</p>}
            {isPending && (
              <div className="msg__note msg__note--pending">
                <span>
                  {failure?.code === "CANCELLED" || last?.run?.state === "cancelled"
                    ? "Анализ остановлен до ответа"
                    : `Не разобрано${failure ? `: ${describeCode(failure.code) ?? failure.code}` : ""}`}
                </span>

              </div>
            )}
          </UserBubble>
        ),
      });
    } else if (entry.kind === "analysis") {
      items.push({
        at: entry.createdAt, key: entry.key,
        node: (
          <AnalysisEntry key={entry.key} state={entry.state} isLatest={entry.isLatest} time={clock(entry.createdAt)}
            versions={context.versions} context={context} replyQuestionId={replyQuestionId}
            canAnswer={capabilities.agent && !active && !pending} onAnswer={answer} />
        ),
      });
    } else if (entry.kind === "reply") {
      const runs = workspace.agentRuns.filter(run => run.trace?.reply_entry_id === entry.key);
      const proposal = runs.flatMap(run => run.proposed).at(-1);
      const model = context.versions.find(version => version.id === proposal?.version_id);
      const result = <MessageText text={entry.text} />;
      items.push({at: entry.createdAt, key: entry.key, node: <AgentBlock key={entry.key} time={clock(entry.createdAt)}>
        {model && <button type="button" className="conversation-model" onClick={() => context.openLocation({
          modelId: model.model_id, version: model.number, view: "model",
          ...(model.id !== context.version?.id ? { check: undefined, property: undefined, step: undefined } : {}),
        })}>Модель · версия {model.number}
          <span>Действий {model.spec.transitions.length} · правил {model.spec.properties.length}</span>
        </button>}
        {model && entry.text.length > 240
          ? <details className="conversation-disclosure"><summary>Ответ агента</summary>{result}</details>
          : result}
        {fileLink(entry.fileContext)}
        {entry.questions.map(question => <QuestionCard key={question.id}
          question={history?.dialogue?.questions.find(q => q.id === question.id) ?? question}
          active={replyQuestionId === question.id} canAnswer={entry.isLatest && capabilities.agent && !active && !pending}
          onAnswer={answer}/>)}
        {runs.map(run => trace(run))}
      </AgentBlock>});
    } else if (entry.kind === "assistant_text") {
      items.push({ at: entry.createdAt, key: entry.key, node: <AgentBlock key={entry.key} time={clock(entry.createdAt)}><MessageText text={entry.text} /></AgentBlock> });
    } else if (entry.kind === "corrupt") {
      items.push({ at: entry.createdAt, key: entry.key, node: <AgentBlock key={entry.key}><p className="warn-text">Запись истории повреждена и не показана ({entry.wrapper}).</p></AgentBlock> });
    }
  }
  for (const run of workspace.agentRuns) {
    if (!run.run || !isTerminal(run.run.state)) continue;
    // Completed replies own their trace. A failed attempt belongs to its exact
    // persisted input, including retries of the same turn.
    if (run.trace?.reply_entry_id && history?.entries.some(entry => entry.key === run.trace?.reply_entry_id)) continue;
    if (!run.trace && run.events.length === 0) continue;
    const input = run.trace?.input_entry_id;
    items.push({key: `trace:${run.runId}`, at: run.trace?.created_at ?? run.startedAt,
      after: input && history?.entries.some(entry => entry.key === input) ? input : undefined,
      node: <AgentBlock key={`trace:${run.runId}`}>{trace(run)}</AgentBlock>});
  }
  for (const check of [...workspace.checks].reverse()) {
    const version = context.versions.find((v) => v.id === check.versionId);
    if (!version) continue;
    const results = check.run?.state === "completed" ? boundResults(check, version.id, version.spec_hash).own : [];
    items.push({
      at: check.startedAt ?? "", key: check.runId, after: check.afterEntryId,
      report: results.length ? { versionId: version.id, statuses: new Map(results.map(r => [r.property_id, r.status])) } : undefined,
      node: <CheckCard key={check.runId} check={check} version={version} context={context}
        modelName={(workspace.models.data?.length ?? 0) > 1 ? workspace.models.data?.find((g) => g.model.id === version.model_id)?.model.name : undefined}
        onCancel={() => void workspace.cancelCheck(check.runId)} />,
    });
  }
  // Keep the sub-millisecond order of server events when Date.parse rounds them to the same millisecond.
  const timeline = [
    ...items.filter((i) => i.at && !i.after).sort((a, b) => Date.parse(a.at) - Date.parse(b.at) || a.at.localeCompare(b.at)),
    ...items.filter((i) => !i.at && !i.after),
  ];

  const anchoredTimeline = timeline.flatMap(item => [item, ...items.filter(check => check.after === item.key)]);
  const visibleTimeline: ReactNode[] = [];
  for (let i = 0; i < anchoredTimeline.length; i++) {
    const first = anchoredTimeline[i]!;
    let end = i;
    // A rerun may hide a card only when it repeats every verdict on it.
    let current = first.report;
    while (current) {
      const next = anchoredTimeline[end + 1]?.report;
      if (next?.versionId !== current.versionId ||
          ![...current.statuses].every(([id, status]) => next.statuses.get(id) === status)) break;
      current = next;
      end++;
    }
    if (end > i) {
      visibleTimeline.push(<li key={`earlier-${first.key}`} className="conversation-history">
        <details><summary>Предыдущие проверки · {end - i}</summary>
          <ol className="timeline">{anchoredTimeline.slice(i, end).map(item => item.node)}</ol>
        </details>
      </li>);
      i = end;
    }
    visibleTimeline.push(anchoredTimeline[i]!.node);
  }

  const activeInHistory = active && (history?.entries.some(entry => entry.key === active.trace?.input_entry_id)
    || pending && pending.text === active.text);

  return (
    <section className="chat" aria-labelledby="chat-title">
      <header className="chat__header">
        <h1 id="chat-title" className="chat__title" title={session.title}>{session.title}</h1>
        {repositoryAction}
      </header>
      {onChatChange && <div className="chat-switch" role="group" aria-label="Получатель сообщения">
        <button type="button" aria-pressed={!codeChat} onClick={() => onChatChange("tz")}>
          <Doc size={16}/>Аналитик ТЗ
        </button>
        <button type="button" aria-pressed={codeChat} onClick={() => onChatChange("code")}>
          <Code size={16}/>Кодинг-агент
        </button>
      </div>}
      <div className="chat__thread chat__code" ref={codingHostRef} hidden={!codeChat} />
      <div className="chat__thread" hidden={codeChat}>
      {session.recording_label && <p className="recording-caption">{session.recording_label} · новые вызовы не выполняются</p>}
      <div className="chat__body" tabIndex={-1} onScroll={event => {
        const el = event.currentTarget;
        if (el.scrollHeight - el.scrollTop - el.clientHeight < 44) followLatest.current = true;
        else if (el.scrollTop < lastScroll.current - 1) followLatest.current = false;
        lastScroll.current = el.scrollTop;
      }}>
        {workspace.agentTraceHistory.error !== null && <ErrorNotice error={workspace.agentTraceHistory.error} title="Ход работы не загружен"
          action={<button type="button" className="button button--small" onClick={workspace.reloadAgentRuns}>Повторить</button>}/>}
        {workspace.agentTraceHistory.nextCursor !== null && <button type="button" className="button button--small button--ghost agent-trace-history"
          disabled={workspace.agentTraceHistory.loading} onClick={workspace.loadOlderAgentRuns}>Предыдущие запуски</button>}
        {workspace.detail.error !== null && !workspace.detail.data && (
          <ErrorNotice error={workspace.detail.error} title="История сессии не загружена"
            action={<button type="button" className="button button--small" onClick={workspace.reloadDetail}>Повторить</button>} />
        )}
        {workspace.detail.loading && !workspace.detail.data && <QuietStatus busy>Загрузка истории</QuietStatus>}
        {workspace.detail.data && timeline.length === 0 && !active && !workspace.send.outbox && (
          <div className="empty empty--chat">
            <h2 className="empty__title">С чего начнём?</h2>
            <p className="empty__text">Опишите поведение процесса: состояния, действия и что запрещено.</p>
          </div>
        )}
        <ol className="timeline" ref={list} aria-label="История диалога">
          {visibleTimeline}
          {active && (
            <>
              {!activeInHistory && active.text && <UserBubble text={active.text} time={clock(active.startedAt)} />}
              <AgentBlock>
                {trace(active, active.run && (active.run.state === "queued" || active.run.state === "running") ? (
                    <button type="button" className="button button--small button--ghost" onClick={() => void workspace.cancelAgent()} disabled={active.cancelRequested}>
                      <Stop size={13} /> Остановить
                    </button>
                  ) : undefined)}
                {active.stream.kind === "lost" && (
                  <ErrorNotice error={active.stream.error} title="Нет связи с ходом анализа"
                    action={<button type="button" className="button button--small" onClick={() => workspace.reconnect(active.runId)}>Переподключиться</button>} />
                )}
                {active.cancelError != null && <ErrorNotice error={active.cancelError} title="Не удалось остановить анализ" />}
                {active.delta && <MessageText text={active.delta}/>}
              </AgentBlock>
            </>
          )}
          {!active && last && !last.trace && last.events.length === 0 && last.run && last.run.state === "failed" && !pending && last.failure && (
            <AgentBlock>
              <p className="warn-text">Анализ не выполнен: {describeCode(last.failure.code) ?? last.failure.code}</p>
            </AgentBlock>
          )}
          {!active && last && !last.trace && last.events.length === 0 && last.run?.state === "cancelled" && !pending && (
            <AgentBlock><p className="quiet">{RUN_STATE.cancelled}</p></AgentBlock>
          )}
        </ol>
      </div>

      <div className="chat__footer">
        {(workspace.send.error !== null || needsManualSend) && (
          <ErrorNotice error={workspace.send.error} title={workspace.send.outbox ? "Не удалось подтвердить отправку" : "Сервер не принял сообщение"}
            action={workspace.send.outbox ? (
              <>
                <button type="button" className="button button--small" onClick={retryOutbox} disabled={workspace.send.sending}>Повторить отправку</button>
                <button type="button" className="button button--small button--ghost" onClick={workspace.discardOutbox}>Не повторять</button>
              </>
            ) : undefined} />
        )}
        {workspace.upload.error !== null && <ErrorNotice error={workspace.upload.error} title="Файл не загружен"
          action={workspace.upload.retry ? <button type="button" className="button button--small" onClick={workspace.upload.retry}>Повторить загрузку</button> : undefined} />}
        {pending && !active && !workspace.send.outbox && <div className="quiet">
          <button type="button" className="button button--small" disabled={workspace.send.sending} onClick={() => void workspace.retryPending()}>Повторить разбор</button>
          <button type="button" className="button button--small button--ghost" disabled={workspace.send.sending} onClick={() => void workspace.discardPending()}>Отменить разбор</button>
        </div>}
        {pendingDocuments.length > 1 && !attachedDocument && !attachedImage && !fileContext &&
          <span className="small muted">Можно прикрепить один файл</span>}
        {pendingDocuments.map(document => {
          const isAttached = attachedDocument?.id === document.id;
          return <div key={document.id} className="document-line conversation-attachment">
            <span>{document.filename}{isAttached && <small>прикреплён к сообщению</small>}</span>
            {allowDocuments && !attachedImage && !fileContext && (
              <button type="button" className="button button--small button--ghost"
                aria-label={`${isAttached ? "Открепить" : "Прикрепить"} ${document.filename}`}
                disabled={workspace.send.sending || Boolean(workspace.upload.uploading)}
                onClick={() => workspace.selectDocument(isAttached ? null : document.id)}>
                {isAttached ? "Открепить" : "Прикрепить"}
              </button>
            )}
            <SkippedFiles files={document.skipped} />
          </div>;
        })}
        {workspace.upload.uploading && <QuietStatus busy>Загрузка {workspace.upload.uploading}</QuietStatus>}
        {attachedImage && <div className="document-line">
          <span>{attachedImage.filename}{attachedImage.region ? " · выбранная область" : ""}</span>
          <button type="button" className="button button--small" onClick={() => setAttachedImagePersist(null)}>Убрать изображение</button>
        </div>}
        {fileContext && <div className="document-line"><span>Вопрос о {fileContext.path} · версия {fileContext.version_number ?? fileContext.version_id}</span><button type="button" className="button button--small" onClick={onClearFile}>Убрать контекст файла</button></div>}
        {base && <div className="document-line"><span>Сообщение продолжит версию {base.number}</span>
          <button type="button" className="button button--small" onClick={() => context.selectVersion(currentVersionId!)}>Продолжить последнюю</button></div>}
        {openQuestions.length > 0 && !active && !replyQuestion && (
          <div className="chat__jump">
            <button type="button" className="button button--small button--ghost" onClick={scrollToOpenQuestion}>
              К открытому вопросу{openQuestions.length > 1 ? ` (${openQuestions.length})` : ""}
            </button>
          </div>
        )}
        <Composer ref={composerRef} value={draft} onChange={setDraftPersist} onSubmit={submit}
          sendLabel={attachedDocument && !draft.trim() ? "Разобрать документ" : undefined}
          label="Сообщение агенту" placeholder={attachedImage ? "Добавьте описание к изображению или отправьте так…" : attachedDocument && allowDocuments ? "Добавьте комментарий к файлу или отправьте так…" : replyQuestion ? "Ваш ответ на выбранный вопрос…" : openQuestions.length > 0 ? "Ответьте на уточнение или добавьте правило…" : "Добавить правило или уточнение…"}
          blockedReason={blocked} busy={workspace.send.sending} canSendEmpty={Boolean(attachedImage || attachedDocument) && !replyQuestion}
          reply={replyQuestion && capabilities.questionId ? { text: replyQuestion.text, onClear: () => onReply(null) } : null}
          attach={allowDocuments ? { busy: workspace.upload.uploading !== null, onFile: (file) => void workspace.uploadDocument(file) } : null}
          attachImage={images.upload}
          footer={capabilities.images && <SessionImages api={api} sessionId={session.id} library={images}
            blocked={Boolean(blocked) || workspace.send.sending || Boolean(fileContext) || history?.dialogue?.status === "limit_reached"}
            onUse={(image, id, region) => {
              setAttachedImagePersist({ sourceId: image.id, analysisId: id, filename: image.filename, region });
              composerRef.current?.focus();
            }} />} />
        {new URLSearchParams(window.location.search).get("scenario") === "order" && (
          <DemoAnswers onChoose={(text) => composerRef.current?.prefill(text)} />
        )}
      </div>
      </div>
    </section>
  );
}
