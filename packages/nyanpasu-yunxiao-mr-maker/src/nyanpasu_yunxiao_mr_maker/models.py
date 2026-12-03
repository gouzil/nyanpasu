from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nyanpasu.instruction_docs import InstructionDocumentSettings
from nyanpasu_yunxiao.models import YunxiaoRepoSettings

CREATE_KIND = "yunxiao_mr_maker.create"
FOLLOWUP_KIND = "yunxiao_mr_maker.followup"


class YunxiaoMrMakerModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class YunxiaoMrMakerConfig(YunxiaoMrMakerModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    repos: dict[str, YunxiaoRepoSettings] = Field(default_factory=dict)
    instruction_docs: tuple[InstructionDocumentSettings, ...] = ()
    branch_prefix: str = "nyanpasu"
    default_base_branch: str = "main"
    dry_run: bool = False
    draft: bool = False
    follow_up_enabled: bool = True
    follow_up_interval_seconds: int = Field(default=600, gt=0)
    ci_max_runs: int = Field(default=10, ge=1, le=50)
    ci_log_jobs: int = Field(default=3, ge=0, le=10)
    git_author_name: str | None = None
    git_author_email: str | None = None
    extra_prompt: str = ""

    @field_validator("repos", mode="after")
    @classmethod
    def _repo_keys(cls, value: dict[str, YunxiaoRepoSettings]) -> dict[str, YunxiaoRepoSettings]:
        return {str(key): settings.model_copy(update={"repo": str(key)}) for key, settings in value.items()}

    @property
    def can_publish(self) -> bool:
        return not self.dry_run


class CreateMergeRequestTaskRequest(YunxiaoMrMakerModel):
    repo: str
    task: str
    base_branch: str | None = None
    title: str | None = None
    body: str | None = None
    branch_name: str | None = None
    commit_message: str | None = None
    context_key: str | None = None
    task_id: str | None = None
    draft: bool | None = None
    dry_run: bool | None = None

    @field_validator("task", "repo")
    @classmethod
    def _nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must be nonempty")
        return value


class MergeRequestPlan(YunxiaoMrMakerModel):
    repo: str
    base_branch: str
    branch_name: str
    title: str
    body: str
    task: str
    commit_message: str | None = None
    draft: bool = False
    dry_run: bool = False
    git_author_name: str | None = None
    git_author_email: str | None = None
    remote_url: str | None = None


class MergeRequestPublishMetadata(MergeRequestPlan):
    context_key: str
    existing_mr_iid: int | None = None
    existing_mr_url: str | None = None


class ManagedMergeRequest(YunxiaoMrMakerModel):
    task_id: str
    repo: str
    mr_iid: int
    mr_url: str
    branch_name: str
    base_branch: str
    title: str
    body: str
    task: str
    context_key: str
    last_digest: str = ""
    active: bool = True
    created_at: float
    updated_at: float


class MergeRequestResult(YunxiaoMrMakerModel):
    task_id: str
    status: str
    repo: str
    branch_name: str
    mr_iid: int | None = None
    mr_url: str | None = None
    error: str | None = None
    updated_at: float
