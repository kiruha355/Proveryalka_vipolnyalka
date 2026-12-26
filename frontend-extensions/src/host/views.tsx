import { type ComponentType, useCallback, useMemo, useState } from "react";
import type { ModelVersionsPort } from "../api/http";
import type { ModelVersion } from "../contracts/model";
import { normalizeSpec } from "../dsl/normalize";
import { readableCondition, requirementLabel } from "../dsl/readable";
import type { ModelElementRef } from "../files/contract";
import type { GraphSelection } from "../graph/flow-elements";
import { nodeKey } from "../graph/projection";
import { exploreModel, idleActions } from "../graph/reachable";
import { pickTraceResult } from "../graph/trace";
import { FolderIcon, GraphIcon } from "../ui/icons";
import type {
  HostElementRef,
  HostInspectorSection,
  HostModelVersion,
  HostViewProps,
  HostWorkspaceContext,
  HostWorkspaceView,
} from "./contract";

/** Модель ядра в полной форме сервера: те же значения по умолчанию, что подставляет Pydantic. */
export function normalizeVersion(version: HostModelVersion): ModelVersion {
  return { ...version, spec: normalizeSpec(version.spec) };
}
import {
  manifestForVersion,
  implementationLinks,
  projectFilesSource,
  rememberManifest,
  setProjectFocus,
  useProjectFilesState,
} from "./project-files";

export const DIAGRAM_VIEW_ID = "diagram";
export const FILES_VIEW_ID = "files";

function hostVersionsPort(
  context: HostWorkspaceContext,
): ModelVersionsPort | null {
  if (!context.createVersion && !context.api.createVersion) return null;
  return {
    async listVersions() {
      return context.versions.map(normalizeVersion);
    },
    // Активный граф выбирает версию после сверки ответа с отправленным черновиком.
    createVersion: async (modelId, body, key, signal) => normalizeVersion(context.createVersion
      ? await context.createVersion(modelId, body, key, false)
      : await context.api.createVersion!(modelId, body, key, signal)),
  };
}

type Diagram = ComponentType<import("../graph/components/StateGraphWorkspace").StateGraphWorkspaceProps>;
type Files = ComponentType<import("../files/components/ProjectFilesView").ProjectFilesViewProps>;

/** Вкладка «Граф»: этапы выбранной версии, выбор и шаг трассы общие с ядром. */
function DiagramPanel({ context, StateGraphWorkspace }: HostViewProps & { StateGraphWorkspace: Diagram }) {
  const version = context.version;
  const versions = useMemo(
    () =>
      version
        ? context.versions
            .filter((item) => item.model_id === version.model_id)
            .map(normalizeVersion)
        : [],
    [context.versions, version],
  );
  const [projection, setProjection] = useState<string[]>([]);
  const [edge, setEdge] = useState<{
    transitionId: string;
    edgeId: string | null;
  } | null>(null);
  const [localNode, setLocalNode] = useState<string | null>(null);

  // Выбранный отчёт может быть историческим. Остальные свойства остаются доступны.
  const latest = new Map(context.propertyResults);
  const activeTrace = context.trace?.result.trace.length ? context.trace : null;
  if (activeTrace) {
    const { result, check } = activeTrace;
    latest.set(result.property_id, { runId: check.runId, result });
  }
  const results = Array.from(latest.values(), ({ result }) => result);
  const autoResult = activeTrace ? null : pickTraceResult(results);
  const autoRun = autoResult && latest.get(autoResult.property_id)?.runId;

  const element = context.selection.element;
  const selection: GraphSelection | null = useMemo(() => {
    if (element?.kind === "transition") {
      return {
        kind: "transition",
        transitionId: element.id,
        edgeId: edge?.transitionId === element.id ? edge.edgeId : null,
      };
    }
    if (
      element?.kind === "value" &&
      projection.length === 1 &&
      projection[0] === element.variable
    ) {
      return {
        kind: "node",
        nodeId: nodeKey({ [element.variable]: element.value }, projection),
      };
    }
    if (!element && localNode) return { kind: "node", nodeId: localNode };
    return null;
  }, [element, edge, projection, localNode]);

  const onSelectionChange = useCallback(
    (next: GraphSelection | null) => {
      setLocalNode(null);
      if (!next) {
        context.select(null);
        return;
      }
      if (next.kind === "transition") {
        setEdge({ transitionId: next.transitionId, edgeId: next.edgeId });
        context.select({ kind: "transition", id: next.transitionId });
        return;
      }
      // Состояние описывает карточка под схемой, инспектор ядра для него не нужен.
      context.select(null);
      setLocalNode(next.nodeId);
    },
    [context],
  );

  const onTraceStepChange = useCallback(
    (index: number) => {
      if (activeTrace) context.setTraceStep(index);
      else if (autoRun && autoResult)
        context.focusTrace({
          checkRunId: autoRun,
          propertyId: autoResult.property_id,
          step: index,
        });
    },
    [context, activeTrace, autoRun, autoResult],
  );

  const port = useMemo(() => hostVersionsPort(context), [context]);
  const draftStorageKey = version
    ? JSON.stringify([context.api.id, context.api.ownerId, context.session?.id ?? version.session_id, version.id, version.spec_hash])
    : null;
  if (!version) return null;
  return (
    <StateGraphWorkspace
      versions={versions}
      selectedVersionId={version.id}
      onSelectVersion={context.selectVersion}
      results={results}
      propertyId={activeTrace?.result.property_id ?? null}
      onPropertyChange={(propertyId) => {
        const run = latest.get(propertyId);
        if (run) context.focusTrace({ checkRunId: run.runId, propertyId });
      }}
      versionsPort={port}
      draftStorageKey={draftStorageKey}
      onDraftChange={context.setGraphDraft}
      readOnlyReason="Создание версий не подключено в этом клиенте"
      selection={selection}
      onSelectionChange={onSelectionChange}
      traceStep={activeTrace?.step}
      onTraceStepChange={onTraceStepChange}
      showVersionPicker={false}
      inspector="edit-only"
      onProjectionChange={setProjection}
    />
  );
}

function ruleToElement(ref: ModelElementRef): HostElementRef {
  return { kind: ref.kind, id: ref.id };
}

/** Файлы текущей версии модели и выбранной сессии агента. */
function FilesPanel({ context, ProjectFilesView }: HostViewProps & { ProjectFilesView: Files }) {
  const source = projectFilesSource();
  const { focus } = useProjectFilesState();

  if (!source) return null;
  return (
    <ProjectFilesView
      provider={source.provider}
      coding={context.capabilities.coding ? context.api.coding : undefined}
      codingSessionId={context.codingSessionId}
      onSelectSession={context.selectCodingSession}
      onOpenCoding={() => context.openView("coding")}
      currentVersion={context.version}
      sessionId={context.session?.id ?? null}
      onApprove={context.approveVersion}
      propertyName={(id) => context.version?.spec.properties.find((property) => property.id === id)?.name ?? id}
      requirementCode={(id) => (context.version ? requirementLabel(context.version.spec, id) : id)}
      focus={focus}
      onFocusChange={setProjectFocus}
      onAskFile={context.discussFile ? (generation, entry)=>context.discussFile!({generation_id:generation.generation_id,version_id:generation.version_id,version_number:generation.version_number,path:entry.path,sha256:entry.sha256}) : undefined}
      onRuleSelect={(ref) => {
        context.select(ruleToElement(ref));
        if (ref.kind === "transition") context.openView(DIAGRAM_VIEW_ID);
      }}
      onManifestLoaded={rememberManifest}
    />
  );
}

function idleReason(context: HostWorkspaceContext) {
  const element = context.selection.element;
  if (!context.version || element?.kind !== "transition") return null;
  const spec = normalizeSpec(context.version.spec);
  const reach = exploreModel(spec);
  const found = reach && idleActions(spec, reach).find((item) => item.transition.id === element.id);
  return found ? { spec, missing: found.missing } : null;
}

/** Секция инспектора: почему выбранное действие ни разу не выполняется. */
export function IdleSection({ context }: HostViewProps) {
  const reason = idleReason(context);
  if (!reason) return null;
  return (
    <p className="pv-root">
      {reason.missing.length > 0
        ? `Не наступает условие ${reason.missing.map((part) => `«${readableCondition(reason.spec, part)}»`).join(", ")}. В модели нет действия, которое к нему приводит.`
        : "Части условия наступают только по отдельности."}
    </p>
  );
}

/** Секция инспектора «Где реализовано»: строки сгенерированного проекта для элемента модели. */
export function ImplementationSection({ context }: HostViewProps) {
  const element = context.selection.element;
  const manifest = context.version
    ? manifestForVersion(context.version.id, context.version.spec_hash)
    : null;
  if (!element || !manifest) return null;
  const links = implementationLinks(manifest, element);
  return (
    <ul className="pv-root pv-impl-links">
      {links.map((link) => (
        <li key={`${link.path}:${link.lines?.start ?? 0}`}>
          <button
            type="button"
            className="pv-link-button"
            onClick={() => {
              setProjectFocus({
                path: link.path,
                lines: link.lines,
                generationId: manifest.generation_id,
                versionId: manifest.version_id,
              });
              context.openView(FILES_VIEW_ID);
            }}
          >
            {link.path}
            {link.lines
              ? `:${link.lines.start}${link.lines.end !== link.lines.start ? `–${link.lines.end}` : ""}`
              : ""}
          </button>
        </li>
      ))}
    </ul>
  );
}

const DiagramTabIcon = ({ size = 16 }: { size?: number }) => (
  <GraphIcon size={size} />
);
const FilesTabIcon = ({ size = 16 }: { size?: number }) => (
  <FolderIcon size={size} />
);

/** The library exposes synchronous views. The app supplies lazy components inside its tab boundary. */
export function createViews(diagram: Diagram, files: Files) {
  const DiagramView = (props: HostViewProps) => <DiagramPanel {...props} StateGraphWorkspace={diagram} />;
  const FilesView = (props: HostViewProps) => <FilesPanel {...props} ProjectFilesView={files} />;
  const workspaceViews: HostWorkspaceView[] = [
    {
      id: DIAGRAM_VIEW_ID,
      label: "Граф",
      icon: DiagramTabIcon,
      order: 40,
      component: DiagramView,
      available: (context) => context.version !== null,
    },
    {
      id: FILES_VIEW_ID,
      label: "Файлы",
      icon: FilesTabIcon,
      order: 50,
      component: FilesView,
      available: (context) =>
        context.version !== null && projectFilesSource() !== null,
    },
  ];
  return { workspaceViews, DiagramView, FilesView };
}

export const inspectorSections: HostInspectorSection[] = [
  {
    id: "diagram-idle",
    label: "Почему действие не выполняется",
    order: 40,
    matches: (context) => idleReason(context) !== null,
    component: IdleSection,
  },
  {
    id: "implementation",
    label: "Где реализовано",
    order: 50,
    matches: (context) => {
      const element = context.selection.element;
      const manifest = context.version
        ? manifestForVersion(context.version.id, context.version.spec_hash)
        : null;
      return Boolean(
        element &&
          manifest &&
          implementationLinks(manifest, element).length > 0,
      );
    },
    component: ImplementationSection,
  },
];
