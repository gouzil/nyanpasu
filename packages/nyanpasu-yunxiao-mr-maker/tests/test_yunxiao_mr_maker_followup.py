from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

import pytest

from nyanpasu.models import TaskAction
from nyanpasu_yunxiao.models import ChangeRequest, ChangeRequestComment, FlowCISnapshot, FlowJob
from nyanpasu_yunxiao_mr_maker.followup import YunxiaoMrMakerFollowUpPoller
from nyanpasu_yunxiao_mr_maker.models import ManagedMergeRequest, YunxiaoMrMakerConfig
from nyanpasu_yunxiao_mr_maker.store import YunxiaoMrMakerStore

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu.models import AgentTask
    from nyanpasu_yunxiao.client import CodeupClient


class FakeClient:
    def __init__(self, mr: ChangeRequest, *, ci_status: str = "") -> None:
        self.mr = mr
        self.ci_status = ci_status

    async def get_change_request(self, repo: Any, iid: int) -> ChangeRequest:
        return self.mr

    async def list_comments(self, repo: Any, iid: int, **kwargs: Any) -> tuple[ChangeRequestComment, ...]:
        return (ChangeRequestComment(comment_id="c1", content="please fix this", author="alice"),)

    async def flow_ci_snapshot(self, repo: Any, mr: ChangeRequest, **kwargs: Any) -> FlowCISnapshot | None:
        if not self.ci_status:
            return None
        return FlowCISnapshot(
            pipeline_id=9,
            run_id=41,
            status=self.ci_status,
            failing_jobs=(FlowJob(job_id=2, name="test", status="FAIL"),) if self.ci_status == "FAIL" else (),
        )


def make_mr(head_sha: str, *, state: str = "opened", updated_at: str = "t1") -> ChangeRequest:
    return ChangeRequest(
        repo="org/proj/repo",
        repo_id=42,
        iid=123,
        title="feat: add support",
        state=state,
        source_branch="nyanpasu/branch",
        target_branch="main",
        source_repo_id=42,
        web_url="https://codeup.aliyun.com/org/proj/repo/change/123",
        head_sha=head_sha,
        updated_at=updated_at,
    )


def config(tmp_path: Path, *, pipeline_ids: tuple[int, ...] = ()) -> YunxiaoMrMakerConfig:
    return YunxiaoMrMakerConfig(
        repos={
            "org/proj/repo": {
                "repo_id": 42,
                "local_path": tmp_path / "repo",
                "base_branches": ["main"],
                "pipeline_ids": pipeline_ids,
            }
        },
        follow_up_enabled=False,
    )


def managed() -> ManagedMergeRequest:
    now = time.time()
    return ManagedMergeRequest(
        task_id="task-1",
        repo="org/proj/repo",
        mr_iid=123,
        mr_url="https://codeup.aliyun.com/org/proj/repo/change/123",
        branch_name="nyanpasu/branch",
        base_branch="main",
        title="feat: add support",
        body="body",
        task="Implement the change.",
        context_key="ctx-1",
        last_digest="",
        active=True,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.anyio
async def test_follow_up_poller_baselines_then_submits_on_change(tmp_path: Path) -> None:
    store = YunxiaoMrMakerStore(tmp_path / "state.db")
    store.upsert_managed(managed())
    client = FakeClient(make_mr("head-1"))
    submitted: list[AgentTask] = []

    async def submit(task: AgentTask) -> dict[str, Any]:
        submitted.append(task)
        return {"accepted": True}

    poller = YunxiaoMrMakerFollowUpPoller(
        config(tmp_path), store=store, client=cast("CodeupClient", client), submit=submit
    )

    await poller.run_once()
    assert submitted == []

    client.mr = make_mr("head-2", updated_at="t2")
    await poller.run_once()
    assert len(submitted) == 1
    assert submitted[0].kind == "yunxiao_mr_maker.followup"
    assert submitted[0].context_key == "ctx-1"
    assert submitted[0].workspace is not None
    assert submitted[0].workspace.ref == "refs/heads/nyanpasu/branch"
    assert "Original task" in submitted[0].prompt
    assert "please fix this" in submitted[0].prompt
    assert "UPDATED" in submitted[0].developer_instructions

    await poller.run_once()
    assert len(submitted) == 1


@pytest.mark.anyio
async def test_follow_up_poller_cleans_closed_mr(tmp_path: Path) -> None:
    store = YunxiaoMrMakerStore(tmp_path / "state.db")
    store.upsert_managed(managed())
    client = FakeClient(make_mr("head-1", state="merged"))
    submitted: list[AgentTask] = []

    async def submit(task: AgentTask) -> dict[str, Any]:
        submitted.append(task)
        return {"accepted": True}

    poller = YunxiaoMrMakerFollowUpPoller(
        config(tmp_path), store=store, client=cast("CodeupClient", client), submit=submit
    )

    await poller.run_once()

    assert len(submitted) == 1
    assert submitted[0].action is TaskAction.CLEANUP
    assert submitted[0].context_key == "ctx-1"
    assert submitted[0].workspace is not None
    assert submitted[0].workspace.ref == "refs/heads/nyanpasu/branch"
    record = store.get_managed("task-1")
    assert record is not None and record.active is False


@pytest.mark.anyio
async def test_follow_up_poller_submits_on_ci_change(tmp_path: Path) -> None:
    store = YunxiaoMrMakerStore(tmp_path / "state.db")
    store.upsert_managed(managed())
    client = FakeClient(make_mr("head-1"), ci_status="FAIL")
    submitted: list[AgentTask] = []

    async def submit(task: AgentTask) -> dict[str, Any]:
        submitted.append(task)
        return {"accepted": True}

    poller = YunxiaoMrMakerFollowUpPoller(
        config(tmp_path, pipeline_ids=(9,)), store=store, client=cast("CodeupClient", client), submit=submit
    )

    await poller.run_once()
    assert submitted == []

    client.ci_status = "SUCCESS"
    await poller.run_once()

    assert len(submitted) == 1
