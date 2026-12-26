"""Версионированные MCP DTO (v1 + v2); не меняют HTTP/behavior contracts."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from ..behavior.contracts import Property, Transition, Variable
from ..codegen.dto import SnapshotCandidate
from ..codegen.explore import MAX_ROWS
from ..verification.contracts import CheckLimits


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelSelector(Contract):
    model_id: StrictStr = Field(min_length=1, max_length=128)
    version_number: StrictInt = Field(ge=1)


class ModelRef(ModelSelector):
    version_id: StrictStr = Field(min_length=1, max_length=128)
    spec_hash: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")


class GetModel(Contract):
    contract_version: Literal["1.0"] = "1.0"
    model: ModelSelector


class MCPLimits(CheckLimits):
    timeout_seconds: float = Field(default=30.0, gt=0, le=60, strict=True, allow_inf_nan=False)
    max_states: StrictInt = Field(default=100_000, gt=0, le=100_000)
    max_depth: StrictInt | None = Field(default=None, ge=0, le=10_000)


class CheckBehavior(Contract):
    contract_version: Literal["1.0", "2.0"] = "1.0"
    model: ModelRef
    property_ids: list[StrictStr] | None = Field(default=None, min_length=1, max_length=32)
    limits: MCPLimits = Field(default_factory=MCPLimits)
    include_regression_diff: StrictBool = False


class GetTests(Contract):
    contract_version: Literal["1.0"] = "1.0"
    model: ModelRef
    generation_id: StrictStr = Field(min_length=1, max_length=128)
    code_hash: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")


class CompareWithCode(GetTests):
    mode: StrictStr = Field(default="stored_generation", max_length=64)
    candidate: SnapshotCandidate | None = None
    timeout_seconds: float = Field(default=120.0, gt=0, le=120, strict=True, allow_inf_nan=False)


# ---- MCP v2 DTO ----

class CreateModelV2(Contract):
    contract_version: Literal["2.0"] = "2.0"
    request_id: StrictStr = Field(min_length=1, max_length=128, description="Unique key. Reuse only on retry.")
    parent: ModelRef | None = Field(default=None, description="Latest version to revise. Omit for a new model.")
    name: StrictStr = Field(min_length=1, max_length=200)
    source_text: StrictStr = Field(min_length=1, max_length=100_000)
    requirements: dict[StrictStr, StrictStr] = Field(
        min_length=1, max_length=1000, description="Map requirement IDs to exact nonempty quotes from source_text."
    )
    variables: list[Variable] = Field(min_length=1)
    transitions: list[Transition] = Field(min_length=1)
    properties: list[Property] = Field(min_length=1)


class ListModelsV2(Contract):
    contract_version: Literal["2.0"] = "2.0"
    session_id: StrictStr | None = Field(default=None, max_length=128)
    approved_only: StrictBool = False
    limit: StrictInt = Field(default=20, ge=1, le=100)
    offset: StrictInt = Field(default=0, ge=0, le=10_000)


BundleSection = Literal["manifest", "spec_md", "model", "tla", "tlc_report", "conformance", "regressions"]


class BundleModelSelector(Contract):
    model_id: StrictStr = Field(min_length=1, max_length=128)
    version_number: StrictInt | None = Field(default=None, ge=1)
    resolve: Literal["latest_approved", "latest"] = "latest_approved"
    expected_spec_hash: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class GetSpecBundleV2(Contract):
    contract_version: Literal["2.0"] = "2.0"
    model: BundleModelSelector
    sections: list[BundleSection] = Field(
        default_factory=lambda: ["manifest", "spec_md", "tlc_report", "regressions"],
        min_length=1,
        max_length=7,
    )
    conformance_offset: StrictInt = Field(default=0, ge=0)
    conformance_limit: StrictInt = Field(default=200, ge=1, le=1000)


class ConformanceChallengeCreate(Contract):
    action: Literal["challenge_create"]
    include_dynamic_cases: StrictInt = Field(default=30, ge=0, le=200)
    max_static_cases: StrictInt = Field(default=MAX_ROWS, ge=1, le=MAX_ROWS)
    include_regressions: StrictBool = True


class ObservedOutcome(Contract):
    case_id: StrictStr = Field(min_length=1, max_length=128)
    status: Literal["applied", "rejected", "error"]
    next: dict | None = None
    code: StrictStr | None = Field(default=None, max_length=64)
    message: StrictStr | None = Field(default=None, max_length=500)


class ObservedTrace(Contract):
    trace_id: StrictStr = Field(min_length=1, max_length=128)
    initial_state: dict
    steps: list[dict]


class ConformanceChallengeSubmit(Contract):
    action: Literal["challenge_submit"]
    challenge_id: StrictStr = Field(min_length=1, max_length=128)
    driver_language: StrictStr = Field(min_length=1, max_length=64)
    driver_entry: StrictStr = Field(min_length=1, max_length=300)
    initial_state: dict | None = None
    repo_commit_sha: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    workspace_tree_hash: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # The HTTP byte limit bounds this request. The issued challenge determines
    # the valid IDs and trace lengths, including regressions longer than 200 steps.
    outcomes: list[ObservedOutcome]
    traces: list[ObservedTrace] = Field(default_factory=list)


class ConformanceSandboxRun(Contract):
    action: Literal["sandbox_run"]
    coding_session_id: StrictStr = Field(min_length=1, max_length=128)
    driver_command: list[StrictStr] = Field(min_length=1, max_length=16)
    include_dynamic_cases: StrictInt = Field(default=30, ge=0, le=200)
    timeout_seconds: float = Field(default=120.0, gt=0, le=300, strict=True, allow_inf_nan=False)


ConformanceRequest = Annotated[
    ConformanceChallengeCreate | ConformanceChallengeSubmit | ConformanceSandboxRun,
    Field(discriminator="action"),
]


class VerifyConformanceV2(Contract):
    contract_version: Literal["2.0"] = "2.0"
    model: ModelRef
    conformance_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    request: ConformanceRequest


class EmpiricalReceiptInput(Contract):
    command: StrictStr = Field(min_length=1, max_length=500)
    purpose: Literal["build", "unit_test", "integration_test", "lint", "typecheck", "smoke", "inspect"]
    exit_code: StrictInt
    duration_ms: StrictInt | None = Field(default=None, ge=0)
    output_excerpt: StrictStr = Field(default="", max_length=4000)


class EnvLimitationInput(Contract):
    category: Literal[
        "NO_NETWORK", "MISSING_CREDENTIAL", "MISSING_EXTERNAL_SERVICE",
        "MISSING_TOOLCHAIN", "BUILD_DEPENDENCY_UNAVAILABLE", "UNSUPPORTED_OS_OR_ARCH",
        "RESOURCE_LIMIT", "SANDBOX_UNAVAILABLE",
    ]
    scope: StrictStr = Field(min_length=1, max_length=300)
    reason: StrictStr = Field(min_length=1, max_length=1000)


class RepoContextExcerpt(Contract):
    path: StrictStr = Field(min_length=1, max_length=300)
    content: StrictStr = Field(max_length=32_000)


class JudgeDiffV2(Contract):
    contract_version: Literal["2.0"] = "2.0"
    model: ModelRef
    diff: StrictStr = Field(min_length=1, max_length=400_000)
    conformance_run_id: StrictStr | None = Field(default=None, max_length=128)
    driver_source: RepoContextExcerpt | None = None
    repo_context: list[RepoContextExcerpt] = Field(default_factory=list, max_length=15)
    empirical_receipts: list[EmpiricalReceiptInput] = Field(default_factory=list, max_length=30)
    env_limitations: list[EnvLimitationInput] = Field(default_factory=list, max_length=20)
    receipt_trust: Literal["server_sandbox", "client_reported"] = "client_reported"


class ToolResult(Contract):
    contract_version: Literal["1.0"] = "1.0"
    model_ref: ModelRef | None
    status: Literal["completed", "unsupported", "error"]
    data: dict = Field(default_factory=dict)
    error: dict | None = None
    limits: dict
