import { registerExtension, type ExtensionModule } from "../app/extensions";
import type { FileContextRef } from "../api/types";

// Feature packages live outside frontend/ (repo-root frontend-extensions/).
// The glob resolves to nothing when the directory is absent, so the core app
// builds and runs without them.
interface ConfigurableModule extends ExtensionModule {
  setGraphDraftOwner?: (api: {id: string; ownerId?: string} | null) => void;
  clearGraphDrafts?: (api: {id: string; ownerId?: string}, sessionId?: string) => void;
  setProjectFocus?: (focus: {path: string; generationId: string; versionId: string; sha256: string} | null) => void;
  configureProjectFiles?: (options: {provider: unknown} | null) => void;
  createCodegenProvider?: (options?: {baseUrl?: string; fetch?: typeof fetch}) => unknown;
}
const modules = import.meta.glob<ConfigurableModule>("../../../frontend-extensions/src/host/extension.ts", { eager: true });

export function loadExtensions(): string[] {
  const loaded: string[] = [];
  for (const [path, module] of Object.entries(modules)) {
    registerExtension(module);
    loaded.push(path);
  }
  return loaded;
}

/** Keep code generation on the same backend as the selected API adapter. */
export function configureFilesForAdapter(adapter: "http" | "demo", baseUrl = "", fetcher?: typeof fetch): void {
  for (const module of Object.values(modules)) {
    if (!module.configureProjectFiles || !module.createCodegenProvider) continue;
    module.configureProjectFiles(adapter === "demo" ? null : {provider: module.createCodegenProvider({baseUrl, fetch: fetcher})});
  }
}

export function focusGeneratedFile(ref: Pick<FileContextRef, "path" | "generation_id" | "version_id" | "sha256">): void {
  for (const module of Object.values(modules)) module.setProjectFocus?.({
    path: ref.path, generationId: ref.generation_id, versionId: ref.version_id, sha256: ref.sha256,
  });
}

export function clearGeneratedFileFocus(): void {
  for (const module of Object.values(modules)) module.setProjectFocus?.(null);
}

export function clearGraphDrafts(api: {id: string; ownerId?: string}, sessionId?: string): void {
  for (const module of Object.values(modules)) module.clearGraphDrafts?.(api, sessionId);
}

export function setGraphDraftOwner(api: {id: string; ownerId?: string} | null): void {
  for (const module of Object.values(modules)) module.setGraphDraftOwner?.(api);
}
