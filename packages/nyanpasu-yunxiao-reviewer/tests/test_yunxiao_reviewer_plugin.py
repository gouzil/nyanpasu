from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from fastapi import FastAPI

from nyanpasu.models import AgentTask, TaskAction, TaskRunResult, TaskStatus
from nyanpasu_yunxiao.models import (
    ChangedFile,
    ChangeRequest,
    ChangeRequestComment,
    FlowCISnapshot,
    FlowJob,
)
from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
from nyanpasu_yunxiao_reviewer.plugin import YunxiaoReviewerPlugin

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu.plugins import PluginRuntime
    from nyanpasu_yunxiao.client import CodeupClient
    from nyanpasu_yunxiao.yx_llm import YxLlm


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


class FakeYxLlm:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def view(self, repo: Any, iid: int) -> str:
        return "yx-llm context"

    def comment(self, repo: Any, iid: int, body: str, *, reply_to: str | None = None) -> str:
        self.calls.append(("comment", iid, body, reply_to))
        return "ok"

    def review_comment(self, repo: Any, iid: int, **kwargs: Any) -> str:
        self.calls.append(("review_comment", iid, kwargs))
        return "ok"

    def review(self, repo: Any, iid: int, *, opinion: str, body: str | None = None) -> str:
        self.calls.append(("review", iid, opinion, body))
        return "ok"


class FakeCodeupClient:
    def __init__(self, change_request: ChangeRequest) -> None:
        self.change_request = change_request
        self.comments: list[tuple[int, str, dict[str, Any]]] = []

    async def load_change_request(self, repo: Any, iid: int) -> ChangeRequest:
        return self.change_request

    async def list_comments(self, repo: Any, iid: int) -> tuple[ChangeRequestComment, ...]:
        return (
            ChangeRequestComment(
                comment_id="c1",
                note_id="99",
                content="existing finding",
                author="alice",
            ),
        )

    async def flow_ci_snapshot(self, repo: Any, mr: Any, **kwargs: Any) -> FlowCISnapshot | None:
        return FlowCISnapshot(
            pipeline_id=9,
            run_id=41,
            status="FAIL",
            failing_jobs=(FlowJob(job_id=2, name="test", status="FAIL"),),
        )

    async def create_comment(self, repo: Any, iid: int, content: str, **kwargs: Any) -> dict[str, Any]:
        self.comments.append((iid, content, kwargs))
        return {"id": "comment-1"}

    async def aclose(self) -> None:
        pass


def make_change_request(**overrides: Any) -> ChangeRequest:
    data = {
        "repo": "org/proj/repo",
        "repo_id": 42,
        "iid": 7,
        "biz_id": "biz-7",
        "title": "feat: add yunxiao support",
        "state": "opened",
        "source_branch": "feat/yunxiao",
        "target_branch": "main",
        "source_repo_id": 42,
        "web_url": "https://codeup.aliyun.com/org/proj/repo/change/7",
        "head_sha": "head-sha",
        "base_sha": "base-sha",
        "patch_set_id": "head-ps",
        "changed_files": (ChangedFile(path="src/app.py", old_path="src/app.py", additions=4, deletions=1),),
    }
    data.update(overrides)
    return ChangeRequest.model_validate(data)


async def setup_plugin(
    tmp_path: Path,
    *,
    webhook_secret: str | None = None,
    submit_review_opinion: bool = False,
    agent_login: str | None = None,
    agent_user_id: str | None = None,
    auto_detect_agent: bool = False,
) -> tuple[YunxiaoReviewerPlugin, FakeRuntime]:
    runtime = FakeRuntime(tmp_path / "state.db", tmp_path)
    plugin = YunxiaoReviewerPlugin()
    config = YunxiaoReviewerConfig(
        repos={
            "org/proj/repo": {
                "repo_id": 42,
                "local_path": tmp_path / "repo",
                "base_branches": ["main"],
            }
        },
        webhook_secret=webhook_secret,
        poll_enabled=False,
        yx_llm_bin=None,
        submit_review_opinion=submit_review_opinion,
        auto_detect_agent=auto_detect_agent,
        agent_login=agent_login,
        agent_user_id=agent_user_id,
    )
    await plugin.setup(cast("PluginRuntime", runtime), config)
    return plugin, runtime


@pytest.mark.anyio
async def test_webhook_submits_a_review_task(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    app = FastAPI()
    app.include_router(runtime.router, prefix=runtime.prefix)
    transport = httpx.ASGITransport(app=app)

    payload = {
        "object_kind": "merge_request",
        "object_attributes": {
            "iid": 7,
            "title": "feat: add yunxiao support",
            "state": "opened",
            "action": "open",
            "source_branch": "feat/yunxiao",
            "target_branch": "main",
            "source_project_id": 42,
            "target_project_id": 42,
            "last_commit": {"id": "head-sha"},
        },
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/plugins/yunxiao-reviewer/webhook", json=payload, headers={"Codeup-Event": "Merge Request Hook"}
        )

    assert response.status_code == 202
    assert response.json()["accepted"] is True
    assert len(runtime.tasks) == 1
    task = runtime.tasks[0]
    assert task.kind == "yunxiao_reviewer.review"
    assert task.context_key == "yunxiao:org/proj/repo#7"
    assert task.workspace is not None
    assert task.workspace.revision == "head-sha"


@pytest.mark.anyio
async def test_webhook_requires_configured_token(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path, webhook_secret="secret")
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    app = FastAPI()
    app.include_router(runtime.router, prefix=runtime.prefix)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/plugins/yunxiao-reviewer/webhook",
            json={"object_kind": "merge_request"},
            headers={"Codeup-Event": "Merge Request Hook"},
        )

    assert response.status_code == 401


@pytest.mark.anyio
async def test_prepare_task_pins_workspace_and_builds_review_prompt(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    queued = make_change_request(head_sha="old-sha", patch_set_id="old-ps")
    task = plugin._task_for(queued, "test", "delivery-1")

    prepared = await plugin.prepare_task(task, (), None)

    assert prepared.action is TaskAction.RUN
    assert prepared.workspace is not None
    assert prepared.workspace.revision == "head-sha"
    assert "{{NYANPASU_WORKTREE}}" in prepared.prompt
    assert "src/app.py" in prepared.prompt
    assert "existing finding" in prepared.prompt
    assert "Flow pipeline 9, run 41: FAIL" in prepared.prompt
    assert "Yunxiao Codeup merge request" in prepared.developer_instructions
    assert ".nyanpasu-review.json" in prepared.developer_instructions


@pytest.mark.anyio
async def test_post_process_publishes_inline_findings(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    fake = FakeCodeupClient(make_change_request())
    plugin.client = cast("CodeupClient", fake)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".nyanpasu-review.json").write_text(
        '{"findings":[{"path":"src/app.py","line":9,"severity":"high","body":"handle the empty list"}]}',
        encoding="utf-8",
    )
    mr = make_change_request(
        changed_files=(ChangedFile(path="src/app.py", old_path="src/app.py", additions=4, deletions=1),),
        base_patch_set_id="base-ps",
    )
    task = plugin._task_for(mr, "test", "delivery-1")
    result = TaskRunResult(
        task_id=task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message="Summary.",
        session_worktree=worktree,
    )

    await plugin.post_process(task, result)

    inline = [item for item in fake.comments if item[2].get("comment_type") == "INLINE_COMMENT"]
    assert len(inline) == 1
    iid, body, kwargs = inline[0]
    assert iid == 7
    assert body == "[high] handle the empty list"
    assert kwargs["file_path"] == "src/app.py"
    assert kwargs["line_number"] == 9
    assert kwargs["from_patch_set_id"] == "base-ps"
    assert kwargs["to_patch_set_id"] == "head-ps"


@pytest.mark.anyio
async def test_post_process_uses_yx_llm_for_publication(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path, submit_review_opinion=True)
    fake_client = FakeCodeupClient(make_change_request())
    plugin.client = cast("CodeupClient", fake_client)
    yx = FakeYxLlm()
    plugin.yx_llm = cast("YxLlm", yx)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".nyanpasu-review.json").write_text(
        '{"findings":[{"path":"src/app.py","line":9,"severity":"high","body":"fix"}]}',
        encoding="utf-8",
    )
    mr = make_change_request(
        changed_files=(ChangedFile(path="src/app.py", old_path="src/app.py", additions=1, deletions=0),),
        base_patch_set_id="base-ps",
    )
    task = plugin._task_for(mr, "test", "delivery-1")
    result = TaskRunResult(
        task_id=task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message="Summary.",
        session_worktree=worktree,
    )

    await plugin.post_process(task, result)

    assert yx.calls[0] == ("comment", 7, "Summary.", None)
    assert yx.calls[1][0] == "review_comment"
    assert yx.calls[1][2]["path"] == "src/app.py"
    assert yx.calls[2][0] == "review"
    assert yx.calls[2][2] == "NOT_PASS"


@pytest.mark.anyio
async def test_post_process_publishes_once(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    fake = FakeCodeupClient(make_change_request())
    plugin.client = cast("CodeupClient", fake)
    task = plugin._task_for(make_change_request(), "test", "delivery-1")
    result = TaskRunResult(
        task_id=task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message="## Review\n\nLooks good.",
    )

    await plugin.post_process(task, result)
    await plugin.post_process(task, result)

    assert fake.comments == [(7, "## Review\n\nLooks good.", {"patch_set_id": "head-ps", "parent_comment_id": None})]
    assert plugin.store is not None and plugin.store.was_published(task.task_id)


@pytest.mark.anyio
async def test_post_process_replies_to_trigger_comment(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    fake_client = FakeCodeupClient(make_change_request())
    plugin.client = cast("CodeupClient", fake_client)
    yx = FakeYxLlm()
    plugin.yx_llm = cast("YxLlm", yx)
    task = plugin._task_for(
        make_change_request(),
        "Note Hook",
        "delivery-1",
        trigger_kind="mention",
        trigger_summary="Comment mentioned @nyanpasu.",
        comment_id="c1",
        comment_body="@nyanpasu please review",
    )
    result = TaskRunResult(
        task_id=task.task_id,
        status=TaskStatus.COMPLETED,
        backend="codex",
        thread_id=None,
        turn_id=None,
        final_message="Summary.",
    )

    await plugin.post_process(task, result)

    assert yx.calls[0] == ("comment", 7, "Summary.", "c1")


@pytest.mark.anyio
async def test_note_webhook_submits_comment_triggered_review(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path, agent_login="nyanpasu", agent_user_id="bot-id")
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    app = FastAPI()
    app.include_router(runtime.router, prefix=runtime.prefix)
    transport = httpx.ASGITransport(app=app)
    payload = {
        "object_kind": "note",
        "user": {"id": "user-1", "name": "alice", "username": "alice"},
        "project_id": 42,
        "object_attributes": {
            "id": 99,
            "note": '<span data-type="mention" data-login="bot-id">@nyanpasu</span> 看一下',
            "noteable_type": "MergeRequest",
        },
        "merge_request": {
            "iid": 7,
            "title": "feat: add yunxiao support",
            "state": "opened",
            "source_branch": "feat/yunxiao",
            "target_branch": "main",
            "source_project_id": 42,
            "target_project_id": 42,
        },
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/plugins/yunxiao-reviewer/webhook", json=payload, headers={"Codeup-Event": "Note Hook"}
        )

    assert response.status_code == 202
    assert response.json()["accepted"] is True
    task = runtime.tasks[0]
    assert task.metadata["comment_id"] == "c1"
    assert task.metadata["trigger"] == "mention"
    assert task.metadata["comment_body"] == "existing finding"


@pytest.mark.anyio
async def test_setup_auto_detects_cli_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "nyanpasu_yunxiao.cli.YunxiaoCli.auth_user",
        lambda self: {"id": "user-9", "username": "gouziya", "displayName": "gouziya"},
    )

    plugin, _ = await setup_plugin(tmp_path, auto_detect_agent=True)

    assert plugin.config is not None
    assert plugin.config.agent_user_id == "user-9"
    assert plugin.config.agent_login == "gouziya"
