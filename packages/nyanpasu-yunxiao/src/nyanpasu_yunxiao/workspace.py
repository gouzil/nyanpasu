from __future__ import annotations

from typing import TYPE_CHECKING

from nyanpasu.models import WorkspaceRef

if TYPE_CHECKING:
    from nyanpasu_yunxiao.models import ChangeRequest, YunxiaoRepoSettings


def branch_workspace_ref(
    *,
    repo: str,
    settings: YunxiaoRepoSettings,
    branch: str,
    revision: str | None = None,
) -> WorkspaceRef:
    return WorkspaceRef(
        key=repo,
        local_path=settings.local_path,
        remote=settings.git_remote,
        ref=f"refs/heads/{branch}",
        revision=revision,
    )


def change_request_workspace_ref(mr: ChangeRequest, settings: YunxiaoRepoSettings) -> WorkspaceRef:
    return branch_workspace_ref(
        repo=settings.repo or mr.repo,
        settings=settings,
        branch=mr.source_branch,
        revision=mr.head_sha or None,
    )
