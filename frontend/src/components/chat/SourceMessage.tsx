import type { ReactNode } from "react";
import type { DocumentSource } from "../../api/types";
import { repositoryCommit } from "../repositories/RepositoryCitation";

/** A material the user sent: its name in the timeline, the text the agent received on demand. */
export function SourceMessage({ text, document }: { text: string; document?: DocumentSource }): ReactNode {
  const commit = repositoryCommit(text);
  if (commit) {
    const address = /"provenance": "(https?:\/\/[^"]+?)\/(?:-\/)?blob\//.exec(text)?.[1];
    const scope = /\nRequested analysis scope: ("(?:[^"\\\n]|\\.)*")\n/.exec(text)?.[1];
    const files = [...text.matchAll(/^\{"path": ("(?:[^"\\\n]|\\.)*"), "sha256"/gm)].map((match) => JSON.parse(match[1]!) as string);
    return <>
      <span>Репозиторий {address ? address.replace(/^https?:\/\//, "") : commit.slice(0, 12)}</span>
      {scope && <span className="source-message__scope">{JSON.parse(scope) as string}</span>}
      <details className="source-message"><summary>Прочитанные файлы</summary>
        <ul>{[...new Set(files)].map((path) => <li key={path}><code>{path}</code></li>)}</ul>
      </details>
    </>;
  }
  if (document) {
    return <>
      <span>Файл {document.filename}</span>
      <details className="source-message"><summary>Текст файла</summary><div>{text}</div></details>
    </>;
  }
  if (text.length <= 300) return text;
  const start = text.slice(0, 142);
  const excerpt = start.match(/^.{36,}[.!?](?=\s)/)?.[0] ?? start.replace(/\s+\S*$/, "").trimEnd() + "…";
  return <>
    <span className="source-message__excerpt">{excerpt}</span>
    <details className="source-message"><summary>Весь текст</summary><div className="msg__text">{text}</div></details>
  </>;
}
