import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { ProveryalkaApi } from "../../api/api";
import type { ArtifactEntry, ModelVersion, VerificationResult } from "../../api/types";
import { CheckArchitecture } from "./CheckArchitecture";

const VERSION: ModelVersion = {
  id: "ver_1",
  model_id: "mod_1",
  session_id: "ses_1",
  number: 2,
  parent_id: null,
  approved: false,
  spec_hash: "abcdef1234567890",
  spec: {
    schema_version: "1.0",
    name: "Заявка",
    sources: [],
    requirements: [],
    variables: [
      { id: "approved", name: "Согласована", domain: { kind: "boolean" }, initial_value: false, requirement_ids: [] },
      { id: "executed", name: "Исполнена", domain: { kind: "boolean" }, initial_value: false, requirement_ids: [] },
    ],
    transitions: [
      {
        id: "execute",
        name: "Исполнить",
        guard: { kind: "variable", name: "approved" },
        effects: [{ variable: "executed", value: { kind: "literal", value: true } }],
        requirement_ids: [],
      },
    ],
    properties: [
      {
        id: "P1",
        name: "Неисполненная без согласования",
        kind: "forbidden_state",
        predicate: {
          kind: "binary",
          op: "and",
          left: { kind: "unary", op: "not", operand: { kind: "variable", name: "approved" } },
          right: { kind: "variable", name: "executed" },
        },
        requirement_ids: [],
        explanation: "Несогласованная заявка не может быть исполнена",
      },
    ],
  },
};

const RESULT: VerificationResult = {
  schema_version: "1.0",
  spec_hash: "abcdef1234567890",
  version_id: "ver_1",
  mode: "engine",
  executed: true,
  engine: { name: "TLC", version: "2026.11.14" },
  limits: { timeout_seconds: 30, max_states: 100000, max_depth: null },
  property_id: "P1",
  status: "PROPERTY_HOLDS",
  conclusive: true,
  message: "Model checking completed.",
  trace: [],
  related_requirements: [],
  statistics: { states_generated: 12, distinct_states: 6, depth: 3, elapsed_seconds: 0.9 },
};

const ARTIFACTS: ArtifactEntry[] = [
  { name: "Spec.tla", size: 220, sha256: "a".repeat(64) },
  { name: "properties/P1/Spec.cfg", size: 73, sha256: "b".repeat(64) },
  { name: "properties/P1/tlc.stdout.log", size: 150, sha256: "c".repeat(64) },
  { name: "sany.stdout.log", size: 95, sha256: "d".repeat(64) },
];

const FILES: Record<string, string> = {
  "Spec.tla": "---- MODULE Spec ----\nInit == v_approved = FALSE\np_P1 == ~(v_executed)\n====",
  "properties/P1/Spec.cfg": "SPECIFICATION Spec\nINVARIANT TypeOK\nINVARIANT p_P1\n",
  "properties/P1/tlc.stdout.log": "Model checking completed. No error has been found.\n6 distinct states found.",
  "sany.stdout.log": "Semantic processing of module Spec",
};

function makeApi(): ProveryalkaApi {
  return {
    id: "test",
    artifactUrl: (runId: string, name: string) => `/api/checks/${runId}/artifacts/${name}`,
    downloadArtifact: vi.fn(async (_runId: string, name: string) => ({
      text: async () => FILES[name] ?? "",
    } as Blob)),
  } as unknown as ProveryalkaApi;
}

function Harness({ api, artifactsEnabled = true }: { api: ProveryalkaApi; artifactsEnabled?: boolean }) {
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  return (
    <CheckArchitecture
      api={api}
      version={VERSION}
      result={RESULT}
      runId="chk_123456"
      artifacts={{ data: ARTIFACTS, loading: false, error: null }}
      artifactsEnabled={artifactsEnabled}
      selectedFile={selectedFile}
      onSelectFile={setSelectedFile}
    />
  );
}

describe("CheckArchitecture", () => {
  it("loads Spec.tla, Spec.cfg and TLC logs inline", async () => {
    const api = makeApi();
    const user = userEvent.setup();
    render(<Harness api={api} />);

    expect(screen.getByRole("heading", { name: "Код и журналы проверки" })).toBeTruthy();
    expect(screen.getByText(/Состояний: 6/)).toBeTruthy();

    await waitFor(() => {
      const region = screen.getByRole("region", { name: "Содержимое Spec.tla" });
      expect(region.textContent).toContain("---- MODULE Spec ----");
      expect(region.querySelector(".arch-code__line.is-marked")?.textContent).toContain("p_P1 == ~(v_executed)");
    });

    await user.click(screen.getByRole("tab", { name: "Spec.cfg" }));
    await waitFor(() => {
      const region = screen.getByRole("region", { name: "Содержимое properties/P1/Spec.cfg" });
      expect(region.textContent).toContain("INVARIANT p_P1");
    });

    await user.click(screen.getByRole("tab", { name: "Журнал TLC" }));
    await waitFor(() => {
      const region = screen.getByRole("region", { name: "Содержимое properties/P1/tlc.stdout.log" });
      expect(region.textContent).toContain("6 distinct states found.");
    });
  });

  it("renders nothing when artifacts are disabled", () => {
    const api = makeApi();
    const { container } = render(<Harness api={api} artifactsEnabled={false} />);
    expect(container.firstChild).toBeNull();
  });
});
