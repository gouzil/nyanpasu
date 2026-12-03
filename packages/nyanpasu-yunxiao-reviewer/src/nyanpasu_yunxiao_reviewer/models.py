from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nyanpasu.instruction_docs import InstructionDocumentSettings
from nyanpasu_yunxiao.models import YunxiaoRepoSettings

REVIEW_KIND = "yunxiao_reviewer.review"


class YunxiaoReviewerModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class YunxiaoReviewerConfig(YunxiaoReviewerModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    repos: dict[str, YunxiaoRepoSettings] = Field(default_factory=dict)
    agent_name: str = "Nyanpasu"
    review_language: str = "Chinese"
    webhook_secret: str | None = Field(default=None, repr=False)
    instruction_docs: tuple[InstructionDocumentSettings, ...] = ()
    poll_enabled: bool = True
    poll_interval_seconds: int = Field(default=600, gt=0)
    poll_review_existing: bool = False
    dry_run: bool = False
    post_reviews: bool = True

    @field_validator("repos", mode="after")
    @classmethod
    def _repo_keys(cls, value: dict[str, YunxiaoRepoSettings]) -> dict[str, YunxiaoRepoSettings]:
        return {str(key): settings.model_copy(update={"repo": str(key)}) for key, settings in value.items()}

    @property
    def can_publish(self) -> bool:
        return self.post_reviews and not self.dry_run
