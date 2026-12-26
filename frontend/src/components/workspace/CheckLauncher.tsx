import type { ModelVersion } from "../../api/types";
import { Play } from "../icons";

export function CheckLauncher({version, busy, editing, onRun}: {version: ModelVersion; busy: boolean; editing?: boolean; onRun(): void}) {
  return <button type="button" className="button button--primary" disabled={busy || version.spec.properties.length === 0}
    aria-describedby={editing ? "draft-check-note" : undefined}
    onClick={onRun} title={version.spec.properties.length === 0 ? "В модели нет правил для проверки. Опишите правило в чате." : undefined}>
    {busy ? <span className="spinner spinner--light" aria-hidden="true"/> : <Play size={15}/>} {editing ? "Проверить без черновика" : "Проверить правила"}
  </button>;
}
