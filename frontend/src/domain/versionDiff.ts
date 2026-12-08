import type { BehavioralModel } from "../api/types";

import type { Expression } from "../api/types";
import { readableCondition, readableEffect, type NameOf } from "./readable";

export interface ElementChange {
  section: "variables" | "transitions" | "properties" | "requirements";
  id: string;
  name: string;
  change: "added" | "removed" | "changed";
  /** Top-level fields that differ, for "changed". */
  fields: string[];
  /** For transitions: effect lines added and removed, e.g. "Согласована: нет". */
  effects?: { added: string[]; removed: string[] };
  /** For transitions: previous and current guard expression text. */
  guard?: { before: string; after: string };
}

// Quote offsets move whenever earlier source text changes; only the wording matters for a reader.
function comparable(section: ElementChange["section"], element: Record<string, unknown>): Record<string, unknown> {
  if (section !== "requirements") return element;
  const refs = (element.source_refs as { quote: string }[] | undefined) ?? [];
  return { ...element, source_refs: refs.map((r) => r.quote) };
}

function effectLines(element: Record<string, unknown>, name: NameOf): string[] {
  const effects = (element.effects as { variable: string; value: Expression }[] | undefined) ?? [];
  return effects.map((e) => readableEffect(e.variable, e.value, name));
}

const SECTIONS = ["requirements", "variables", "transitions", "properties"] as const;

function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((k) => `${JSON.stringify(k)}:${canonical((value as Record<string, unknown>)[k])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

export function sameJson(a: unknown, b: unknown): boolean {
  return canonical(a) === canonical(b);
}

/** Element-level comparison of two immutable versions, keyed by element id. */
export function diffModels(before: BehavioralModel, after: BehavioralModel): ElementChange[] {
  const changes: ElementChange[] = [];
  const name: NameOf = (id) => [...after.variables, ...before.variables].find((v) => v.id === id)?.name ?? id;
  for (const section of SECTIONS) {
    const old = new Map<string, Record<string, unknown>>(
      (before[section] as unknown as Record<string, unknown>[]).map((e) => [String(e.id), e]),
    );
    const now = new Map<string, Record<string, unknown>>(
      (after[section] as unknown as Record<string, unknown>[]).map((e) => [String(e.id), e]),
    );
    for (const [id, element] of now) {
      const title = String(element.name ?? element.text ?? id);
      const previous = old.get(id);
      if (!previous) {
        changes.push({ section, id, name: title, change: "added", fields: [] });
        continue;
      }
      const a = comparable(section, previous);
      const b = comparable(section, element);
      const fields = [...new Set([...Object.keys(a), ...Object.keys(b)])].filter((k) => !sameJson(a[k], b[k]));
      if (!fields.length) continue;
      const change: ElementChange = { section, id, name: title, change: "changed", fields };
      if (section === "transitions" && fields.includes("guard")) {
        change.guard = {
          before: readableCondition(previous.guard as Expression, name),
          after: readableCondition(element.guard as Expression, name),
        };
      }
      if (section === "transitions" && fields.includes("effects")) {
        const before = effectLines(previous, name);
        const after = effectLines(element, name);
        change.effects = { added: after.filter((l) => !before.includes(l)), removed: before.filter((l) => !after.includes(l)) };
      }
      changes.push(change);
    }
    for (const [id, element] of old) {
      if (!now.has(id)) changes.push({ section, id, name: String(element.name ?? element.text ?? id), change: "removed", fields: [] });
    }
  }
  return changes;
}
