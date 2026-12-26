from typing import Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from ...contracts import Contract, Session, Source


class RepositoryBranchQuery(Contract):
    remote_url: StrictStr = Field(min_length=1, max_length=500)
    credential_ref: StrictStr | None = Field(default=None, min_length=1, max_length=100)
    page: StrictInt = Field(default=1, ge=1, le=10000)


class RepositoryBranch(Contract):
    name: StrictStr = Field(min_length=1, max_length=1024)
    commit_sha: StrictStr = Field(pattern=r"^[a-f0-9]{40}$")


class RepositoryBranches(Contract):
    default_branch: StrictStr | None
    branches: list[RepositoryBranch]
    has_more: bool


class RepositoryRefresh(Contract):
    ref: StrictStr = Field(default="HEAD", min_length=1, max_length=1024)
    credential_ref: StrictStr | None = Field(default=None, min_length=1, max_length=100)
    expected_commit_sha: StrictStr | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")


class RepositoryImport(RepositoryRefresh):
    remote_url: StrictStr = Field(min_length=1, max_length=500)


class RepositoryFile(Contract):
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int
    lines: int
    provenance_url: str


class RepositorySnapshot(Contract):
    id: str
    session_id: str
    remote_url: str
    commit_sha: str
    branch: str | None = None
    manifest_sha256: str
    parent_snapshot_id: str | None
    created_at: str
    files: list[RepositoryFile]
    excluded: dict[str, int]
    policy_version: str


class SessionRepositoryImport(Contract):
    session: Session
    snapshot: RepositorySnapshot


class RepositoryRange(Contract):
    path: StrictStr = Field(min_length=1, max_length=1000)
    sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    start_line: StrictInt = Field(ge=1)
    end_line: StrictInt = Field(ge=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.end_line < self.start_line:
            raise ValueError("end_line must be at least start_line")
        return self


class RepositorySelection(Contract):
    manifest_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    files: list[RepositoryRange] = Field(min_length=1, max_length=20)
    query: StrictStr | None = Field(default=None, max_length=500)


class RepositoryScope(Contract):
    query: StrictStr = Field(default="", max_length=500)
    extend: StrictBool = False


class RepositoryPlan(Contract):
    selection: RepositorySelection
    indexed_file_count: int
    selected_line_count: int
    coverage: Literal["complete", "partial"]


class RepositoryExcerpt(RepositoryRange):
    text: str
    provenance_url: str
    source_start: int
    source_end: int


class RepositorySelectionRequest(RepositorySelection):
    files: list[RepositoryRange] = Field(default_factory=list, max_length=20)
    query: StrictStr | None = Field(default=None, max_length=500)
    auto_select: bool = Field(default=False, strict=True)


class RepositoryContext(Contract):
    snapshot_id: str
    commit_sha: str
    manifest_sha256: str
    excerpts: list[RepositoryExcerpt]
    source: Source
