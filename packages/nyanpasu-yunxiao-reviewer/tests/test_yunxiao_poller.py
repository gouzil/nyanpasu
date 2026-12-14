from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from nyanpasu_yunxiao.models import (
    ChangeRequest,
    ChangeRequestComment,
    ChangeRequestReviewer,
    FlowCISnapshot,
    FlowJob,
    PatchSet,
)
from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
from nyanpasu_yunxiao_reviewer.poller import YunxiaoPoller
from nyanpasu_yunxiao_reviewer.store import YunxiaoReviewerStore

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu_yunxiao.client import CodeupClient


def make_config(
    tmp_path: Path, *, review_existing: bool = False, pipeline_ids: tuple[int, ...] = ()
) -> YunxiaoReviewerConfig:
    return YunxiaoReviewerConfig(
        repos={
            "org/proj/repo": {
                "repo_id": 42,
                "local_path": tmp_path / "repo",
                "base_branches": ["main"],
                "pipeline_ids": pipeline_ids,
            }
        },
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
    def __init__(self, change_request: ChangeRequest, *, ci_status: str = "") -> None:
        self.change_request = change_request
        self.ci_status = ci_status
        self.comments: list[ChangeRequestComment] = []

    async def list_open_change_requests(self, repo: Any) -> list[ChangeRequest]:
        return [self.change_request]

    async def get_change_request(self, repo: Any, iid: int) -> ChangeRequest:
        return self.change_request

    async def list_patch_sets(self, repo: Any, iid: int) -> tuple[PatchSet, ...]:
        return (
            PatchSet(commit_id=self.change_request.head_sha, patch_set_id="ps", version_no=1, item_type="MERGE_SOURCE"),
        )

    async def list_comments(self, repo: Any, iid: int, **kwargs: Any) -> tuple[ChangeRequestComment, ...]:
        return tuple(self.comments)

    async def flow_ci_snapshot(self, repo: Any, mr: ChangeRequest, **kwargs: Any) -> FlowCISnapshot | None:
        if not self.ci_status:
            return None
        return FlowCISnapshot(
            pipeline_id=9,
            run_id=41,
            status=self.ci_status,
            failing_jobs=(FlowJob(job_id=2, name="test", status="FAIL"),) if self.ci_status == "FAIL" else (),
        )


@pytest.mark.anyio
async def test_poller_baselines_then_submits_new_heads(tmp_path: Path) -> None:
    client = FakeClient(make_mr("head-1"))
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[tuple[ChangeRequest, str]] = []

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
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

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
        submitted.append(change_request)
        return {"accepted": True}

    poller = YunxiaoPoller(make_config(tmp_path, review_existing=True), cast("CodeupClient", client), store, submit)

    await poller.run_cycle()

    assert [item.head_sha for item in submitted] == ["head-1"]


@pytest.mark.anyio
async def test_poller_submits_ci_change_without_new_head(tmp_path: Path) -> None:
    client = FakeClient(make_mr("head-1"), ci_status="FAIL")
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[tuple[ChangeRequest, str, str | None]] = []

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
        submitted.append((change_request, source, delivery_id))
        return {"accepted": True}

    poller = YunxiaoPoller(make_config(tmp_path, pipeline_ids=(9,)), cast("CodeupClient", client), store, submit)

    await poller.run_cycle()
    assert submitted == []

    client.ci_status = "SUCCESS"
    await poller.run_cycle()

    assert len(submitted) == 1
    assert submitted[0][1] == "ci_changed"
    assert submitted[0][2] is not None


@pytest.mark.anyio
async def test_poller_baselines_then_submits_comment_mentions(tmp_path: Path) -> None:
    client = FakeClient(make_mr("head-1"))
    client.comments = [ChangeRequestComment(comment_id="c1", content="hello", author="alice")]
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[tuple[ChangeRequestComment, str]] = []

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
        return {"accepted": True}

    async def submit_comment(
        change_request: ChangeRequest, comment: ChangeRequestComment, source: str, trigger: str
    ) -> dict[str, Any]:
        submitted.append((comment, trigger))
        return {"accepted": True}

    config = make_config(tmp_path)
    config = config.model_copy(update={"agent_user_id": "bot-id", "poll_comments": True})
    poller = YunxiaoPoller(
        config,
        cast("CodeupClient", client),
        store,
        submit,
        submit_comment=submit_comment,
    )

    await poller.run_cycle()
    assert submitted == []

    client.comments.append(
        ChangeRequestComment(
            comment_id="c2",
            content='<span data-type="mention" data-login="bot-id">@nyanpasu</span> 看一下',
            author="alice",
            author_id="user-1",
        )
    )
    await poller.run_cycle()

    assert [(item[0].comment_id, item[1]) for item in submitted] == [("c2", "mention")]


class MultiClient(FakeClient):
    def __init__(self, merge_requests: list[ChangeRequest]) -> None:
        super().__init__(merge_requests[0])
        self.merge_requests = merge_requests

    async def list_open_change_requests(self, repo: Any) -> list[ChangeRequest]:
        return self.merge_requests

    async def get_change_request(self, repo: Any, iid: int) -> ChangeRequest:
        return next(item for item in self.merge_requests if item.iid == iid)

    async def list_patch_sets(self, repo: Any, iid: int) -> tuple[PatchSet, ...]:
        change_request = await self.get_change_request(repo, iid)
        return (
            PatchSet(
                commit_id=change_request.head_sha,
                patch_set_id=f"ps-{iid}",
                version_no=1,
                item_type="MERGE_SOURCE",
            ),
        )


@pytest.mark.anyio
async def test_poller_reviews_mr_created_after_startup(tmp_path: Path) -> None:
    first = make_mr("head-1")
    second = make_mr("head-2").model_copy(update={"iid": 8, "repo": "org/proj/repo"})
    client = MultiClient([first])
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[ChangeRequest] = []

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
        submitted.append(change_request)
        return {"accepted": True}

    poller = YunxiaoPoller(make_config(tmp_path), cast("CodeupClient", client), store, submit)

    await poller.run_cycle()
    assert submitted == []

    client.merge_requests.append(second)
    await poller.run_cycle()

    assert [item.iid for item in submitted] == [8]


class EmptyOpenClient(FakeClient):
    async def list_open_change_requests(self, repo: Any) -> list[ChangeRequest]:
        return []


@pytest.mark.anyio
async def test_poller_cleans_up_a_merge_request_that_disappeared(tmp_path: Path) -> None:
    client = EmptyOpenClient(make_mr("head-1"))
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    store.observe(repo="org/proj/repo", iid=7, head_sha="head-1", updated_at="2026-01-01T00:00:00Z")
    cleaned: list[int] = []

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
        return {"accepted": True}

    async def submit_cleanup(repo: Any, iid: int) -> dict[str, Any]:
        cleaned.append(iid)
        return {"accepted": True}

    poller = YunxiaoPoller(
        make_config(tmp_path),
        cast("CodeupClient", client),
        store,
        submit,
        submit_cleanup=submit_cleanup,
    )

    await poller.run_cycle()

    assert cleaned == [7]
    assert store.heads("org/proj/repo") == []


@pytest.mark.anyio
async def test_poller_baselines_then_submits_new_reviewer_perspective(tmp_path: Path) -> None:
    first = ChangeRequestReviewer(user_id="u1", name="alice", username="alice", state="active")
    second = ChangeRequestReviewer(user_id="u2", name="bob", username="bob", state="active")
    client = FakeClient(make_mr("head-1").model_copy(update={"reviewers": (first,)}))
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    submitted: list[str] = []

    async def submit(change_request: ChangeRequest, source: str, delivery_id: str | None = None) -> dict[str, Any]:
        return {"accepted": True}

    async def submit_reviewer(
        change_request: ChangeRequest, reviewer: ChangeRequestReviewer, source: str
    ) -> dict[str, Any]:
        submitted.append(reviewer.name)
        return {"accepted": True}

    config = make_config(tmp_path).model_copy(update={"agent_user_id": "bot-id", "agent_login": "bot"})
    poller = YunxiaoPoller(
        config,
        cast("CodeupClient", client),
        store,
        submit,
        submit_reviewer=submit_reviewer,
    )

    client.change_request = client.change_request.model_copy(update={"reviewers": ()})
    await poller.run_cycle()
    assert submitted == []

    client.change_request = client.change_request.model_copy(update={"reviewers": (first,)})
    await poller.run_cycle()
    assert submitted == ["alice"]

    client.change_request = client.change_request.model_copy(update={"reviewers": (first, second)})
    await poller.run_cycle()

    assert submitted == ["alice", "bob"]


def test_comment_cursor_baselines_an_empty_mr(tmp_path: Path) -> None:
    store = YunxiaoReviewerStore(tmp_path / "state.db")
    comment = ChangeRequestComment(comment_id="c1", content="@bot /review", author="alice")

    assert store.new_comments(repo="org/proj/repo", iid=7, comments=()) == []
    assert store.new_comments(repo="org/proj/repo", iid=7, comments=(comment,)) == [comment]
