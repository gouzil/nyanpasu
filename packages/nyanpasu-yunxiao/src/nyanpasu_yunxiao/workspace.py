from __future__ import annotations

from typing import TYPE_CHECKING

from nyanpasu.models import WorkspaceRef

if TYPE_CHECKING:
    from nyanpasu_yunxiao.models import ChangeRequest, YunxiaoRepoSettings


def change_request_workspace_ref(mr: ChangeRequest, settings: YunxiaoRepoSettings) -> WorkspaceRef:
    return WorkspaceRef(
        key=settings.repo or mr.repo,
        local_path=settings.local_path,
        remote=settings.git_remote,
        ref=f"refs/heads/{mr.source_branch}" if mr.source_branch else None,
        revision=mr.head_sha or None,
    )
