from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nyanpasu.config import EnvCommand
from nyanpasu.environment import resolve_env_value
from nyanpasu.instruction_docs import InstructionDocumentSettings
from nyanpasu.memory import MemoryAccess

DEFAULT_ENDPOINT = "openapi-rdc.aliyuncs.com"
OPEN_STATES = frozenset({"UNDER_DEV", "UNDER_REVIEW", "TO_BE_MERGED", "OPENED"})


class YunxiaoModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class YunxiaoIntegrationConfig(YunxiaoModel):
    """Yunxiao OpenAPI settings with credentials resolved when the plugin starts."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    endpoint: str = DEFAULT_ENDPOINT
    organization: str
    token: str | None = Field(default=None, repr=False)
    token_env: str | None = None

    @field_validator("endpoint", "organization")
    @classmethod
    def _nonempty(cls, value: str) -> str:
        if not value.strip() or "\0" in value:
            raise ValueError("Yunxiao endpoint and organization must be nonempty and contain no NUL")
        return value.strip()

    @field_validator("token", "token_env")
    @classmethod
    def _nonempty_credential(cls, value: str | None) -> str | None:
        if value is not None and (not value or "\0" in value):
            raise ValueError("Yunxiao credential settings must be nonempty and contain no NUL")
        return value

    @property
    def resolved_token(self) -> str:
        if self.token:
            return self.token
        if self.token_env:
            token = os.getenv(self.token_env)
            if not token:
                raise ValueError(f"integrations.yunxiao.token_env: {self.token_env} is missing or empty")
            return token
        raise ValueError("integrations.yunxiao requires token or token_env")

    @property
    def api_base(self) -> str:
        endpoint = self.endpoint.rstrip("/")
        if not endpoint.startswith(("http://", "https://")):
            endpoint = f"https://{endpoint}"
        return endpoint

    def headers(self) -> dict[str, str]:
        return {"x-yunxiao-token": self.resolved_token, "Content-Type": "application/json"}


class YunxiaoRepoSettings(YunxiaoModel):
    repo: str = ""
    repo_id: int
    local_path: Path
    git_remote: str | None = None
    base_branches: tuple[str, ...] = ()
    instruction_docs: tuple[InstructionDocumentSettings, ...] = ()
    memory: MemoryAccess | None = None

    @field_validator("local_path", mode="before")
    @classmethod
    def _local_path(cls, value: Any) -> Path:
        return Path(value).expanduser().resolve()

    @field_validator("base_branches", mode="before")
    @classmethod
    def _base_branches(cls, value: Any) -> tuple[str, ...]:
        return as_str_tuple(value)

    def memory_access(self, repo: str) -> MemoryAccess:
        if self.memory is not None:
            return self.memory
        domain = f"shared:yunxiao:{repo}"
        return MemoryAccess(read_domains=("public", domain), write_domain=domain)


class ChangedFile(YunxiaoModel):
    path: str
    old_path: str
    additions: int = 0
    deletions: int = 0
    binary: bool = False
    new_file: bool = False
    deleted_file: bool = False
    renamed_file: bool = False

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> ChangedFile:
        return cls(
            path=str(data.get("newPath") or data.get("oldPath") or ""),
            old_path=str(data.get("oldPath") or data.get("newPath") or ""),
            additions=int(data.get("addLines") or 0),
            deletions=int(data.get("delLines") or 0),
            binary=bool(data.get("isBinary", False)),
            new_file=bool(data.get("newFile", False)),
            deleted_file=bool(data.get("deletedFile", False)),
            renamed_file=bool(data.get("renamedFile", False)),
        )


class PatchSet(YunxiaoModel):
    commit_id: str
    patch_set_id: str
    version_no: int
    item_type: str
    ref: str = ""

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> PatchSet:
        return cls(
            commit_id=str(data.get("commitId") or ""),
            patch_set_id=str(data.get("patchSetBizId") or ""),
            version_no=int(data.get("versionNo") or 0),
            item_type=str(data.get("relatedMergeItemType") or ""),
            ref=str(data.get("ref") or ""),
        )


class ChangeRequest(YunxiaoModel):
    repo: str
    repo_id: int
    iid: int
    biz_id: str = ""
    title: str
    description: str = ""
    state: str = "opened"
    source_branch: str = ""
    target_branch: str = ""
    source_repo_id: int = 0
    web_url: str = ""
    author: str = ""
    draft: bool = False
    updated_at: str = ""
    total_comments: int = 0
    unresolved_comments: int = 0
    head_sha: str = ""
    base_sha: str = ""
    patch_set_id: str = ""
    changed_files: tuple[ChangedFile, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.iid}"

    @property
    def is_open(self) -> bool:
        return self.state == "opened"

    def targets_any(self, branches: tuple[str, ...]) -> bool:
        return not branches or self.target_branch in branches

    @classmethod
    def from_api(cls, repo: str, data: dict[str, Any]) -> ChangeRequest:
        state = str(data.get("status") or data.get("state") or "").upper()
        source = _dict(data.get("source"))
        author = _dict(data.get("author"))
        last_commit = _dict(data.get("last_commit"))
        description = data.get("description")
        return cls(
            repo=repo,
            repo_id=int(data.get("projectId") or data.get("target_project_id") or 0),
            iid=int(data.get("localId") or data.get("iid") or 0),
            biz_id=str(data.get("bizId") or ""),
            title=str(data.get("title") or ""),
            description=_description_text(description),
            state=_normalize_state(state),
            source_branch=str(data.get("sourceBranch") or data.get("source_branch") or ""),
            target_branch=str(data.get("targetBranch") or data.get("target_branch") or ""),
            source_repo_id=int(data.get("sourceProjectId") or data.get("source_project_id") or 0),
            web_url=str(data.get("webUrl") or data.get("detailUrl") or data.get("url") or source.get("web_url") or ""),
            author=str(author.get("name") or author.get("username") or data.get("author") or ""),
            draft=bool(data.get("workInProgress") or data.get("work_in_progress") or _is_wip(data.get("title"))),
            updated_at=str(data.get("updateTime") or data.get("updatedAt") or data.get("updated_at") or ""),
            total_comments=int(data.get("totalCommentCount") or 0),
            unresolved_comments=int(data.get("unResolvedCommentCount") or 0),
            head_sha=str(last_commit.get("id") or ""),
            base_sha=str(data.get("baseSha") or ""),
        )

    def with_patch_sets(
        self, patch_sets: tuple[PatchSet, ...], changed_files: tuple[ChangedFile, ...] = ()
    ) -> ChangeRequest:
        source = _latest_patch_set(patch_sets, "MERGE_SOURCE")
        target = _latest_patch_set(patch_sets, "MERGE_TARGET")
        if source is None:
            raise ValueError(f"merge request {self.key} has no source patch set")
        return self.model_copy(
            update={
                "head_sha": source.commit_id,
                "base_sha": target.commit_id if target is not None else "",
                "patch_set_id": source.patch_set_id,
                "changed_files": changed_files or self.changed_files,
            }
        )


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _latest_patch_set(patch_sets: tuple[PatchSet, ...], item_type: str) -> PatchSet | None:
    candidates = [item for item in patch_sets if item.item_type == item_type and item.commit_id]
    return max(candidates, key=lambda item: item.version_no, default=None)


def _normalize_state(value: str) -> str:
    if value in OPEN_STATES:
        return "opened"
    if value in {"MERGED", "CLOSED"}:
        return value.lower()
    return value.lower() or "opened"


def _description_text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return value
    if isinstance(parsed, dict):
        html_value = parsed.get("htmlValue")
        if isinstance(html_value, str):
            return html_value
    return value


def _is_wip(title: Any) -> bool:
    return isinstance(title, str) and title.lstrip().lower().startswith(("wip:", "draft:"))


def as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(item.strip() for item in value.split(",") if item.strip())
    if isinstance(value, list | tuple):
        return tuple(str(item) for item in value)
    raise ValueError("expected a string or list of strings")


def yunxiao_integration_from_config(raw: dict[str, Any] | None, *, cwd: Path | None = None) -> YunxiaoIntegrationConfig:
    settings = dict(raw or {})
    source = settings.get("token")
    if source is not None and settings.get("token_env") is not None:
        raise ValueError("integrations.yunxiao: configure either token or token_env")
    command = EnvCommand.model_validate(source) if isinstance(source, dict) else None
    if command is not None:
        settings["token"] = None
    config = YunxiaoIntegrationConfig.model_validate(settings)
    token = (
        resolve_env_value(command, name="integrations.yunxiao.token", cwd=cwd or Path.cwd(), env=dict(os.environ))
        if command is not None
        else config.resolved_token
    )
    return config.model_copy(update={"token": token})
