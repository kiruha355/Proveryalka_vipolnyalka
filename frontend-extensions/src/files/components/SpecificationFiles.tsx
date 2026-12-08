import { useMemo, useRef, useState } from "react";
import type { GeneratedFileEntry, Specification } from "../contract";
import { buildFileTree } from "../tree";
import { CodeViewer } from "./CodeViewer";
import { FileTree } from "./FileTree";
import { ProjectSourcePane } from "./ProjectSourcePane";

const NONE = new Set<string>();

/** Файлы спецификации TLA+ выбранной версии. */
export function SpecificationFiles({ specification }: { specification: Specification }) {
  const entries = useMemo<GeneratedFileEntry[]>(
    () => specification.files.map((file) => ({
      path: file.path,
      size: file.content.length,
      sha256: "",
      role: "source",
      media_type: "text/plain",
      explanation: file.explanation,
      requirement_ids: [],
      elements: [],
    })),
    [specification],
  );
  const tree = useMemo(() => buildFileTree(entries), [entries]);
  const [path, setPath] = useState(specification.files[0]?.path ?? null);
  const [view, setView] = useState<"files" | "code">("code");
  const codeButton = useRef<HTMLButtonElement>(null);
  const entry = entries.find((item) => item.path === path);
  const text = specification.files.find((item) => item.path === path)?.content;
  return (
    <div className="pv-files__content">
      <ProjectSourcePane view={view} onViewChange={setView} hasFile={path !== null} codeButtonRef={codeButton}>
        {[
          <FileTree key="tree" root={tree} rootLabel={specification.name} expanded={NONE} selectedPath={path}
            onToggle={() => undefined}
            onOpen={(next) => {
              setPath(next);
              setView("code");
              codeButton.current?.focus();
            }} />,
          <div key="code" className="pv-viewer">
            <header className="pv-viewer__head">{path}</header>
            {entry && text !== undefined && (
              <CodeViewer entry={entry} text={text} highlight={null} onHighlight={() => undefined} />
            )}
          </div>,
        ]}
      </ProjectSourcePane>
    </div>
  );
}
