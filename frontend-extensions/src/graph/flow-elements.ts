import type { Edge, Node, NodeHandle } from "@xyflow/react";
import { Position } from "@xyflow/react";
import type { Transition } from "../contracts/model";
import { readableCondition, readableEffects } from "../dsl/readable";
import type { GraphLayout, NodeBox } from "./layout";
import type { EdgeKind, ProjectionEdge, ProjectionNode, StateProjection } from "./projection";
import type { TraceAnalysis } from "./trace";

/** Выбор на графе: этап (узел проекции) или переход; edgeId — конкретная стрелка перехода. */
export type GraphSelection =
  | { kind: "node"; nodeId: string }
  | { kind: "transition"; transitionId: string; edgeId: string | null };

export type TraceView = { analysis: TraceAnalysis; currentIndex: number };

export type StageNodeData = {
  label: string;
  rows: ProjectionNode["rows"];
  initial: boolean;
  outOfDomain: boolean;
  selected: boolean;
  /** Номера шагов трассы, на которых состояние находится в этом этапе. */
  traceSteps: number[];
  current: boolean;
  violation: boolean;
  dimmed: boolean;
  [key: string]: unknown;
};

export type EdgeChip = {
  edgeId: string;
  transitionId: string;
  name: string;
  kind: EdgeKind;
  condition: string | null;
  computed: string | null;
  traceSteps: number[];
  current: boolean;
  violation: boolean;
  selected: boolean;
  description: string;
};

export type Route = "forward" | "skip" | "back" | "down" | "up" | "loop";

export type TransitionEdgeData = {
  chips: EdgeChip[];
  route: Route;
  /**
   * Для дуг (back — сверху, skip — снизу): координата y, через которую дуга
   * проходит в стороне от узлов промежуточных слоёв. Для петли — её вершина;
   * null для остальных маршрутов.
   */
  arcY: number | null;
  /** Боковые проходы между столбцами, если на пути к дуге есть соседние узлы. */
  arcSides?: { source: number; target: number };
  /** Петли одного этапа чередуют верхнюю и нижнюю стороны; остальные маршруты — null. */
  loopSide: "top" | "bottom" | null;
  labelMaxWidth: number;
  /** Место подписи на прямой стрелке, выбранное без наложения на соседние подписи. */
  labelAt: { x: number; y: number } | null;
  dimmed: boolean;
  inTrace: boolean;
  current: boolean;
  violation: boolean;
  selected: boolean;
  dashed: boolean;
  [key: string]: unknown;
};

export type StageFlowNode = Node<StageNodeData, "stage">;
export type TransitionFlowEdge = Edge<TransitionEdgeData, "transitions">;

const HANDLE = 8;

function handlesFor(width: number, height: number): NodeHandle[] {
  return [
    {
      id: "l",
      type: "target",
      position: Position.Left,
      x: -HANDLE / 2,
      y: height / 2 - HANDLE / 2,
      width: HANDLE,
      height: HANDLE,
    },
    {
      id: "r",
      type: "source",
      position: Position.Right,
      x: width - HANDLE / 2,
      y: height / 2 - HANDLE / 2,
      width: HANDLE,
      height: HANDLE,
    },
    {
      id: "ts",
      type: "source",
      position: Position.Top,
      x: width * 0.62 - HANDLE / 2,
      y: -HANDLE / 2,
      width: HANDLE,
      height: HANDLE,
    },
    {
      id: "tt",
      type: "target",
      position: Position.Top,
      x: width * 0.38 - HANDLE / 2,
      y: -HANDLE / 2,
      width: HANDLE,
      height: HANDLE,
    },
    {
      id: "bs",
      type: "source",
      position: Position.Bottom,
      x: width * 0.62 - HANDLE / 2,
      y: height - HANDLE / 2,
      width: HANDLE,
      height: HANDLE,
    },
    {
      id: "bt",
      type: "target",
      position: Position.Bottom,
      x: width * 0.38 - HANDLE / 2,
      y: height - HANDLE / 2,
      width: HANDLE,
      height: HANDLE,
    },
  ];
}

export function routeFor(
  source: { x: number; y: number; width: number; layer: number },
  target: { x: number; y: number; width: number; layer: number },
  self: boolean,
): Route {
  if (self) return "loop";
  // Переход через слой рисуется дугой снизу, чтобы не пересекать узлы и подписи между ними.
  if (target.x >= source.x + source.width) return target.layer - source.layer >= 2 ? "skip" : "forward";
  if (source.x >= target.x + target.width) return "back";
  // Пока карточки перекрываются по горизонтали, соединяем их обращённые друг к другу края.
  return target.y > source.y ? "down" : "up";
}

const HANDLES_BY_ROUTE: Record<Route, [string, string]> = {
  forward: ["r", "l"],
  skip: ["bs", "bt"],
  back: ["ts", "tt"],
  down: ["bs", "tt"],
  up: ["ts", "bt"],
  loop: ["ts", "tt"],
};

function describeChip(
  edge: ProjectionEdge,
  name: string,
  labels: Map<string, string>,
  condition: string | null,
  computed: string | null,
): string {
  const parts = [
    `Действие «${name}»: ${labels.get(edge.source)} → ${labels.get(edge.target)}`,
  ];
  if (condition) parts.push(`при условии: ${condition}`);
  if (computed) parts.push(`результат: ${computed}`);
  if (edge.kind === "invalid") parts.push("значение недопустимо");
  return parts.join(", ");
}

export type BuildOptions = {
  positions?: Record<string, { x: number; y: number }>;
  selection?: GraphSelection | null;
  trace?: TraceView | null;
  /** Скрыть действия, после которых состояние прежнее; шаги трассы остаются. */
  hideLoops?: boolean;
};

const CHAR_WIDTH = 6.6;
type Box = { x: number; y: number; width: number; height: number };

const overlaps = (a: Box, b: Box) =>
  Math.abs(a.x - b.x) < (a.width + b.width) / 2 + 4 &&
  Math.abs(a.y - b.y) < (a.height + b.height) / 2 + 4;

/** Размер группы подписей без DOM: перенос по словам в пределах maxWidth. */
function labelSize(names: string[], maxWidth: number): { width: number; height: number } {
  const widths = names.map((name) => name.length * CHAR_WIDTH + 18);
  return {
    width: Math.min(maxWidth, Math.max(...widths)),
    height: widths.reduce((sum, width) => sum + Math.ceil(width / maxWidth) * 18 + 10, -4),
  };
}

/** Точка кривой, которую рисует getBezierPath между правым и левым краями узлов. */
function forwardPoint(from: { x: number; y: number }, to: { x: number; y: number }, t: number) {
  const middle = (from.x + to.x) / 2;
  const mix = (a: number, b: number, c: number, d: number) =>
    (1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t ** 2 * c + t ** 3 * d;
  return { x: mix(from.x, middle, middle, to.x), y: mix(from.y, from.y, to.y, to.y) };
}

export function buildFlowElements(
  projection: StateProjection,
  layout: GraphLayout,
  transitions: Transition[],
  options: BuildOptions = {},
): { nodes: StageFlowNode[]; edges: TransitionFlowEdge[] } {
  const {
    positions = {},
    selection = null,
    trace = null,
    hideLoops = false,
  } = options;
  const names = new Map(
    transitions.map((transition) => [transition.id, transition.name]),
  );
  const labels = new Map(projection.nodes.map((node) => [node.id, node.label]));

  const steps =
    trace && trace.analysis.consistent
      ? trace.analysis.steps
      : trace
        ? trace.analysis.steps.slice(0, trace.analysis.firstMismatch ?? 0)
        : [];
  const shown = trace ? steps.slice(0, trace.currentIndex + 1) : [];
  const currentStep = trace ? (shown[trace.currentIndex] ?? null) : null;
  const focus = trace?.analysis.focusIndex ?? null;
  const violationActive =
    trace !== null &&
    focus !== null &&
    trace.currentIndex >= focus &&
    trace.analysis.role !== "witness";

  const nodeSteps = new Map<string, number[]>();
  const edgeSteps = new Map<string, number[]>();
  shown.forEach((step) => {
    if (step.nodeId)
      nodeSteps.set(step.nodeId, [
        ...(nodeSteps.get(step.nodeId) ?? []),
        step.index,
      ]);
    if (step.edgeId)
      edgeSteps.set(step.edgeId, [
        ...(edgeSteps.get(step.edgeId) ?? []),
        step.index,
      ]);
  });
  const focusStep = focus !== null ? steps[focus] : undefined;

  const boxOf = (id: string) => {
    const box = layout.boxes[id]!;
    const moved = positions[id];
    return { ...box, x: moved?.x ?? box.x, y: moved?.y ?? box.y };
  };

  const nodes: StageFlowNode[] = projection.nodes.map((node) => {
    const box = boxOf(node.id);
    const visited = nodeSteps.get(node.id) ?? [];
    return {
      id: node.id,
      type: "stage",
      position: { x: box.x, y: box.y },
      width: box.width,
      height: box.height,
      handles: handlesFor(box.width, box.height),
      selected: selection?.kind === "node" && selection.nodeId === node.id,
      ariaLabel: `Этап ${node.label}${node.initial ? ", начальный" : ""}${visited.length ? `, шаги трассы ${visited.join(", ")}` : ""}`,
      data: {
        label: node.label,
        rows: node.rows,
        initial: node.initial,
        outOfDomain: node.outOfDomain,
        selected: selection?.kind === "node" && selection.nodeId === node.id,
        traceSteps: visited,
        current: currentStep?.nodeId === node.id,
        violation: violationActive && focusStep?.nodeId === node.id,
        dimmed: trace !== null && visited.length === 0,
      },
    };
  });

  const groups = new Map<string, ProjectionEdge[]>();
  // Ранги берём из полной проекции: фильтр условных рёбер и смена шага трассы
  // не должны переставлять оставшиеся подписи на другие стороны этапа.
  const loopRoutes = new Map<string, { side: "top" | "bottom"; clearance: number }>();
  const loopsByNode = new Map<string, ProjectionEdge[]>();
  for (const edge of projection.edges) {
    if (edge.selfLoop) loopsByNode.set(edge.source, [...(loopsByNode.get(edge.source) ?? []), edge]);
  }
  for (const nodeLoops of loopsByNode.values()) {
    const clearance = { top: 38, bottom: 38 };
    nodeLoops.sort((a, b) => a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
    nodeLoops.forEach((edge, index) => {
      const side = index % 2 === 0 ? "top" : "bottom";
      loopRoutes.set(edge.id, { side, clearance: clearance[side] });
      // Подписи шириной до 176px переносятся по словам. Резерв учитывает
      // длинное имя и место для отметки шага, без увеличения расстояний узлов.
      const name = names.get(edge.transitionId) ?? edge.transitionId;
      const labelRows = Math.max(1, Math.ceil(name.length / 16));
      clearance[side] += labelRows * 18 + 30;
    });
  }
  for (const edge of projection.edges) {
    if (hideLoops && edge.selfLoop && !edgeSteps.has(edge.id)) continue;
    // У каждой петли своя кривая и метка, но edgeId внутри chip остаётся
    // исходным идентификатором проекции для выбора и привязки трассы.
    const key = edge.selfLoop ? `loop:${edge.id}` : `${edge.source}=>${edge.target}`;
    groups.set(key, [...(groups.get(key) ?? []), edge]);
  }

  const ARC_CLEARANCE = 30;
  const ARC_STEP = 30;
  let backRank = 0;
  let skipRank = 0;
  const boxes = projection.nodes.map((node) => boxOf(node.id));
  const between = (a: NodeBox, b: NodeBox) =>
    boxes.filter(
      (box) =>
        box.x + box.width > Math.min(a.x, b.x) &&
        box.x < Math.max(a.x + a.width, b.x + b.width) &&
        box.layer >= Math.min(a.layer, b.layer) &&
        box.layer <= Math.max(a.layer, b.layer),
    );
  const model = { variables: [...projection.variables, ...projection.hiddenVariables] };
  const placed: Box[] = [];
  const edges: TransitionFlowEdge[] = [];
  for (const [key, group] of groups) {
    const first = group[0]!;
    const source = boxOf(first.source);
    const target = boxOf(first.target);
    const route = routeFor(source, target, first.selfLoop);
    let arcY: number | null = null;
    let arcSides: TransitionEdgeData["arcSides"];
    const loop = route === "loop" ? loopRoutes.get(first.id)! : null;
    if (loop) {
      arcY = loop.side === "top" ? source.y - loop.clearance : source.y + source.height + loop.clearance;
    } else if (route === "back" || route === "skip") {
      const span = between(source, target);
      const above = route === "back";
      arcY = above
        ? Math.min(...span.map((box) => box.y)) - ARC_CLEARANCE - backRank++ * ARC_STEP
        : Math.max(...span.map((box) => box.y + box.height)) + ARC_CLEARANCE + skipRank++ * ARC_STEP;
      // Дуга с высокой вершиной всё равно прошла бы через узел прямо над концом ребра.
      const from = span.filter(box => box.layer === source.layer);
      const to = span.filter(box => box.layer === target.layer);
      if (from.some(box => above ? box.y < source.y : box.y > source.y) ||
          to.some(box => above ? box.y < target.y : box.y > target.y)) {
        const left = (column: NodeBox[]) => Math.min(...column.map(box => box.x)) - 18;
        const right = (column: NodeBox[]) => Math.max(...column.map(box => box.x + box.width)) + 18;
        const sides = above ? { source: left(from), target: right(to) } : { source: right(from), target: left(to) };
        // После перетаскивания между обходами должно оставаться место для двух скруглений.
        if ((above ? sides.source - sides.target : sides.target - sides.source) >= 16) arcSides = sides;
      }
    }
    const [sourceHandle, targetHandle] = loop?.side === "bottom" ? ["bs", "bt"] : HANDLES_BY_ROUTE[route];
    const chips: EdgeChip[] = group.map((edge) => {
      const name = names.get(edge.transitionId) ?? edge.transitionId;
      const condition = edge.guardResidual
        ? readableCondition(model, edge.guardResidual)
        : null;
      const computed = readableEffects(
        model,
        Object.entries(edge.effectResiduals).map(([variable, value]) => ({ variable, value })),
      ).join("; ") || null;
      const traceSteps = edgeSteps.get(edge.id) ?? [];
      return {
        edgeId: edge.id,
        transitionId: edge.transitionId,
        name,
        kind: edge.kind,
        condition,
        computed,
        traceSteps,
        current: currentStep?.edgeId === edge.id,
        violation: violationActive && focusStep?.edgeId === edge.id,
        selected:
          selection?.kind === "transition" &&
          selection.transitionId === edge.transitionId &&
          (selection.edgeId === null || selection.edgeId === edge.id),
        description: describeChip(edge, name, labels, condition, computed),
      };
    });
    const inTrace = chips.some((chip) => chip.traceSteps.length > 0);
    const labelMaxWidth = route === "forward" ? Math.min(176, Math.max(96, target.x - source.x - source.width - 24)) : 176;
    const size = labelSize(chips.map((chip) => chip.name), labelMaxWidth);
    let labelAt: { x: number; y: number } | null = null;
    if (route === "forward") {
      const from = { x: source.x + source.width, y: source.y + source.height / 2 };
      const to = { x: target.x, y: target.y + target.height / 2 };
      const free = [0.5, 0.4, 0.6, 0.3, 0.7, 0.22, 0.78]
        .map((t) => forwardPoint(from, to, t))
        .find((point) => !placed.some((box) => overlaps(box, { ...point, ...size })));
      labelAt = free ?? forwardPoint(from, to, 0.5);
      // Все места на кривой заняты: подпись сдвигается вниз до свободного.
      while (!free && placed.some((box) => overlaps(box, { ...labelAt!, ...size })))
        labelAt = { x: labelAt.x, y: labelAt.y + 8 };
      placed.push({ ...labelAt, ...size });
    }
    edges.push({
      id: key,
      type: "transitions",
      source: first.source,
      target: first.target,
      sourceHandle,
      targetHandle,
      selectable: false,
      focusable: false,
      zIndex: inTrace ? 2 : 1,
      data: {
        chips,
        route,
        arcY,
        arcSides,
        loopSide: loop?.side ?? null,
        labelMaxWidth,
        labelAt,
        dimmed: trace !== null && !inTrace,
        inTrace,
        current: chips.some((chip) => chip.current),
        violation: chips.some((chip) => chip.violation),
        selected: chips.some((chip) => chip.selected),
        dashed: chips.every((chip) => chip.kind !== "unconditional"),
      },
    });
  }
  return { nodes, edges };
}
