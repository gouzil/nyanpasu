from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from nyanpasu_memory.store import MemoryAccess
from pydantic import BaseModel, ConfigDict, Field, field_validator

from nyanpasu.config import EnvCommand
from nyanpasu.environment import resolve_env_value
from nyanpasu.instruction_docs import InstructionDocumentSettings

DEFAULT_ENDPOINT = "openapi-rdc.aliyuncs.com"
OPEN_STATES = frozenset({"UNDER_DEV", "UNDER_REVIEW", "TO_BE_MERGED", "OPENED"})


class YunxiaoModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class YunxiaoIntegrationConfig(YunxiaoModel):
    """Yunxiao OpenAPI settings with credentials resolved when the plugin starts."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    endpoint: str = DEFAULT_ENDPOINT
    organization: str
    cli_bin: str = "yunxiao"
    cli_timeout_seconds: float = Field(default=60, gt=0)
    # Legacy direct-API fields; the CLI transport authenticates through `yunxiao auth login`.
    token: str | None = Field(default=None, repr=False)
    token_env: str | None = None

    @field_validator("endpoint", "organization", "cli_bin")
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
    def resolved_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            token = os.getenv(self.token_env)
            if not token:
                raise ValueError(f"integrations.yunxiao.token_env: {self.token_env} is missing or empty")
            return token
        return None

    @property
    def api_base(self) -> str:
        endpoint = self.endpoint.rstrip("/")
        if not endpoint.startswith(("http://", "https://")):
            endpoint = f"https://{endpoint}"
        return endpoint

    def headers(self) -> dict[str, str]:
        token = self.resolved_token
        if token is None:
            raise ValueError("integrations.yunxiao token is only needed for direct API access")
        return {"x-yunxiao-token": token, "Content-Type": "application/json"}


class YunxiaoRepoSettings(YunxiaoModel):
    repo: str = ""
    repo_id: int
    local_path: Path
    git_remote: str | None = None
    base_branches: tuple[str, ...] = ()
    pipeline_ids: tuple[int, ...] = ()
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

    @field_validator("pipeline_ids", mode="before")
    @classmethod
    def _pipeline_ids(cls, value: Any) -> tuple[int, ...]:
        return as_int_tuple(value)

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


class ChangeRequestReviewer(YunxiaoModel):
    user_id: str = ""
    name: str = ""
    username: str = ""
    state: str = ""
    has_commented: bool = False
    has_reviewed: bool = False
    review_opinion: str = ""
    review_time: str = ""

    @property
    def key(self) -> str:
        return self.user_id or self.username or self.name

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> ChangeRequestReviewer:
        return cls(
            user_id=str(data.get("userId") or data.get("id") or ""),
            name=str(data.get("name") or ""),
            username=str(data.get("username") or ""),
            state=str(data.get("state") or ""),
            has_commented=bool(data.get("hasCommented", False)),
            has_reviewed=bool(data.get("hasReviewed", False)),
            review_opinion=str(data.get("reviewOpinionStatus") or ""),
            review_time=str(data.get("reviewTime") or ""),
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
    base_patch_set_id: str = ""
    changed_files: tuple[ChangedFile, ...] = ()
    reviewers: tuple[ChangeRequestReviewer, ...] = ()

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
        reviewers = tuple(
            ChangeRequestReviewer.from_api(item) for item in data.get("reviewers") or [] if isinstance(item, dict)
        )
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
            reviewers=reviewers,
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
                "base_patch_set_id": target.patch_set_id if target is not None else "",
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


def as_int_tuple(value: Any) -> tuple[int, ...]:
    if value is None:
        return ()
    if isinstance(value, int):
        return (value,)
    if isinstance(value, str):
        items = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, list | tuple):
        items = [str(item) for item in value]
    else:
        raise ValueError("expected an integer, string, or list of integers")
    return tuple(int(item) for item in items)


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
        else config.token or (os.getenv(config.token_env) if config.token_env else None)
    )
    return config.model_copy(update={"token": token})


class ChangeRequestComment(YunxiaoModel):
    comment_id: str
    note_id: str = ""
    parent_id: str = ""
    content: str = ""
    comment_type: str = "GLOBAL_COMMENT"
    state: str = "OPENED"
    resolved: bool = False
    author: str = ""
    author_id: str = ""
    author_username: str = ""
    created_at: str = ""
    file_path: str = ""
    line_number: int | None = None
    from_patch_set_id: str = ""
    to_patch_set_id: str = ""
    outdated: bool = False
    children: tuple[ChangeRequestComment, ...] = ()

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> ChangeRequestComment:
        author = _dict(data.get("author"))
        location = _dict(data.get("location"))
        related = _dict(data.get("related_patchset"))
        children = data.get("child_comments_list")
        return cls(
            comment_id=str(data.get("comment_biz_id") or data.get("id") or ""),
            note_id=str(data.get("id") or ""),
            parent_id=str(data.get("parent_comment_biz_id") or ""),
            content=str(data.get("content") or ""),
            comment_type=str(data.get("comment_type") or "GLOBAL_COMMENT"),
            state=str(data.get("state") or "OPENED"),
            resolved=bool(data.get("resolved", False)),
            author=str(author.get("name") or author.get("username") or ""),
            author_id=str(author.get("userId") or author.get("id") or ""),
            author_username=str(author.get("username") or ""),
            created_at=str(data.get("comment_time") or ""),
            file_path=str(data.get("filePath") or location.get("located_file_path") or ""),
            line_number=_int_or_none(data.get("line_number") or location.get("located_line_number")),
            from_patch_set_id=str(data.get("from_patchset_biz_id") or ""),
            to_patch_set_id=str(data.get("to_patchset_biz_id") or related.get("patchSetBizId") or ""),
            outdated=bool(data.get("out_dated", False)),
            children=tuple(cls.from_api(item) for item in children or [] if isinstance(item, dict)),
        )

    def render(self, *, max_chars: int = 4000, depth: int = 0) -> str:
        location = f" `{self.file_path}:{self.line_number}`" if self.file_path else ""
        state = " [resolved]" if self.resolved else ""
        state += " [outdated]" if self.outdated else ""
        indent = "  " * depth
        content = self.content.strip()
        if len(content) > max_chars:
            content = content[:max_chars] + "\n… (truncated)"
        lines = [
            f"{indent}- {self.author or 'unknown'} ({self.comment_type}){location}{state}:",
            f"{indent}  {content}",
        ]
        for child in self.children:
            lines.append(child.render(max_chars=max_chars, depth=depth + 1))
        return "\n".join(lines)


class FlowPipeline(YunxiaoModel):
    pipeline_id: int
    name: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> FlowPipeline:
        return cls(pipeline_id=int(data.get("pipelineId") or 0), name=str(data.get("pipelineName") or ""))


class FlowJob(YunxiaoModel):
    job_id: int
    name: str
    status: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> FlowJob:
        return cls(
            job_id=int(data.get("id") or 0),
            name=str(data.get("name") or ""),
            status=str(data.get("status") or ""),
        )


class FlowRunRef(YunxiaoModel):
    run_id: int
    status: str
    start_time: int | None = None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> FlowRunRef:
        return cls(
            run_id=int(data.get("pipelineRunId") or 0),
            status=str(data.get("status") or ""),
            start_time=_int_or_none(data.get("startTime")),
        )


class FlowRun(YunxiaoModel):
    pipeline_id: int
    run_id: int
    status: str
    start_time: int | None = None
    jobs: tuple[FlowJob, ...] = ()
    mr_iids: tuple[int, ...] = ()
    commit_ids: tuple[str, ...] = ()
    branches: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, pipeline_id: int, data: dict[str, Any]) -> FlowRun:
        stages = _list(data.get("stages"))
        jobs: list[FlowJob] = []
        for stage in stages:
            stage_info = _dict(_dict(stage).get("stageInfo"))
            for job in stage_info.get("jobs") or []:
                if isinstance(job, dict):
                    jobs.append(FlowJob.from_api(job))
        sources = _list(data.get("sources"))
        mr_iids: set[int] = set()
        commit_ids: set[str] = set()
        branches: set[str] = set()
        for source in sources:
            source_data = _dict(_dict(source).get("data"))
            if mr_iid := _int_or_none(source_data.get("codeupMrLocalId")):
                mr_iids.add(mr_iid)
            if commit_id := source_data.get("commitId"):
                commit_ids.add(str(commit_id))
            commit = source_data.get("commit")
            if isinstance(commit, str):
                try:
                    parsed = json.loads(commit)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, list):
                    commit_ids.update(
                        str(item["commitId"]) for item in parsed if isinstance(item, dict) and item.get("commitId")
                    )
            if branch := source_data.get("branch"):
                branches.add(str(branch))
        return cls(
            pipeline_id=int(data.get("pipelineId") or pipeline_id),
            run_id=int(data.get("pipelineRunId") or 0),
            status=str(data.get("status") or ""),
            start_time=_int_or_none(data.get("createTime")),
            jobs=tuple(jobs),
            mr_iids=tuple(sorted(mr_iids)),
            commit_ids=tuple(sorted(commit_ids)),
            branches=tuple(sorted(branches)),
        )

    @property
    def failing_jobs(self) -> tuple[FlowJob, ...]:
        return tuple(job for job in self.jobs if job.status.upper() in {"FAIL", "FAILED"})


class FlowJobLog(YunxiaoModel):
    job_id: int
    name: str
    content: str = ""


class FlowCISnapshot(YunxiaoModel):
    pipeline_id: int
    run_id: int
    status: str
    failing_jobs: tuple[FlowJob, ...] = ()
    logs: tuple[FlowJobLog, ...] = ()

    def render(self, *, max_chars: int = 4000) -> str:
        lines = [f"Flow pipeline {self.pipeline_id}, run {self.run_id}: {self.status or 'unknown'}"]
        if self.failing_jobs:
            lines.append("Failing jobs: " + ", ".join(f"{job.name} ({job.job_id})" for job in self.failing_jobs))
        for log in self.logs:
            content = log.content.strip()
            if not content:
                continue
            if len(content) > max_chars:
                content = "…" + content[-max_chars:]
            lines.append(f"Log {log.name} ({log.job_id}):\n{content}")
        return "\n".join(lines)


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
