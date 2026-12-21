import { registerWorkspaceView } from "./extensions";
import { CheckView } from "../components/views/CheckView";
import { CodingAgentView } from "../components/views/CodingAgentView";
import { ModelView } from "../components/views/ModelView";
import { RequirementsView } from "../components/views/RequirementsView";
import { ReviewView } from "../components/views/ReviewView";
import { Code, Doc, Search, Shield, Table } from "../components/icons";

export function registerCoreViews(): void {
  registerWorkspaceView({
    id: "requirements", label: "Требования", icon: Doc, order: 10, component: RequirementsView,
    available: () => true,
  });
  registerWorkspaceView({ id: "model", label: "Модель", icon: Table, order: 20, component: ModelView, available: (ctx) => ctx.version !== null });
  registerWorkspaceView({ id: "check", label: "Проверка", icon: Shield, order: 30, component: CheckView, available: (ctx) => ctx.version !== null || ctx.selection.trace !== null });
  registerWorkspaceView({ id: "review", label: "Сверка", icon: Search, order: 60, component: ReviewView,
    available: (ctx) => ctx.version !== null && Boolean(ctx.capabilities.reviews && ctx.api.reviews) });
  registerWorkspaceView({ id: "coding", label: "Кодинг-агент", icon: Code, order: 70, component: CodingAgentView,
    available: (ctx) => ctx.version !== null && Boolean(ctx.capabilities.coding && ctx.api.coding) });
}
