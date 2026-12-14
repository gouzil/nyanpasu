from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nyanpasu.instruction_docs import InstructionDocumentSettings
from nyanpasu_yunxiao.models import YunxiaoRepoSettings
from nyanpasu_yunxiao_reviewer.projections import RepoProjections  # noqa: TC001

REVIEW_KIND = "yunxiao_reviewer.review"


class YunxiaoReviewerModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class YunxiaoReviewerRepoSettings(YunxiaoRepoSettings):
    projections: RepoProjections | None = None


class YunxiaoReviewerConfig(YunxiaoReviewerModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    repos: dict[str, YunxiaoReviewerRepoSettings] = Field(default_factory=dict)
    agent_name: str = "Nyanpasu"
    agent_login: str | None = None
    agent_user_id: str | None = None
    auto_detect_agent: bool = True
    review_language: str = "Chinese"
    webhook_secret: str | None = Field(default=None, repr=False)
    instruction_docs: tuple[InstructionDocumentSettings, ...] = ()
    poll_enabled: bool = True
    poll_interval_seconds: int = Field(default=600, gt=0)
    poll_review_existing: bool = False
    poll_comments: bool = True
    dry_run: bool = False
    post_reviews: bool = True
    inline_comments: bool = True
    max_inline_comments: int = Field(default=20, ge=0, le=100)
    ci_max_runs: int = Field(default=10, ge=1, le=50)
    ci_log_jobs: int = Field(default=3, ge=0, le=10)
    yx_llm_bin: str | None = "yx-llm"
    yx_llm_timeout_seconds: float = Field(default=120, gt=0)
    submit_review_opinion: bool = False
    codenip_skill: Path | None = None

    @field_validator("codenip_skill")
    @classmethod
    def _absolute_codenip_path(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("codenip_skill must be an absolute path to the installed SKILL.md")
        return value

    @field_validator("repos", mode="after")
    @classmethod
    def _repo_keys(cls, value: dict[str, YunxiaoReviewerRepoSettings]) -> dict[str, YunxiaoReviewerRepoSettings]:
        return {str(key): settings.model_copy(update={"repo": str(key)}) for key, settings in value.items()}

    @property
    def can_publish(self) -> bool:
        return self.post_reviews and not self.dry_run


class ReviewFinding(YunxiaoReviewerModel):
    path: str = Field(min_length=1)
    line: int = Field(gt=0)
    body: str = Field(min_length=1)
    severity: str = "medium"
