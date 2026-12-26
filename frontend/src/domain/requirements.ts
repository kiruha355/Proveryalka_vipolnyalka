import type { BehavioralModel, ExtractedRequirement, Source, SourceRef } from "../api/types";

/** A link describes what was modelled, not a verdict on a requirement. */
export function unlinkedRequirementIds(spec: BehavioralModel): string[] {
  const linked = new Set([...spec.variables, ...spec.transitions, ...spec.properties].flatMap(item => item.requirement_ids));
  return spec.requirements.map(r => r.id).filter(id => !linked.has(id));
}

export interface RequirementIndex {
  byId: Map<string, ExtractedRequirement>;
  /** Short reader-facing label; ids like R1 are kept, opaque ids get R{n} by position. */
  label(id: string): string;
  sources: Map<string, Source>;
}

const SHORT = /^R\d+$/;

export function indexRequirements(requirements: ExtractedRequirement[], sources: Source[]): RequirementIndex {
  const byId = new Map(requirements.map((r) => [r.id, r]));
  const labels = new Map<string, string>();
  requirements.forEach((r, i) => labels.set(r.id, SHORT.test(r.id) ? r.id : `R${i + 1}`));
  return {
    byId,
    label: (id) => labels.get(id) ?? id,
    sources: new Map(sources.map((s) => [s.id, s])),
  };
}

export interface Highlight {
  start: number;
  end: number;
  requirementIds: string[];
}

const codepoints = new WeakMap<Source, { text: string; chars: string[] }>();

/** Backend offsets count Unicode code points, not UTF-16 code units. */
export function sourceChars(source: Source): readonly string[] {
  const cached = codepoints.get(source);
  if (cached?.text === source.text) return cached.chars;
  const chars = Array.from(source.text);
  codepoints.set(source, { text: source.text, chars });
  return chars;
}

/** Non-overlapping spans, preserving requirement order even for nested or repeated quotes. */
export function highlightSpans(source: Source, requirements: ExtractedRequirement[]): Highlight[] {
  const marks: { at: number; index: number; delta: number }[] = [];
  requirements.forEach((requirement, index) => {
    for (const ref of requirement.source_refs) {
      if (ref.source_id !== source.id || !refMatches(source, ref)) continue;
      marks.push({ at: ref.start, index, delta: 1 }, { at: ref.end, index, delta: -1 });
    }
  });
  const spans: Highlight[] = [];
  const active = new Map<number, number>();
  let start = 0;
  function emit(end: number) {
    if (start === end) return;
    const requirementIds = [...active.keys()].sort((a, b) => a - b).map(i => requirements[i]!.id);
    spans.push({ start, end, requirementIds });
    start = end;
  }
  for (const { at, index, delta } of marks.sort((a, b) => a.at - b.at)) {
    emit(at);
    const count = (active.get(index) ?? 0) + delta;
    if (count) active.set(index, count);
    else active.delete(index);
  }
  emit(sourceChars(source).length);
  return spans;
}

/** The server validates quotes; a mismatch here means the source changed and offsets are untrustworthy. */
export function refMatches(source: Source, ref: SourceRef): boolean {
  const chars = sourceChars(source);
  return ref.start >= 0 && ref.start < ref.end && ref.end <= chars.length
    && chars.slice(ref.start, ref.end).join("") === ref.quote;
}
