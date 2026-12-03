from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from nyanpasu_yunxiao.models import ChangeRequest, PatchSet
from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
from nyanpasu_yunxiao_reviewer.poller import YunxiaoPoller
from nyanpasu_yunxiao_reviewer.store import YunxiaoReviewerStore

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu_yunxiao.client import CodeupClient


def make_config(tmp_path: Path, *, review_existing: bool = False) -> YunxiaoReviewerConfig:
    return YunxiaoReviewerConfig(
        repos={"org/proj/repo": {"repo_id": 42, "local_path": tmp_path / "repo", "base_branches": ["main"]}},
        poll_review_existing=review_existing,
        poll_enabled=False,
    )


def make_mr(head_sha: str) -> ChangeRequest:
    return ChangeRequest(
        repo="org/proj/repo",
        repo_id=42,
        iid=7,
        title="feat: add support",
        state="opened",
        source_branch="feat/yunxiao",
        target_branch="main",
        source_repo_id=42,
        head_sha=head_sha,
    )


class FakeClient:
    def __init__(self, change_request: ChangeRequest) -> None:
        self.change_request = change_request

    async def list_open_change_requests(self, repo: Any) -> list[ChangeRequest]:
        return [self.change_request]

    async def get_change_request(self, repo: Any, iid: int) -> ChangeRequest:
        return self.change_request

    async def list_patch_sets(self, repo: Any, iid: int) -> tuple[PatchSet, ...]:
        return (
            PatchSet(commit_id=self.change_request.head_sha, patch_set_id="ps", version_no=1, item_type="MERGE_SOURCE"),
        )


@pytest.mark.anyio
async def test_poller_baselines_then_submits_new_heads(tmp_path: Path) -> None:
    client = FakeClient(make_mr("head-1"))
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[tuple[ChangeRequest, str]] = []

    async def submit(change_request: ChangeRequest, source: str) -> dict[str, Any]:
        submitted.append((change_request, source))
        return {"accepted": True}

    poller = YunxiaoPoller(make_config(tmp_path), cast("CodeupClient", client), store, submit)

    await poller.run_cycle()
    assert submitted == []

    client.change_request = make_mr("head-2")
    await poller.run_cycle()
    assert [item[0].head_sha for item in submitted] == ["head-2"]

    await poller.run_cycle()
    assert len(submitted) == 1


@pytest.mark.anyio
async def test_poller_reviews_existing_when_configured(tmp_path: Path) -> None:
    client = FakeClient(make_mr("head-1"))
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[ChangeRequest] = []

    async def submit(change_request: ChangeRequest, source: str) -> dict[str, Any]:
        submitted.append(change_request)
        return {"accepted": True}

    poller = YunxiaoPoller(make_config(tmp_path, review_existing=True), cast("CodeupClient", client), store, submit)

    await poller.run_cycle()

    assert [item.head_sha for item in submitted] == ["head-1"]
