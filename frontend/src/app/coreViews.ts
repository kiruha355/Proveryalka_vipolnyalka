import { lazy } from "react";
import { registerWorkspaceView } from "./extensions";
import { ModelView } from "../components/views/ModelView";
import { RequirementsView } from "../components/views/RequirementsView";
import { Doc, Search, Shield, Table } from "../components/icons";

const CheckView = lazy(() => import("../components/views/CheckView").then(m => ({ default: m.CheckView })));
const ReviewView = lazy(() => import("../components/views/ReviewView").then(m => ({ default: m.ReviewView })));

export function registerCoreViews(): void {
  registerWorkspaceView({
    id: "requirements", label: "Требования", icon: Doc, order: 10, component: RequirementsView,
    available: () => true,
  });
  registerWorkspaceView({ id: "model", label: "Модель", icon: Table, order: 20, component: ModelView, available: (ctx) => ctx.version !== null });
  registerWorkspaceView({ id: "check", label: "Проверка", icon: Shield, order: 30, component: CheckView, available: (ctx) => ctx.version !== null || ctx.selection.trace !== null });
  registerWorkspaceView({ id: "review", label: "Сверка", icon: Search, order: 60, component: ReviewView,
    available: (ctx) => ctx.version !== null && Boolean(ctx.capabilities.reviews && ctx.api.reviews) });
}
