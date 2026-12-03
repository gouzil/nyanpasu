from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI, HTTPException

from nyanpasu.models import AgentTask, TaskAction, TaskRunResult, TaskStatus
from nyanpasu_yunxiao.models import ChangeRequest
from nyanpasu_yunxiao_mr_maker.models import CreateMergeRequestTaskRequest, YunxiaoMrMakerConfig
from nyanpasu_yunxiao_mr_maker.plugin import (
    YunxiaoMrMakerPlugin,
    parse_merge_request_outcome,
)

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu.plugins import PluginRuntime
    from nyanpasu_yunxiao.client import CodeupClient


class FakeRuntime:
    def __init__(self, db_path: Path, state_dir: Path) -> None:
        self.config = type(
            "Config",
            (),
            {
                "db_path": db_path,
                "state_dir": state_dir,
                "integrations": {"yunxiao": {"organization": "org-1", "token": "pt-test"}},
            },
        )()
        self.router: Any = None
        self.prefix = ""
        self.preparers: dict[str, Any] = {}
        self.hooks: dict[str, Any] = {}
        self.tasks: list[AgentTask] = []

    def add_router(self, router: Any, *, prefix: str = "", tags: Any = None, require_auth: bool = True) -> None:
        self.router = router
        self.prefix = prefix

    def add_task_preparer(self, plugin_id: str, preparer: Any) -> None:
        self.preparers[plugin_id] = preparer

    def add_post_process_hook(self, plugin_id: str, hook: Any) -> None:
        self.hooks[plugin_id] = hook

    async def submit(self, task: AgentTask) -> dict[str, Any]:
        self.tasks.append(task)
        return {"accepted": True, "task_id": task.task_id}


class FakeCodeupClient:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.detail = make_mr(head_sha="head-sha")

    async def create_change_request(self, repo: Any, **kwargs: Any) -> ChangeRequest:
        self.created.append(kwargs)
        return make_mr(head_sha="")

    async def get_change_request(self, repo: Any, iid: int) -> ChangeRequest:
        return self.detail

    async def aclose(self) -> None:
        pass


def make_mr(*, head_sha: str = "head-sha") -> ChangeRequest:
    return ChangeRequest(
        repo="org/proj/repo",
        repo_id=42,
        iid=123,
        title="feat: add support",
        state="opened",
        source_branch="nyanpasu/mr-maker-org-proj-repo-1",
        target_branch="main",
        source_repo_id=42,
        web_url="https://codeup.aliyun.com/org/proj/repo/change/123",
        head_sha=head_sha,
    )


async def setup_plugin(tmp_path: Path) -> tuple[YunxiaoMrMakerPlugin, FakeRuntime]:
    runtime = FakeRuntime(tmp_path / "state.db", tmp_path)
    plugin = YunxiaoMrMakerPlugin()
    config = YunxiaoMrMakerConfig(
        repos={
            "org/proj/repo": {
                "repo_id": 42,
                "local_path": tmp_path / "repo",
                "base_branches": ["main"],
            }
        },
        follow_up_enabled=False,
    )
    await plugin.setup(cast("PluginRuntime", runtime), config)
    return plugin, runtime


def request(**overrides: Any) -> CreateMergeRequestTaskRequest:
    data = {"repo": "org/proj/repo", "task": "Implement the requested change."}
    data.update(overrides)
    return CreateMergeRequestTaskRequest.model_validate(data)


@pytest.mark.anyio
async def test_request_to_task_builds_branch_workspace_and_plan(tmp_path: Path) -> None:
    plugin, _ = await setup_plugin(tmp_path)

    task = plugin.request_to_task(request(title="feat: add support"))

    assert task.kind == "yunxiao_mr_maker.create"
    assert task.action is TaskAction.RUN
    assert task.workspace is not None
    assert task.workspace.ref == "refs/heads/main"
    assert task.metadata["publish"]["branch_name"].startswith("nyanpasu/mr-maker-org-proj-repo-")
    assert "Implement a new merge request" in task.prompt
    assert "MR_READY" in task.developer_instructions


@pytest.mark.anyio
async def test_request_rejects_unconfigured_base_branch(tmp_path: Path) -> None:
    plugin, _ = await setup_plugin(tmp_path)

    with pytest.raises(HTTPException) as excinfo:
        plugin.request_to_task(request(base_branch="release"))

    assert excinfo.value.status_code == 400


@pytest.mark.anyio
async def test_post_process_creates_merge_request(tmp_path: Path) -> None:
    plugin, _ = await setup_plugin(tmp_path)
    fake = FakeCodeupClient()
    plugin.client = cast("CodeupClient", fake)
    task = plugin.request_to_task(request())
    branch = task.metadata["publish"]["branch_name"]
    result = TaskRunResult(
        task_id=task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message=f"Done.\nMR_READY: {branch}",
    )

    await plugin.post_process(task, result)

    assert fake.created == [
        {
            "source_branch": branch,
            "target_branch": "main",
            "title": "Implement the requested change.",
            "description": "Generated by Nyanpasu from task request:\n\nImplement the requested change.\n",
            "draft": False,
        }
    ]
    assert plugin.store is not None
    record = plugin.store.get_result(task.task_id)
    assert record is not None and record.status == "published"
    managed = plugin.store.list_active_managed()
    assert len(managed) == 1
    assert managed[0].mr_iid == 123


@pytest.mark.anyio
async def test_post_process_records_no_changes_and_dry_run(tmp_path: Path) -> None:
    plugin, _ = await setup_plugin(tmp_path)
    fake = FakeCodeupClient()
    plugin.client = cast("CodeupClient", fake)
    task = plugin.request_to_task(request())
    no_changes = TaskRunResult(
        task_id=task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message="NO_MR: nothing to change",
    )

    await plugin.post_process(task, no_changes)
    assert plugin.store is not None
    record = plugin.store.get_result(task.task_id)
    assert record is not None and record.status == "no_changes"

    dry_task = plugin.request_to_task(request(dry_run=True))
    dry_result = TaskRunResult(
        task_id=dry_task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message="DRY_RUN: local commit only",
    )
    await plugin.post_process(dry_task, dry_result)
    record = plugin.store.get_result(dry_task.task_id)
    assert record is not None and record.status == "dry_run"
    assert fake.created == []


def test_parse_merge_request_outcome() -> None:
    assert parse_merge_request_outcome("MR_READY: feat/x").status == "ready"
    assert parse_merge_request_outcome("MR_READY: feat/x").branch == "feat/x"
    assert parse_merge_request_outcome("NO_MR: no changes").status == "no_changes"
    assert parse_merge_request_outcome("DRY_RUN: committed").status == "dry_run"
    assert parse_merge_request_outcome("nothing").status == "unknown"


@pytest.mark.anyio
async def test_task_api_registers_and_submits(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    app = FastAPI()
    app.include_router(runtime.router, prefix=runtime.prefix)
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/plugins/yunxiao-mr-maker/tasks",
            json={"repo": "org/proj/repo", "task": "Implement the requested change."},
        )

    assert response.status_code == 202
    assert len(runtime.tasks) == 1
