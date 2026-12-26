import { Panel } from "@xyflow/react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type {
  BehavioralModel,
  ModelVersion,
  VerificationResult,
} from "../../contracts/model";
import { ApiError, describeApiError } from "../../api/http";
import type { ModelVersionsPort } from "../../api/http";
import { computeSpecHash } from "../../dsl/spec-hash";
import { readableCondition } from "../../dsl/readable";
import { validateModel } from "../../dsl/validate";
import { cx } from "../../ui/cx";
import {
  AlertIcon,
  BackIcon,
  GraphIcon,
  ListIcon,
  PencilIcon,
  ResetIcon,
  StepIcon,
} from "../../ui/icons";
import {
  applyDraftAction,
  diffModels,
  draftIdempotencyKey,
  DraftError,
  enumValueUsages,
  transitionTemplate,
  versionCreateBody,
} from "../draft";
import type { DraftAction, ModelChange } from "../draft";
import {
  deleteGraphDraft,
  type GraphDraft,
  loadGraphDraft,
  loadTransitionForm,
  saveGraphDraft,
  saveTransitionForm,
} from "../draft-store";
import type { GraphSelection, TraceView } from "../flow-elements";
import { layoutProjection } from "../layout";
import {
  DEFAULT_MAX_PROJECTION_NODES,
  defaultProjection,
  projectionCandidates,
  projectModel,
  projectReachable,
} from "../projection";
import { exploreModel, idleActions } from "../reachable";
import { analyzeTrace, bindReportToVersion, pickTraceResult } from "../trace";
import {
  NodeInspector,
  StepState,
  TransitionInspector,
} from "./Inspector";
import { StateGraphCanvas } from "./StateGraphCanvas";
import { TransitionEditor } from "./TransitionEditor";
import { TransitionTable } from "./TransitionTable";

export type StateGraphWorkspaceProps = {
  /** Версии одной модели (GET /api/models/{id}/versions). */
  versions: ModelVersion[];
  selectedVersionId: string | null;
  onSelectVersion: (versionId: string, created?: ModelVersion) => void;
  /**
   * Результаты проверки (GET /api/checks/{run_id}).results. Могут относиться к любой
   * версии: трасса показывается только на версии с тем же version_id и spec_hash.
   */
  results?: VerificationResult[];
  /** Свойство, трассу которого показать; по умолчанию первое нарушенное с трассой. */
  propertyId?: string | null;
  onPropertyChange?: (propertyId: string) => void;
  /** Порт создания версий. Без него правка недоступна, причина — в readOnlyReason. */
  versionsPort?: ModelVersionsPort | null;
  /** Ключ для сохранения несохранённого черновика при размонтировании (api/session/version/hash). */
  draftStorageKey?: string | null;
  onDraftChange?: (spec: BehavioralModel | null, formOpen?: boolean) => void;
  readOnlyReason?: string;
  onVersionCreated?: (version: ModelVersion) => void;
  onRequirementSelect?: (requirementId: string) => void;
  /** Выбрать элемент извне: ссылка из чата или из файла проекта на переход или этап. */
  focus?: GraphSelection | null;
  /** Управляемый выбор: если передан (в том числе null), выбор хранит хост. */
  selection?: GraphSelection | null;
  onSelectionChange?: (selection: GraphSelection | null) => void;
  /** Управляемый шаг трассы (индекс, 0 — начальное состояние), общий с таблицей трассы хоста. */
  traceStep?: number;
  onTraceStepChange?: (index: number) => void;
  /** Внутри рабочей области ядра версия выбирается в её заголовке. */
  showVersionPicker?: boolean;
  /** Показать название и результат правила построенной трассы. */
  showStatus?: boolean;
  /**
   * full — свой инспектор этапов, переходов и шага трассы; edit-only — только формы
   * правки, а сведения о выбранном элементе показывает инспектор хоста.
   */
  inspector?: "full" | "edit-only";
  /** Сообщает переменные текущей проекции — хост сопоставляет с ними выбранный этап. */
  onProjectionChange?: (variableIds: string[]) => void;
  maxNodes?: number;
  className?: string;
};

type SaveState =
  | { phase: "idle" }
  | { phase: "saving" }
  | { phase: "error"; title: string; details: string[] };

// При возврате на граф до ответа POST показываем ту же отправку.
const pendingSaves = new Map<string, Promise<ModelVersion>>();

function changeText(change: ModelChange): string {
  switch (change.kind) {
    case "transition_added":
      return `Новый переход ${change.id}`;
    case "transition_removed":
      return `Удалён переход ${change.id}`;
    case "guard_changed":
      return `${change.id}: условие ${change.before} → ${change.after}`;
    case "effects_changed":
      return `${change.id}: эффекты ${change.before} → ${change.after}`;
    case "transition_renamed":
      return `${change.id}: название «${change.before}» → «${change.after}»`;
    case "transition_requirements_changed":
      return `${change.id}: требования ${change.before.join(", ")} → ${change.after.join(", ")}`;
    case "enum_values_changed":
      return [
        change.added.length
          ? `${change.id}: новые значения ${change.added.join(", ")}`
          : "",
        change.removed.length
          ? `${change.id}: удалены ${change.removed.join(", ")}`
          : "",
      ]
        .filter(Boolean)
        .join("; ");
    case "other":
      return `Изменён раздел ${change.path}`;
  }
}

function statusLabel(result: VerificationResult, propertyName: string): string {
  switch (result.status) {
    case "PROPERTY_VIOLATED":
      return `Нарушено: ${propertyName}`;
    case "PROPERTY_HOLDS":
      return `Выполняется: ${propertyName}`;
    case "TIMEOUT":
      return `Время вышло: ${propertyName}`;
    case "STATE_LIMIT_REACHED":
      return `Предел состояний: ${propertyName}`;
    case "MODEL_INVALID":
      return `Модель некорректна: ${propertyName}`;
    case "ENGINE_ERROR":
      return `Ошибка движка: ${propertyName}`;
  }
}

/**
 * Рабочая область диаграммы этапов: выбор версии и проекции, граф или таблица,
 * трасса проверки, инспектор и правка с созданием новой версии.
 */
export function StateGraphWorkspace({
  versions,
  selectedVersionId,
  onSelectVersion,
  results = [],
  propertyId = null,
  onPropertyChange,
  versionsPort = null,
  draftStorageKey = null,
  onDraftChange,
  readOnlyReason = "Создание версий не подключено",
  onVersionCreated,
  onRequirementSelect,
  focus = null,
  selection: selectionProp,
  onSelectionChange,
  traceStep: traceStepProp,
  onTraceStepChange,
  showVersionPicker = true,
  showStatus = true,
  inspector = "full",
  onProjectionChange,
  maxNodes = DEFAULT_MAX_PROJECTION_NODES,
  className,
}: StateGraphWorkspaceProps) {
  const version =
    versions.find((item) => item.id === selectedVersionId) ?? null;
  const hasPort = Boolean(versionsPort);
  const hashMismatch = useMemo(
    () => version ? computeSpecHash(version.spec) !== version.spec_hash : false,
    [version],
  );
  const [storedDraft, setDraft] = useState<GraphDraft | null>(() =>
    hasPort && !hashMismatch
      ? loadGraphDraft(draftStorageKey, version)
      : null,
  );
  const draft = storedDraft?.base.id === version?.id ? storedDraft : null;
  const draftSpec = draft?.spec;
  const baseSpec = draft?.base.spec;
  const [save, setSave] = useState<SaveState>({ phase: "idle" });
  const [draftError, setDraftError] = useState<string | null>(null);
  const [localSelection, setLocalSelection] = useState<GraphSelection | null>(
    focus,
  );
  const [editingTransition, setEditingTransition] = useState<string | null>(
    () => draft?.pendingTransition ?? loadTransitionForm(draftStorageKey, draft?.revision)?.transitionId ?? null,
  );
  const [view, setView] = useState<"graph" | "table">("graph");
  const [positionsByKey, setPositionsByKey] = useState<
    Record<string, Record<string, { x: number; y: number }>>
  >({});
  const [localTraceIndex, setLocalTraceIndex] = useState(0);
  const saveController = useRef<AbortController | null>(null);
  const workspace = useRef<HTMLDivElement>(null);
  const focusOnClose = useRef(false);
  const sourceNode = useRef<string | null>(null);

  useLayoutEffect(() => {
    if (!editingTransition && focusOnClose.current) {
      focusOnClose.current = false;
      const root = workspace.current;
      (root?.querySelector<HTMLElement>(".pv-edit-entry button, .pv-inline-form input, .pv-inspector .pv-button")
        ?? root?.querySelector<HTMLElement>(".pv-draftbar button"))?.focus();
    }
  }, [editingTransition]);

  const spec = draftSpec ?? version?.spec ?? null;
  const reach = useMemo(() => (spec ? exploreModel(spec) : null), [spec]);
  const idle = useMemo(
    () => (spec && reach ? idleActions(spec, reach) : []),
    [spec, reach],
  );

  // null — выбрать по модели, [] — явный выбор «Все состояния».
  const [chosenProjection, setProjection] = useState<string[] | null>(draft?.entry?.projection ?? null);
  const projectionIds = useMemo(
    () => chosenProjection ?? (spec ? defaultProjection(spec, maxNodes, reach) : []),
    [chosenProjection, spec, maxNodes, reach],
  );

  const setSelection = useCallback(
    (next: GraphSelection | null) => {
      setLocalSelection(next);
      onSelectionChange?.(next);
    },
    [onSelectionChange],
  );

  const resumeEntry = (entry: NonNullable<GraphDraft["entry"]>) => {
    setProjection(entry.projection);
    setSelection(entry.nodeId ? { kind: "node", nodeId: entry.nodeId } : null);
  };

  useLayoutEffect(() => {
    const restored =
      hasPort && !hashMismatch
        ? loadGraphDraft(draftStorageKey, version)
        : null;
    setDraft(restored);
    setSave({ phase: "idle" });
    const pending = draftStorageKey && pendingSaves.get(draftStorageKey);
    if (restored && pending) void followSave(pending, new AbortController());
    setDraftError(null);
    setLocalSelection(focus);
    sourceNode.current = null;
    setEditingTransition(restored?.pendingTransition ?? loadTransitionForm(draftStorageKey, restored?.revision)?.transitionId ?? null);
    if (restored?.entry) resumeEntry(restored.entry);
    else setProjection(null);
    setLocalTraceIndex(0);
    return () => saveController.current?.abort();
    // focus применяется при смене версии и при его собственном изменении (эффект ниже).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedVersionId, version?.id, draftStorageKey, hasPort, hashMismatch]);

  useEffect(() => {
    if (focus) setLocalSelection(focus);
  }, [focus]);

  const projectionKey = projectionIds.join("|");
  useEffect(() => {
    onProjectionChange?.(projectionKey ? projectionKey.split("|") : []);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectionKey]);


  const projectionResult = useMemo(
    () => {
      if (!spec) return null;
      // В черновике нужны и недостижимые этапы: к ним ещё добавляют действия.
      const full = projectModel(spec, projectionIds, maxNodes);
      return reach && !(draftSpec && full.ok)
        ? projectReachable(spec, projectionIds, reach, maxNodes)
        : full;
    },
    [spec, projectionIds, maxNodes, reach, draftSpec],
  );
  const projection = projectionResult?.ok ? projectionResult.projection : null;
  const singleEnum =
    projection?.variables.length === 1 && projection.variables[0]!.domain.kind === "enum"
      ? projection.variables[0]!
      : null;
  const selection = selectionProp !== undefined ? selectionProp : localSelection;
  const entry = draft?.entry;
  // Ввод принадлежит исходному узлу и проекции.
  const entryVisible = entry && !editingTransition && entry.projection.join("|") === projectionKey &&
    (entry.nodeId ? selection?.kind === "node" && selection.nodeId === entry.nodeId : !selection);
  const formOpen = Boolean(draftSpec && (editingTransition || entryVisible));
  useLayoutEffect(() => {
    onDraftChange?.(draftSpec ?? null, formOpen);
    return () => onDraftChange?.(null);
  }, [draftSpec, formOpen, onDraftChange]);
  const layout = useMemo(
    () => (projection ? layoutProjection(projection) : null),
    [projection],
  );
  const positionsKey = `${version?.model_id ?? ""}|${projectionIds.join("+")}`;
  const positions = positionsByKey[positionsKey] ?? {};

  const numberById = useCallback(
    (id: string) => versions.find((item) => item.id === id)?.number,
    [versions],
  );
  const traceResult = useMemo(
    () => pickTraceResult(results, propertyId),
    [results, propertyId],
  );
  const binding =
    traceResult && version
      ? bindReportToVersion(traceResult, version, numberById)
      : null;
  const analysis = useMemo(() => {
    if (!traceResult || !version || draft || hashMismatch || !binding?.applies)
      return null;
    return analyzeTrace(version.spec, traceResult, projection);
  }, [traceResult, version, draft, hashMismatch, binding?.applies, projection]);

  useEffect(() => {
    setLocalTraceIndex(
      analysis?.focusIndex ?? (analysis ? analysis.steps.length - 1 : 0),
    );
  }, [analysis]);

  const stepCount = analysis?.steps.length ?? 0;
  const traceIndex = Math.max(
    0,
    Math.min(stepCount - 1, traceStepProp ?? localTraceIndex),
  );
  const setTraceIndex = (update: number | ((index: number) => number)) => {
    const next = typeof update === "function" ? update(traceIndex) : update;
    setLocalTraceIndex(next);
    onTraceStepChange?.(next);
  };
  const trace: TraceView | null =
    analysis && analysis.steps.length > 0
      ? { analysis, currentIndex: traceIndex }
      : null;
  const versionResults = useMemo(
    () =>
      version
        ? results.filter(
            (result) => bindReportToVersion(result, version).applies,
          )
        : [],
    [results, version],
  );

  const editable = Boolean(versionsPort) && version !== null && !hashMismatch;
  const changes = useMemo(
    () => (draftSpec && baseSpec ? diffModels(baseSpec, draftSpec) : []),
    [draftSpec, baseSpec],
  );
  const issues = useMemo(
    () => (draftSpec ? validateModel(draftSpec) : []),
    [draftSpec],
  );

  const startDraft = () => {
    if (!version) return;
    const nextDraft = { base: version, spec: version.spec, revision: 0 };
    saveGraphDraft(draftStorageKey, nextDraft);
    setDraft(nextDraft);
    setSave({ phase: "idle" });
    setDraftError(null);
  };
  const discardDraft = () => {
    if (save.phase === "saving") return;
    saveController.current?.abort();
    deleteGraphDraft(draftStorageKey);
    setDraft(null);
    setEditingTransition(null);
    setSave({ phase: "idle" });
    setDraftError(null);
  };
  const editEntry = (value: string, nodeId?: string) => {
    if (!draft || save.phase === "saving") return;
    const entry = value.trim() ? { value, nodeId, projection: projectionIds } : undefined;
    const next = { ...draft, entry };
    saveGraphDraft(draftStorageKey, next);
    setDraft(next);
    setDraftError(null);
  };
  const apply = (actions: DraftAction[]) => {
    if (!draft || save.phase === "saving") return;
    try {
      const next = actions.reduce(applyDraftAction, draft.spec);
      const pendingTransition = actions.find((action) => action.type === "add_transition")?.transition.id;
      const nextDraft = {
        ...draft, spec: next, revision: draft.revision + 1, pendingTransition,
        entry: entryVisible ? undefined : entry,
      };
      saveGraphDraft(draftStorageKey, nextDraft);
      setDraft(nextDraft);
      setDraftError(null);
      return true;
    } catch (error) {
      setDraftError(
        error instanceof DraftError ? error.message : String(error),
      );
      return false;
    }
  };

  async function followSave(request: Promise<ModelVersion>, controller: AbortController) {
    saveController.current = controller;
    setSave({ phase: "saving" });
    try {
      const created = await request;
      if (controller.signal.aborted) return;
      setDraft(loadGraphDraft(draftStorageKey, version));
      setEditingTransition(null);
      setSave({ phase: "idle" });
      onVersionCreated?.(created);
      onSelectVersion(created.id, created);
    } catch (error) {
      if (!controller.signal.aborted) setSave({ phase: "error", ...describeApiError(error) });
    } finally {
      if (draftStorageKey && pendingSaves.get(draftStorageKey) === request)
        pendingSaves.delete(draftStorageKey);
    }
  }

  const createVersion = () => {
    if (!draft || editingTransition || entry || !versionsPort || issues.length > 0 ||
        changes.length === 0 || save.phase === "saving") return;
    const controller = new AbortController();
    const request = versionsPort.createVersion(
      draft.base.model_id,
      versionCreateBody(draft.base, draft.spec),
      draftIdempotencyKey(draft.base.id, draft.spec),
      controller.signal,
    ).then((created) => {
      if (created.parent_id !== draft.base.id || created.model_id !== draft.base.model_id) {
        throw new ApiError(
          0,
          "UNEXPECTED_PARENT",
          `Сервер создал версию ${created.number} от другой родительской версии`,
        );
      }
      if (created.spec_hash !== computeSpecHash(draft.spec) || computeSpecHash(created.spec) !== created.spec_hash) {
        throw new ApiError(0, "UNEXPECTED_SPEC", `Версия ${created.number} не совпадает с отправленным черновиком`);
      }
      deleteGraphDraft(draftStorageKey, draft);
      return created;
    });
    if (draftStorageKey) pendingSaves.set(draftStorageKey, request);
    void followSave(request, controller);
  };

  const closeTransitionEditor = useCallback(() => {
    focusOnClose.current = true;
    setEditingTransition(null);
    saveTransitionForm(draftStorageKey, null);
  }, [draftStorageKey]);

  const select = useCallback(
    (next: GraphSelection | null) => {
      if (editingTransition) return;
      setSelection(next);
    },
    [setSelection, editingTransition],
  );

  if (versions.length === 0 || !version || !spec) {
    return (
      <div className={cx("pv-root", "pv-workspace", "pv-empty", className)}>
        <GraphIcon size={40} />
        <p className="pv-empty__title">
          {versions.length === 0 ? "Модели пока нет" : "Выберите версию модели"}
        </p>
      </div>
    );
  }

  // После обновления страницы у хоста ещё нет выбора, но открытая форма уже восстановлена.
  const selectedId = editingTransition ?? (selection?.kind === "transition" ? selection.transitionId : null);
  const selectedTransition = spec.transitions.find((transition) => transition.id === selectedId);
  const traceSteps = trace?.analysis.steps.length ?? 0;
  const traceProperty = traceResult
    ? spec.properties.find(
        (property) => property.id === traceResult.property_id,
      )
    : undefined;
  const sortedVersions = [...versions].sort((a, b) => a.number - b.number);

  const traceBar = trace && traceSteps > 0 && (
      <div className="pv-tracebar" role="group" aria-label="Шаги трассы">
        <button
          type="button"
          className="pv-button"
          onClick={() => setTraceIndex((index) => Math.max(0, index - 1))}
          disabled={traceIndex === 0}
        >
          <BackIcon /> Назад
        </button>
        <button
          type="button"
          className="pv-button"
          onClick={() =>
            setTraceIndex((index) => Math.min(traceSteps - 1, index + 1))
          }
          disabled={traceIndex >= traceSteps - 1}
        >
          <StepIcon /> Шаг
        </button>
        <button
          type="button"
          className="pv-button"
          onClick={() => setTraceIndex(0)}
          disabled={traceIndex === 0}
        >
          <ResetIcon /> Сбросить
        </button>
        <span className="pv-tracebar__pos" aria-live="polite">
          Шаг {traceIndex} из {traceSteps - 1}
        </span>
      </div>
  );

  const inspectorContent = (() => {
    if (
      draft &&
      selectedTransition &&
      editingTransition === selectedTransition.id
    ) {
      return (
        <TransitionEditor
          key={`${draft.base.id}:${selectedTransition.id}:${draft.revision}`}
          spec={draft.spec}
          transition={selectedTransition}
          draftKey={draftStorageKey}
          revision={draft.revision}
          onApply={(actions) => {
            if (!apply(actions)) return;
            closeTransitionEditor();
            if (selection?.kind !== "transition" || selection.transitionId !== selectedTransition.id) {
              setSelection({ kind: "transition", transitionId: selectedTransition.id, edgeId: null });
            }
          }}
          onRemove={() => {
            if (
              apply([
                {
                  type: "remove_transition",
                  transitionId: selectedTransition.id,
                },
              ])
            ) {
              setSelection(null);
              closeTransitionEditor();
            }
          }}
          onClose={() => {
            if (draft.pendingTransition) {
              apply([{ type: "remove_transition", transitionId: draft.pendingTransition }]);
              setSelection(sourceNode.current ? { kind: "node", nodeId: sourceNode.current } : null);
            } else if (selection?.kind !== "transition") {
              setSelection({ kind: "transition", transitionId: selectedTransition.id, edgeId: null });
            }
            closeTransitionEditor();
          }}
        />
      );
    }
    if (selectedTransition && inspector === "edit-only") {
      // Сведения о переходе показывает инспектор хоста; здесь только вход в правку.
      return draft ? (
        <section
          className="pv-inspector__card pv-edit-entry"
          aria-label={`Правка ${selectedTransition.name}`}
        >
          <span>
            Действие «{selectedTransition.name}»
          </span>
          <button
            type="button"
            className="pv-button"
            disabled={save.phase === "saving"}
            onClick={() => setEditingTransition(selectedTransition.id)}
          >
            <PencilIcon /> Изменить условие и результат
          </button>
        </section>
      ) : null;
    }
    if (selectedTransition) {
      return (
        <TransitionInspector
          model={spec}
          projection={projection}
          transition={selectedTransition}
          edgeId={selection?.kind === "transition" ? selection.edgeId : null}
          trace={trace?.analysis ?? null}
          onClose={() => select(null)}
          onEdit={
            draft && save.phase !== "saving"
              ? () => setEditingTransition(selectedTransition.id)
              : undefined
          }
          onRequirementSelect={onRequirementSelect}
        />
      );
    }
    if (selection?.kind === "node" && projection) {
      const node = projection.nodes.find(
        (item) => item.id === selection.nodeId,
      );
      const value =
        singleEnum && node && !node.outOfDomain
          ? (node.values[singleEnum.id] as string)
          : null;
      const usages =
        draft && singleEnum && value !== null
          ? enumValueUsages(draft.spec, singleEnum.id, value)
          : [];
      return (
        <NodeInspector
          model={spec}
          projection={projection}
          reach={reach}
          nodeId={selection.nodeId}
          onSelect={select}
          onClose={() => select(null)}
          editSlot={
            draft && node && !node.outOfDomain && (!entry || entryVisible) ? (
              <div className="pv-edit-slot">
                <form
                  className="pv-inline-form"
                  onSubmit={(event) => {
                    event.preventDefault();
                    const requirement = spec.requirements[0]?.id;
                    if (!requirement) {
                      setDraftError(
                        "В модели нет требований, на которые может сослаться переход",
                      );
                      return;
                    }
                    const template = transitionTemplate(
                      draft.spec,
                      node.values,
                      requirement,
                    );
                    const id = entry?.value.trim() || template.id;
                    if (
                      apply([
                        {
                          type: "add_transition",
                          transition: {
                            ...template,
                            id,
                            name: id === template.id ? template.name : id,
                          },
                        },
                      ])
                    ) {
                      sourceNode.current = node.id;
                      setSelection({
                        kind: "transition",
                        transitionId: id,
                        edgeId: null,
                      });
                      setEditingTransition(id);
                    }
                  }}
                >
                  <label>
                    <span>Новый переход отсюда, ID</span>
                    <input
                      className="pv-mono"
                      disabled={save.phase === "saving"}
                      value={entry?.value ?? ""}
                      placeholder={
                        transitionTemplate(draft.spec, node.values, "R").id
                      }
                      onChange={(event) =>
                        editEntry(event.target.value, node.id)
                      }
                    />
                  </label>
                  <button type="submit" className="pv-button" disabled={save.phase === "saving"}>
                    Добавить
                  </button>
                </form>
                {singleEnum && value !== null && (
                  <button
                    type="button"
                    className="pv-button pv-button--danger"
                    disabled={usages.length > 0 || Boolean(entry) || save.phase === "saving"}
                    title={
                      usages.length > 0
                        ? `Используется: ${usages.join(", ")}`
                        : undefined
                    }
                    onClick={() => {
                      if (
                        apply([
                          {
                            type: "remove_enum_value",
                            variableId: singleEnum.id,
                            value,
                          },
                        ])
                      )
                        setSelection(null);
                    }}
                  >
                    Удалить этап
                  </button>
                )}
                {usages.length > 0 && (
                  <p className="pv-field-help">
                    Этап используется в {usages.length} местах модели, удалить
                    нельзя.
                  </p>
                )}
              </div>
            ) : undefined
          }
        />
      );
    }
    if (draft && singleEnum && (!entry || entryVisible)) {
      return (
        <section className="pv-inspector__card" aria-label="Новый этап">
          <form
            className="pv-inline-form"
            onSubmit={(event) => {
              event.preventDefault();
              apply([{
                type: "add_enum_value",
                variableId: singleEnum.id,
                value: entry?.value.trim() ?? "",
              }]);
            }}
          >
            <label>
              <span>Новый этап ({singleEnum.id})</span>
              <input
                disabled={save.phase === "saving"}
                value={entry?.value ?? ""}
                onChange={(event) => editEntry(event.target.value)}
              />
            </label>
            <button
              type="submit"
              className="pv-button"
              disabled={!entry?.value.trim()}
            >
              Добавить
            </button>
          </form>
        </section>
      );
    }
    return null;
  })();

  const isEditingTransition = Boolean(
    draft && selectedTransition && editingTransition === selectedTransition.id,
  );

  const stepCard =
    inspector === "full" && trace && trace.analysis.steps[traceIndex] ? (
      <StepState
        model={spec}
        analysis={trace.analysis}
        step={trace.analysis.steps[traceIndex]!}
        total={traceSteps - 1}
      />
    ) : null;

  return (
    <div
      ref={workspace}
      className={cx(
        "pv-root",
        "pv-workspace",
        isEditingTransition && "is-editing-transition",
        className,
      )}
    >
      <div className="pv-toolbar" role="toolbar" aria-label="Граф">
        {showVersionPicker && (
          <label className="pv-select">
            <span className="pv-visually-hidden">Версия модели</span>
            <select
              value={version.id}
              onChange={(event) => onSelectVersion(event.target.value)}
              disabled={draft !== null}
              title={
                draft
                  ? "Сначала создайте версию или отмените черновик"
                  : undefined
              }
            >
              {sortedVersions.map((item) => (
                <option key={item.id} value={item.id}>
                  Версия {item.number}
                  {item.approved ? " · согласована" : ""}
                </option>
              ))}
            </select>
          </label>
        )}
        {showVersionPicker && version.parent_id && (
          <span className="pv-muted pv-toolbar__note">
            от версии {numberById(version.parent_id) ?? "?"}
          </span>
        )}

        <details className="pv-popover">
          <summary className="pv-button">Что показывать</summary>
          <div
            className="pv-popover__body"
            role="group"
            aria-label="Признаки на схеме"
          >
            {projectionCandidates(spec, maxNodes).map((candidate) => {
              const checked = projectionIds.includes(candidate.variable.id);
              return (
                <label
                  key={candidate.variable.id}
                  className={cx(
                    "pv-check",
                    !candidate.allowed && "is-disabled",
                  )}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={!candidate.allowed && !checked}
                    onChange={() =>
                      setProjection(
                        checked
                          ? projectionIds.filter((id) => id !== candidate.variable.id)
                          : [...projectionIds, candidate.variable.id],
                      )
                    }
                  />
                  {candidate.variable.name}
                  {!candidate.allowed && `: больше ${maxNodes} значений`}
                </label>
              );
            })}
            <button
              type="button"
              className="pv-button pv-button--quiet"
              onClick={() => setProjection(null)}
            >
              По умолчанию
            </button>
          </div>
        </details>

        <div className="pv-segmented" role="group" aria-label="Вид">
          <button
            type="button"
            aria-pressed={view === "graph"}
            onClick={() => setView("graph")}
          >
            <GraphIcon /> Схема
          </button>
          <button
            type="button"
            aria-pressed={view === "table"}
            onClick={() => setView("table")}
          >
            <ListIcon /> Таблица
          </button>
        </div>
        <span className="pv-toolbar__spacer" />

        {showStatus &&
          traceResult &&
          traceProperty &&
          binding?.applies &&
          !draft && (
            <span
              className={cx(
                "pv-status",
                traceResult.status === "PROPERTY_VIOLATED"
                  ? "is-violation"
                  : "is-neutral",
              )}
            >
              {traceResult.status === "PROPERTY_VIOLATED" && <AlertIcon />}
              {statusLabel(traceResult, traceProperty.name)}
            </span>
          )}
        {versionResults.filter((result) => result.trace.length > 0).length >
          1 &&
          !draft && (
            <label className="pv-select">
              <span className="pv-visually-hidden">Свойство трассы</span>
              <select
                value={traceResult?.property_id ?? ""}
                onChange={(event) => onPropertyChange?.(event.target.value)}
                disabled={!onPropertyChange}
              >
                {versionResults
                  .filter((result) => result.trace.length > 0)
                  .map((result) => (
                    <option key={result.property_id} value={result.property_id}>
                      {spec.properties.find((item) => item.id === result.property_id)?.name ?? result.property_id}
                    </option>
                  ))}
              </select>
            </label>
          )}
        {!draft && (
          <button
            type="button"
            className="pv-button"
            onClick={startDraft}
            disabled={!editable}
            title={editable ? undefined : readOnlyReason}
          >
            <PencilIcon /> Изменить
          </button>
        )}
      </div>

      {draft && (
        <div className="pv-draftbar" role="region" aria-label="Черновик">
          <span>
            Черновик от версии {draft.base.number}
            {changes.length > 0 ? ` · изменений: ${changes.length}` : ""}
          </span>
          {changes.length > 0 && (
            <details className="pv-popover">
              <summary className="pv-button pv-button--quiet">
                Что изменится
              </summary>
              <ul className="pv-popover__body pv-changes">
                {changes.map((change, index) => (
                  <li key={index}>{changeText(change)}</li>
                ))}
              </ul>
            </details>
          )}
          {issues.length > 0 && (
            <details className="pv-popover">
              <summary className="pv-button pv-button--quiet pv-issue-count">
                Ошибок: {issues.length}
              </summary>
              <ul className="pv-popover__body pv-issues">
                {issues.map((issue) => (
                  <li key={`${issue.path}:${issue.message}`}>
                    <code>{issue.path}</code> {issue.message}
                  </li>
                ))}
              </ul>
            </details>
          )}
          <span className="pv-toolbar__spacer" />
          <button type="button" className="pv-button" disabled={save.phase === "saving"} onClick={discardDraft}>
            Отменить правки
          </button>
          <button
            type="button"
            className="pv-button pv-button--primary"
            onClick={createVersion}
            disabled={
              isEditingTransition ||
              Boolean(entry) ||
              save.phase === "saving" ||
              issues.length > 0 ||
              changes.length === 0
            }
          >
            {save.phase === "saving" ? "Создаётся…" : "Создать версию"}
          </button>
          {isEditingTransition && (
            <span className="pv-draftbar__hint">Примените правку перехода или закройте форму, чтобы создать версию.</span>
          )}
          {entryVisible && (
            <span className="pv-draftbar__hint">Добавьте {entry.nodeId ? "переход" : "этап"} или очистите поле перед созданием версии.</span>
          )}
          {entry && !entryVisible && !isEditingTransition && (
            <button type="button" className="pv-link-button" onClick={() => {
              resumeEntry(entry);
              requestAnimationFrame(() => workspace.current?.querySelector<HTMLInputElement>(".pv-inline-form input")?.focus());
            }}>
              Вернуться к вводу {entry.nodeId ? "перехода" : "этапа"}
            </button>
          )}
        </div>
      )}

      {(draftError || save.phase === "error") && (
        <div className="pv-alert" role="alert">
          <AlertIcon />
          <div>
            <p>{draftError ?? (save.phase === "error" ? save.title : "")}</p>
            {save.phase === "error" && save.details.length > 0 && (
              <ul>
                {save.details.map((detail) => (
                  <li key={detail}>{detail}</li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
      {hashMismatch && (
        <div className="pv-alert" role="alert">
          <AlertIcon />
          <p>
            Модель версии не совпадает с её spec_hash: граф может отличаться от
            проверенной спецификации.
          </p>
        </div>
      )}
      {binding && !binding.applies && !draft && (
        <p className="pv-note">
          {binding.message}; трасса на этой версии не показана.
        </p>
      )}
      {analysis && !analysis.consistent && (
        <div className="pv-alert" role="alert">
          <AlertIcon />
          <p>
            Трасса расходится с моделью версии на шаге {analysis.firstMismatch}:{" "}
            {(() => {
              const replay = analysis.steps[analysis.firstMismatch!]!.replay;
              return replay.ok ? "" : replay.message;
            })()}
            . На графе показаны только шаги до расхождения.
          </p>
        </div>
      )}

      <div className="pv-stage-area">
        {view === "table" ? (
          <TransitionTable
            model={spec}
            idle={new Set(idle.map((item) => item.transition.id))}
            selection={selection}
            trace={trace?.analysis ?? null}
            onSelect={select}
          />
        ) : !projectionResult?.ok ? (
          <div className="pv-empty">
            <p className="pv-empty__title">Схема слишком большая</p>
            <p>
              {projectionResult && !projectionResult.ok
                ? projectionResult.reason
                : ""}
            </p>
            <button
              type="button"
              className="pv-button"
              onClick={() => setView("table")}
            >
              Открыть таблицу
            </button>
          </div>
        ) : (
          projection &&
          layout && (
            <StateGraphCanvas
              projection={projection}
              layout={layout}
              transitions={spec.transitions}
              selection={selection}
              onSelect={select}
              trace={trace}
              hideLoops={!draft && projection.hiddenVariables.length === 0}
              positions={positions}
              onPositionsChange={(next) =>
                setPositionsByKey((current) => ({
                  ...current,
                  [positionsKey]: next,
                }))
              }
              fitToken={`${version.id}|${projectionIds.join("+")}|${draft ? "draft" : "version"}`}
              ariaLabel={`Схема процесса ${spec.name}, версия ${version.number}`}
              footer={traceBar}
            >
              {(projection.edges.some((edge) => edge.guardResidual) || Object.keys(positions).length > 0) && (
                <Panel position="top-left">
                  <div className="pv-legend" aria-label="Обозначения">
                    {projection.edges.some((edge) => edge.guardResidual) && <>
                      <span className="pv-legend__item">
                        <svg width="26" height="8" aria-hidden="true">
                          <path d="M1 4h24" className="pv-legend__solid" />
                        </svg>
                        можно всегда
                      </span>
                      <span className="pv-legend__item">
                        <svg width="26" height="8" aria-hidden="true">
                          <path d="M1 4h24" className="pv-legend__dashed" />
                        </svg>
                        можно при условии
                      </span>
                    </>}
                    {Object.keys(positions).length > 0 && (
                      <button
                        type="button"
                        className="pv-link-button"
                        onClick={() =>
                          setPositionsByKey((current) => {
                            const next = { ...current };
                            delete next[positionsKey];
                            return next;
                          })
                        }
                      >
                        Вернуть раскладку
                      </button>
                    )}
                  </div>
                </Panel>
              )}
            </StateGraphCanvas>
          )
        )}
      </div>

      {idle.length > 0 && view === "graph" && (
        <div className="pv-idle" role="note">
          {idle.map(({ transition, missing }) => (
            <p key={transition.id}>
              Действие «{transition.name}» никогда не выполняется.
              {missing.length > 0 &&
                ` Не наступает условие ${missing.map((part) => `«${readableCondition(spec, part)}»`).join(", ")}.`}
            </p>
          ))}
        </div>
      )}

      {(inspectorContent || stepCard) && (
        <div
          className={cx(
            "pv-inspector",
            inspectorContent && stepCard && "has-two",
            isEditingTransition && "is-editor",
          )}
        >
          {inspectorContent}
          {stepCard}
        </div>
      )}
    </div>
  );
}
