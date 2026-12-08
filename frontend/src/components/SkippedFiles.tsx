import type { SkippedFile } from "../api/types";

/** What the server could not turn into text: archive members, scanned pages, mail attachments. */
export function SkippedFiles({ files }: { files?: SkippedFile[] }) {
  if (!files?.length) return null;
  return (
    <details className="skipped-files">
      <summary>Что не вошло в текст</summary>
      <ul>{files.map((file) => <li key={file.path}><span>{file.path}</span>: {file.reason}</li>)}</ul>
    </details>
  );
}
