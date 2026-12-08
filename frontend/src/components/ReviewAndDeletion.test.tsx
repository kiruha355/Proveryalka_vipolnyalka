import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { App } from "../App";
import { registerCoreViews } from "../app/coreViews";
import { DemoApi } from "../api/demo";
import { ApiError } from "../api/errors";
import type { ProveryalkaApi } from "../api/api";
import type { ModelReview, ReviewApi } from "../api/reviews";
import type { Run } from "../api/types";
import { SessionView } from "./SessionView";

const SESSION = "demo_s_order";
beforeEach(() => {
  localStorage.clear();
  window.location.hash = "";
  registerCoreViews();
  // jsdom has no modal dialogs.
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
});

async function setup(view: string) {
  const api = new DemoApi() as ProveryalkaApi;
  const versions = await api.listVersions("demo_m_order");
  const capabilities = { ...await api.capabilities(), agent: true, reviews: true, repositories: true, sourceAttachments: true };
  const session = await api.getSession(SESSION);
  const run: Run = { run_id: "agent_new", session_id: SESSION, state: "running", version_id: null, error_code: null };
  return { api, versions, capabilities, run, show: (version: number) => render(
    <SessionView api={api} capabilities={capabilities} sessionId={SESSION} listed={session}
      route={{ sessionId: SESSION, modelId: "demo_m_order", version, view }} navigate={vi.fn()} />) };
}

it("reviews the selected version, keeps the running request across tabs and applies an agreed feature", async () => {
  const { api, versions, run, show } = await setup("review");
  const version = versions[0]!;
  const transition = version.spec.transitions[0]!;
  const ref = version.spec.requirements[0]!.source_refs[0]!;
  const review: ModelReview = {
    id: "review_1", version_id: version.id, created_at: "2026-12-08T00:00:00Z", mode: "impact", feature: "Вернуть заявку в работу",
    source_id: ref.source_id, summary: "Нужен новый переход.",
    findings: [{ kind: "impact", text: "Добавить возврат.", element_id: transition.id, source_ref: ref, location: { path: "app/order.py", start_line: 7, end_line: 9 } }],
  };
  let finish!: (value: ModelReview) => void;
  const reviews: ReviewApi = {
    list: vi.fn(async () => []),
    create: vi.fn(() => new Promise<ModelReview>((resolve) => { finish = resolve; })),
    apply: vi.fn(async () => run),
  };
  const repositories = { list: async () => [{ id: "snap", remote_url: "https://example.com/a.git", commit_sha: "a".repeat(40), created_at: "2026-12-08T00:00:00Z" }] };
  Object.assign(api, { reviews, repositories });
  const first = show(version.number);
  fireEvent.change(await screen.findByLabelText("Описание функции *"), { target: { value: " Вернуть заявку в работу " } });
  fireEvent.click(screen.getByRole("button", { name: "Оценить влияние" }));
  expect(reviews.create).toHaveBeenCalledWith(SESSION, version.id, { snapshot_id: "snap", feature: "Вернуть заявку в работу" }, expect.any(String));
  first.unmount();

  show(version.number);
  expect(await screen.findByText("Агент ищет затронутые правила и код")).toBeVisible();
  finish(review);
  const article = await screen.findByRole("article", { name: "Вернуть заявку в работу" });
  expect(within(article).getByText("app/order.py:7")).toBeVisible();
  expect(within(article).getByRole("button", { name: transition.name })).toBeEnabled();
  fireEvent.click(await within(article).findByRole("button", { name: "Согласовать и построить новую версию" }));
  await waitFor(() => expect(reviews.apply).toHaveBeenCalledWith(SESSION, version.id, "review_1"));
  expect(reviews.create).toHaveBeenCalledTimes(1);
});

it("continues the dialogue from the version selected in the workspace", async () => {
  const { api, versions, run, show } = await setup("model");
  const [older, latest] = [versions[0]!, versions.at(-1)!];
  const dialogue = await api.getDialogue!(SESSION);
  api.getDialogue = async () => ({ ...dialogue, status: "ready", questions: [],
    model: { model_id: latest.model_id, version_id: latest.id, number: latest.number, spec_hash: latest.spec_hash } });
  const send = vi.fn<ProveryalkaApi["sendMessage"]>(async () => run);
  api.sendMessage = send;
  show(older.number);
  expect(await screen.findByText(`Сообщение продолжит версию ${older.number}`)).toBeVisible();
  const field = screen.getByRole("textbox", { name: "Сообщение агенту" });
  fireEvent.change(field, { target: { value: "Добавь возврат" } });
  fireEvent.keyDown(field, { key: "Enter" });
  await waitFor(() => expect(send).toHaveBeenCalledWith(SESSION, { text: "Добавь возврат", base_version_id: older.id }, expect.any(String), expect.anything()));
});

it("deletes a chat after confirmation and keeps it while work is running", async () => {
  const api = new DemoApi() as DemoApi & ProveryalkaApi;
  const capabilities = await api.capabilities();
  api.capabilities = async () => ({ ...capabilities, deleteSessions: true });
  const list = await api.listSessions();
  const target = list[0]!;
  let left = list;
  api.listSessions = async () => left;
  api.deleteSession = vi.fn<NonNullable<ProveryalkaApi["deleteSession"]>>()
    .mockRejectedValueOnce(new ApiError("http", "Busy", { status: 409, code: "SESSION_DELETE_BUSY" }))
    .mockImplementationOnce(async () => { left = list.slice(1); });
  render(<App initialApi={api} />);
  fireEvent.click(await screen.findByRole("button", { name: `Удалить чат «${target.title}»` }));
  const dialog = screen.getByRole("dialog", { name: "Удалить чат?" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Удалить" }));
  expect(await within(dialog).findByText(/В чате ещё идёт работа/)).toBeVisible();
  fireEvent.click(within(dialog).getByRole("button", { name: "Удалить" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: `Удалить чат «${target.title}»` })).not.toBeInTheDocument());
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Новый чат" })).toHaveFocus();
});
