// The application registers tabs without importing the full public library.
import "../styles/extensions.css";
import { lazy } from "react";
import { createViews } from "./views";

export const { workspaceViews } = createViews(
  lazy(() => import("../graph/components/StateGraphWorkspace").then(m => ({ default: m.StateGraphWorkspace }))),
  lazy(() => import("../files/components/ProjectFilesView").then(m => ({ default: m.ProjectFilesView }))),
);
export { clearGraphDrafts, setGraphDraftOwner } from "../graph/draft-store";
export { inspectorSections } from "./views";
export { configureProjectFiles, setProjectFocus } from "./project-files";
export { createCodegenProvider } from "../files/provider";
