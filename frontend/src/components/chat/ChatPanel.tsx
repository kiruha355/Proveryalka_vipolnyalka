import { useEffect, useRef, useState, type ReactNode } from "react";
import { useCore } from "../../app/core";
import type { WorkspaceContextValue } from "../../app/workspace";
import { describeCode } from "../../api/errors";
import { isTerminal, type FileContextRef, type Question } from "../../api/types";
import { RUN_STATE } from "../../domain/status";
import { loadLocal, updateLocal, type DraftImageAttachment } from "../../state/persist";
import { ErrorNotice, QuietStatus } from "../Notice";
import { Composer, type ComposerHandle } from "./Composer";
import { AgentBlock, AnalysisEntry, CheckCard, clock, UserBubble, QuestionCard } from "./entries";
import { Stop } from "../icons";
import { MessageText } from "./MessageText";
import { AgentTrace } from "./AgentTrace";
import type { AgentRunView } from "../../state/types";
import { DemoAnswers } from "./DemoAnswers";
import { ImageSourceLink } from "../images/ImageCitation";
import { SourceMessage } from "./SourceMessage";
import { SkippedFiles } from "../SkippedFiles";
import { SessionImages, useSessionImages } from "../images/SessionImages";

interface Props {
  context: WorkspaceContextValue;
  fileContext: FileContextRef | null;
  onClearFile(): void;
  replyQuestionId: string | null;
  onReply(questionId: string | null): void;
  composerRef: React.RefObject<ComposerHandle | null>;
  repositoryAction?: ReactNode;
}

export function ChatPanel({ fileContext, onClearFile, context, replyQuestionId, onReply, composerRef, repositoryAction }: Props) {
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
  const opened = useRef(false);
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
  const [detachedDocIds, setDetachedDocIds] = useState<string[]>([]);
  const pendingDocuments = workspace.upload.documents.filter((document) => !analyzedDocuments.has(document.id));
  const attachedDocument = !attachedImage && !fileContext
    ? pendingDocuments.filter((document) => !detachedDocIds.includes(document.id)).at(-1) ?? null
    : null;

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

  // Keep the newest entry in view while the reader is at the bottom.
  const count = (history?.entries.length ?? 0) + workspace.checks.length + (active ? active.events.length + 1 : 0);
  useEffect(() => {
    const el = list.current?.parentElement;
    if (!el || count === 0) return;
    // A reopened chat starts at its latest message.
    if (!opened.current) {
      opened.current = true;
      el.scrollTop = el.scrollHeight;
    } else if (el.scrollHeight - el.scrollTop - el.clientHeight < 160) el.scrollTop = el.scrollHeight;
  }, [count]);

  const answer = (question: Question, prefill: string | null) => {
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
        void workspace.analyzeDocument(attachedDocument);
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
  else if (active) blocked = "Агент ещё работает в этой сессии.";
  else if (workspace.send.outbox) blocked = "Повторите или отмените неотправленное сообщение.";
  else if (pending) blocked = "Повторите или отмените незавершённый разбор.";
  else if (history?.dialogue?.status === "limit_reached" && !fileContext) blocked = "Лимит уточняющих раундов исчерпан. Начните новый чат с уточнённым описанием.";

  const fileLink = (ref?: FileContextRef | null) => ref ? <button type="button" className="text-link small" onClick={()=>context.openGeneratedFile?.(ref)}>Файл {ref.path} · версия {ref.version_number ?? ref.version_id}</button> : null;
  const trace = (view: AgentRunView, action?: ReactNode) => <AgentTrace key={view.runId} trace={{
    runId: view.runId, run: view.run, events: view.events,
    createdAt: view.trace?.created_at, finishedAt: view.trace?.finished_at,
    eventsTruncated: view.trace?.events_truncated, stream: view.stream, cancelRequested: view.cancelRequested,
  }} action={action}/>;
  // Chronological timeline of dialogue entries and checks.
  const items: { at: string; node: ReactNode; key: string; after?: string }[] = [];
  for (const entry of history?.entries ?? []) {
    if (entry.kind === "user") {
      const isPending = entry.status === "pending" && !active;
      const failure = isPending && last && last.text === entry.text && last.run && isTerminal(last.run.state) ? last.failure : null;
      const material = <SourceMessage text={entry.text} document={workspace.upload.documents.find((item) => item.id === entry.sourceId)} />;
      const content = entry.sourceId && capabilities.images
        ? <ImageSourceLink sourceId={entry.sourceId} fallback={material} />
        : material;
      const attachedDoc = entry.attachmentSourceId
        ? workspace.upload.documents.find((item) => item.id === entry.attachmentSourceId)
        : undefined;
      items.push({
        at: entry.createdAt, key: entry.key,
        node: (
          <UserBubble key={entry.key} text={content} time={clock(entry.createdAt)}>
            {attachedDoc && (
              <p className="msg__note">Файл {attachedDoc.filename}</p>
            )}
            {!attachedDoc && entry.attachmentSourceId && capabilities.images && (
              <p className="msg__note"><ImageSourceLink sourceId={entry.attachmentSourceId} fallback="Прикреплённое изображение" /></p>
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
      items.push({at: entry.createdAt, key: entry.key, node: <AgentBlock key={entry.key} time={clock(entry.createdAt)}>
        {workspace.agentRuns.filter(run => run.trace?.reply_entry_id === entry.key).map(run => trace(run))}
        <MessageText text={entry.text} />
        {fileLink(entry.fileContext)}
        {entry.questions.map(question => <QuestionCard key={question.id}
          question={history?.dialogue?.questions.find(q => q.id === question.id) ?? question}
          active={replyQuestionId === question.id} canAnswer={entry.isLatest && capabilities.agent && !active && !pending}
          onAnswer={answer}/>)}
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
    items.push({
      at: check.startedAt ?? "", key: check.runId, after: check.afterEntryId,
      node: <CheckCard key={check.runId} check={check} version={version} context={context}
        modelName={(workspace.models.data?.length ?? 0) > 1 ? workspace.models.data?.find((g) => g.model.id === version.model_id)?.model.name : undefined}
        onCancel={() => void workspace.cancelCheck(check.runId)} />,
    });
  }
  // Recorded checks without a client timestamp follow the dated timeline in their own order.
  const timeline = [
    ...items.filter((i) => i.at && !i.after).sort((a, b) => a.at.localeCompare(b.at)),
    ...items.filter((i) => !i.at && !i.after),
  ];

  const anchoredTimeline = timeline.flatMap(item => [item, ...items.filter(check => check.after === item.key)]);

  const activeInHistory = active && (history?.entries.some(entry => entry.key === active.trace?.input_entry_id)
    || pending && pending.text === active.text);

  return (
    <section className="chat" aria-labelledby="chat-title">
      <header className="chat__header">
        <h1 id="chat-title" className="chat__title">{session.title}</h1>
      </header>

      {session.recording_label && <p className="recording-caption">{session.recording_label} · новые вызовы не выполняются</p>}
      <div className="chat__body" tabIndex={-1}>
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
          {anchoredTimeline.map((item) => item.node)}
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
          <ErrorNotice error={workspace.send.error} title={workspace.send.outbox ? "Сообщение не отправлено" : "Сервер не принял сообщение"}
            action={workspace.send.outbox ? (
              <>
                <button type="button" className="button button--small" onClick={retryOutbox} disabled={workspace.send.sending}>Повторить отправку</button>
                <button type="button" className="button button--small button--ghost" onClick={workspace.discardOutbox}>Не отправлять</button>
              </>
            ) : undefined} />
        )}
        {workspace.upload.error !== null && <ErrorNotice error={workspace.upload.error} title="Файл не загружен"
          action={workspace.upload.retry ? <button type="button" className="button button--small" onClick={workspace.upload.retry}>Повторить загрузку</button> : undefined} />}
        {pending && !active && <div className="quiet">
          <button type="button" className="button button--small" disabled={workspace.send.sending} onClick={() => void workspace.retryPending()}>Повторить разбор</button>
          <button type="button" className="button button--small button--ghost" disabled={workspace.send.sending} onClick={() => void workspace.discardPending()}>Отменить разбор</button>
        </div>}
        {pendingDocuments.map(document => {
          const isAttached = attachedDocument?.id === document.id;
          return <div key={document.id} className="document-line">
            <span>{document.filename}</span>
            {isAttached && <span className="muted small">прикреплён к сообщению</span>}
            {allowDocuments && <button type="button" className="button button--small" disabled={Boolean(blocked) || workspace.send.sending} onClick={() => void workspace.analyzeDocument(document)}>Разобрать документ</button>}
            {allowDocuments && !attachedImage && !fileContext && (
              isAttached
                ? <button type="button" className="button button--small button--ghost" onClick={() => setDetachedDocIds((ids) => ids.includes(document.id) ? ids : [...ids, document.id])}>Открепить</button>
                : <button type="button" className="button button--small button--ghost" onClick={() => setDetachedDocIds((ids) => ids.filter((id) => id !== document.id))}>Прикрепить</button>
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
          label="Сообщение агенту" placeholder={attachedImage ? "Добавьте описание к изображению или отправьте так…" : attachedDocument && allowDocuments ? "Добавьте комментарий к файлу или отправьте так…" : replyQuestion ? "Ваш ответ на выбранный вопрос…" : openQuestions.length > 0 ? "Ответьте на уточнение или добавьте правило…" : "Добавить правило или уточнение…"}
          blockedReason={blocked} busy={workspace.send.sending} canSendEmpty={Boolean(attachedImage || (attachedDocument && allowDocuments))}
          reply={replyQuestion && capabilities.questionId ? { text: replyQuestion.text, onClear: () => onReply(null) } : null}
          attach={allowDocuments ? { busy: workspace.upload.uploading !== null, onFile: (file) => void workspace.uploadDocument(file) } : null}
          attachImage={images.upload}
          tools={repositoryAction}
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
    </section>
  );
}
