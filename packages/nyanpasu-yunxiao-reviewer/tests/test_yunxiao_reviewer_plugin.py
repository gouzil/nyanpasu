from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from fastapi import FastAPI

from nyanpasu.models import AgentTask, SubtaskRequest, TaskAction, TaskRunResult, TaskStatus
from nyanpasu_yunxiao.models import (
    ChangedFile,
    ChangeRequest,
    ChangeRequestComment,
    ChangeRequestReviewer,
    FlowCISnapshot,
    FlowJob,
)
from nyanpasu_yunxiao_reviewer.codenip import CodenipDispatchInput, codenip_rule_request
from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
from nyanpasu_yunxiao_reviewer.plugin import YunxiaoReviewerPlugin

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu.plugins import PluginRuntime
    from nyanpasu.store import StateStore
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
                "tasks": SimpleNamespace(kinds={}),
            },
        )()
        self.router: Any = None
        self.prefix = ""
        self.preparers: dict[str, Any] = {}
        self.subtask_preparers: dict[str, Any] = {}
        self.task_tools: dict[str, Any] = {}
        self.subtask_limits: dict[str, int] = {}
        self.hooks: dict[str, Any] = {}
        self.tasks: list[AgentTask] = []
        self.subtasks: list[SubtaskRequest] = []
        self.state_store: Any = None

    def add_router(self, router: Any, *, prefix: str = "", tags: Any = None, require_auth: bool = True) -> None:
        self.router = router
        self.prefix = prefix

    def add_task_preparer(self, plugin_id: str, preparer: Any) -> None:
        self.preparers[plugin_id] = preparer

    def add_subtask_preparer(self, plugin_id: str, preparer: Any) -> None:
        self.subtask_preparers[plugin_id] = preparer

    def add_task_control_tools(self, plugin_id: str, tools: Any) -> None:
        self.task_tools[plugin_id] = tools

    def limit_subtask_concurrency(self, kind: str, limit: int) -> None:
        self.subtask_limits[kind] = limit

    def add_post_process_hook(self, plugin_id: str, hook: Any) -> None:
        self.hooks[plugin_id] = hook

    async def submit(self, task: AgentTask) -> dict[str, Any]:
        self.tasks.append(task)
        return {"accepted": True, "task_id": task.task_id}

    async def create_subtask(self, parent_id: str, request: SubtaskRequest) -> Any:
        task_id = f"child-{len(self.subtasks) + 1}"
        self.subtasks.append(request)
        identity = request.request_key.removeprefix("codenip:")
        self.state_store.children.append(SimpleNamespace(task_id=task_id, status=TaskStatus.QUEUED))
        self.state_store.requests[task_id] = SimpleNamespace(metadata={"inputs": {"rule_id": identity}})
        return SimpleNamespace(task_id=task_id)


class FakeStateStore:
    def __init__(self) -> None:
        self.frozen: dict[tuple[str, str], Any] = {}
        self.children: list[Any] = []
        self.requests: dict[str, Any] = {}

    def freeze_task_input(self, task_id: str, name: str, value: Any) -> None:
        self.frozen[(task_id, name)] = value

    def subtasks(self, task_id: str, previous_rounds: bool = False) -> list[Any]:
        return list(self.children)

    def task_request(self, task_id: str) -> Any:
        return self.requests[task_id]


class FakeYxLlm:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def view(self, repo: Any, iid: int) -> str:
        return "yx-llm context"

    def comment(
        self,
        repo: Any,
        iid: int,
        body: str,
        *,
        reply_to: str | None = None,
        images: list[str] | None = None,
        image_branch: str | None = None,
    ) -> str:
        self.calls.append(("comment", iid, body, reply_to, images, image_branch))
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
    codenip_skill: Path | None = None,
    projections: dict[str, Any] | None = None,
) -> tuple[YunxiaoReviewerPlugin, FakeRuntime]:
    runtime = FakeRuntime(tmp_path / "state.db", tmp_path)
    runtime.config.tasks.kinds.update(
        {
            "yunxiao_reviewer.codenip": SimpleNamespace(execution=SimpleNamespace(model="coordinator-model")),
            "yunxiao_reviewer.codenip-rule": SimpleNamespace(execution=SimpleNamespace(model="rule-model")),
        }
    )
    plugin = YunxiaoReviewerPlugin()
    config = YunxiaoReviewerConfig(
        repos={
            "org/proj/repo": {
                "repo_id": 42,
                "local_path": tmp_path / "repo",
                "base_branches": ["main"],
                "projections": projections,
            }
        },
        webhook_secret=webhook_secret,
        poll_enabled=False,
        yx_llm_bin=None,
        submit_review_opinion=submit_review_opinion,
        auto_detect_agent=auto_detect_agent,
        agent_login=agent_login,
        agent_user_id=agent_user_id,
        codenip_skill=codenip_skill,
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

    assert yx.calls[0] == ("comment", 7, "Summary.", None, None, None)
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

    assert yx.calls[0] == ("comment", 7, "Summary.", "c1", None, None)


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


def write_codenip_skill(tmp_path: Path) -> Path:
    skill = tmp_path / "skills" / "codenip" / "SKILL.md"
    rules = skill.parent / "rules"
    (rules / "reuse-existing-operation").mkdir(parents=True)
    (rules / "remove-discarded-parameter").mkdir(parents=True)
    skill.write_text(
        "| [REF001 · Reuse an existing operation](rules/reuse-existing-operation/rule.md)"
        " | Cross-language | Which lines could you delete by calling code that already exists? |\n"
        "| [REF006 · Remove a discarded internal parameter](rules/remove-discarded-parameter/rule.md)"
        " | Cross-language | Can the callee drop the parameter? |\n",
        encoding="utf-8",
    )
    (rules / "reuse-existing-operation" / "rule.md").write_text(
        "---\nid: REF001\n---\n\n# Reuse an existing operation\n", encoding="utf-8"
    )
    (rules / "remove-discarded-parameter" / "rule.md").write_text(
        "---\nid: REF006\n---\n\n# Remove a discarded internal parameter\n", encoding="utf-8"
    )
    return skill


async def prepare_codenip_audit(
    tmp_path: Path, skill: Path | None
) -> tuple[YunxiaoReviewerPlugin, FakeRuntime, AgentTask, SubtaskRequest, AgentTask]:
    plugin, runtime = await setup_plugin(tmp_path, codenip_skill=skill)
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    root = plugin._task_for(make_change_request(), "test", "delivery-1")
    prepared_root = await plugin.prepare_task(root, (), None)
    coordinator = await plugin.prepare_subtask(
        prepared_root,
        SubtaskRequest(
            request_key="codenip",
            purpose="codenip",
            prompt="Audit the pinned diff for improvement opportunities.",
            inputs={"review_files": ["src/app.py"], "mr_body": "Add yunxiao support."},
        ),
    )
    task = AgentTask(
        task_id="coordinator-1",
        action=TaskAction.RUN,
        context_key="yunxiao:org/proj/repo#7/subtask/coordinator-1",
        kind=coordinator.kind,
        prompt=coordinator.prompt,
        developer_instructions=coordinator.developer_instructions,
        metadata={"purpose": "codenip", "inputs": coordinator.inputs, "plugin_id": plugin.id},
    )
    return plugin, runtime, prepared_root, coordinator, task


@pytest.mark.anyio
async def test_codenip_coordinator_prepared_with_installed_catalog(tmp_path: Path) -> None:
    skill = write_codenip_skill(tmp_path)
    plugin, _, _, coordinator, task = await prepare_codenip_audit(tmp_path, skill)

    assert plugin.config is not None
    assert plugin.config.codenip_skill == skill
    assert task.kind == "yunxiao_reviewer.codenip"
    assert task.metadata["inputs"]["codenip_rules"]["REF001"]["page"] == "rules/reuse-existing-operation/rule.md"
    assert task.metadata["inputs"]["review_scope"] == {"files": ["src/app.py"]}
    assert "REF001 · Reuse an existing operation (Cross-language)" in task.prompt
    assert "Add yunxiao support." in task.prompt
    assert "codenip-dispatch" in task.developer_instructions
    assert coordinator.memory_enabled is False


@pytest.mark.anyio
async def test_codenip_dispatch_creates_one_worker_per_frozen_rule(tmp_path: Path) -> None:
    skill = write_codenip_skill(tmp_path)
    plugin, runtime, _, _, task = await prepare_codenip_audit(tmp_path, skill)
    store = FakeStateStore()
    plugin.state_store = cast("StateStore", store)
    runtime.state_store = store

    result = await plugin.codenip_dispatch_control(task, CodenipDispatchInput(rule_ids=["REF001", "REF006"]))

    assert result["rule_ids"] == ["REF001", "REF006"]
    assert [item.request_key for item in runtime.subtasks] == ["codenip:REF001", "codenip:REF006"]
    assert store.frozen[("coordinator-1", "codenip_selection")] == ["REF001", "REF006"]

    frozen_task = task.model_copy(
        update={
            "metadata": {
                **task.metadata,
                "inputs": {**task.metadata["inputs"], "codenip_selection": ["REF001", "REF006"]},
            }
        }
    )
    rule = await plugin.prepare_subtask(frozen_task, codenip_rule_request(frozen_task, "REF001"))
    assert rule.kind == "yunxiao_reviewer.codenip-rule"
    assert rule.inputs == {"rule_id": "REF001", "review_scope": {"files": ["src/app.py"]}}
    assert "[REF001]" in rule.developer_instructions
    assert "# Reuse an existing operation" in rule.developer_instructions

    await plugin.codenip_dispatch_control(frozen_task, CodenipDispatchInput(rule_ids=["REF001", "REF006"]))
    assert len(runtime.subtasks) == 2


@pytest.mark.anyio
async def test_codenip_dispatch_rejects_unknown_or_frozen_selections(tmp_path: Path) -> None:
    skill = write_codenip_skill(tmp_path)
    plugin, _, _, _, task = await prepare_codenip_audit(tmp_path, skill)
    store = FakeStateStore()
    plugin.state_store = cast("StateStore", store)

    with pytest.raises(ValueError, match="outside the frozen Codenip catalog"):
        await plugin.codenip_dispatch_control(task, CodenipDispatchInput(rule_ids=["REF999"]))
    with pytest.raises(ValueError, match="distinct"):
        await plugin.codenip_dispatch_control(task, CodenipDispatchInput(rule_ids=["REF001", "REF001"]))

    frozen = task.model_copy(
        update={
            "metadata": {
                **task.metadata,
                "inputs": {**task.metadata["inputs"], "codenip_selection": ["REF001"]},
            }
        }
    )
    with pytest.raises(ValueError, match="already frozen"):
        await plugin.codenip_dispatch_control(frozen, CodenipDispatchInput(rule_ids=["REF006"]))


@pytest.mark.anyio
async def test_codenip_requires_skill_scope_and_coordinator_parent(tmp_path: Path) -> None:
    skill = write_codenip_skill(tmp_path)
    plugin, _, root, _, task = await prepare_codenip_audit(tmp_path, skill)

    with pytest.raises(ValueError, match="outside the merge request"):
        await plugin.prepare_subtask(
            root,
            SubtaskRequest(
                request_key="codenip",
                purpose="codenip",
                prompt="audit",
                inputs={"review_files": ["src/other.py"]},
            ),
        )

    rule_task = task.model_copy(update={"metadata": {**task.metadata, "purpose": "codenip-rule"}})
    with pytest.raises(ValueError, match="cannot dispatch"):
        await plugin.prepare_subtask(
            rule_task,
            SubtaskRequest(request_key="x", purpose="codenip", prompt="audit"),
        )

    no_skill, _ = await setup_plugin(tmp_path, codenip_skill=None)
    no_skill.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    queued = no_skill._task_for(make_change_request(), "test", "delivery-2")
    prepared = await no_skill.prepare_task(queued, (), None)
    with pytest.raises(ValueError, match="configure codenip_skill"):
        await no_skill.prepare_subtask(
            prepared,
            SubtaskRequest(
                request_key="codenip",
                purpose="codenip",
                prompt="audit",
                inputs={"review_files": ["src/app.py"]},
            ),
        )


@pytest.mark.anyio
async def test_cleanup_task_removes_the_merge_request_worktree(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    assert plugin.config is not None
    settings = plugin.config.repos["org/proj/repo"]

    result = await plugin.submit_cleanup(settings, 7)

    assert result["accepted"] is True
    task = runtime.tasks[0]
    assert task.action is TaskAction.CLEANUP
    assert task.context_key == "yunxiao:org/proj/repo#7"
    assert task.workspace is not None
    assert task.workspace.local_path == tmp_path / "repo"
    assert task.metadata["cleanup"] is True


@pytest.mark.anyio
async def test_closed_webhook_submits_cleanup_without_refreshing(tmp_path: Path) -> None:
    plugin, runtime = await setup_plugin(tmp_path)
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    app = FastAPI()
    app.include_router(runtime.router, prefix=runtime.prefix)
    transport = httpx.ASGITransport(app=app)
    payload = {
        "object_kind": "merge_request",
        "object_attributes": {
            "iid": 7,
            "state": "closed",
            "action": "close",
            "source_branch": "feat/yunxiao",
            "target_branch": "main",
            "source_project_id": 42,
            "target_project_id": 42,
        },
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/plugins/yunxiao-reviewer/webhook", json=payload, headers={"Codeup-Event": "Merge Request Hook"}
        )

    assert response.status_code == 202
    assert response.json()["accepted"] is True
    assert runtime.tasks[0].action is TaskAction.CLEANUP


@pytest.mark.anyio
async def test_post_process_uploads_architecture_projection_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "arch.png"
    image.write_bytes(b"png")
    plugin, runtime = await setup_plugin(
        tmp_path,
        projections={"enabled": [], "assets": {"branch": "review-images"}},
    )
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    yx = FakeYxLlm()
    plugin.yx_llm = cast("YxLlm", yx)
    monkeypatch.setattr(
        importlib.import_module("nyanpasu_yunxiao_reviewer.plugin"),
        "render_architecture_images",
        lambda results: [image],
    )
    task = plugin._task_for(make_change_request(), "poll", None)
    task = task.model_copy(
        update={
            "metadata": {
                **task.metadata,
                "review_projections": {"graph": {"status": "changed", "section": "architecture"}},
            }
        }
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

    assert yx.calls[0] == (
        "comment",
        7,
        "Summary.",
        None,
        [str(image)],
        "review-images",
    )


@pytest.mark.anyio
async def test_prepare_reviewer_perspective_prompt(tmp_path: Path) -> None:
    plugin, _ = await setup_plugin(tmp_path)
    plugin.client = cast("CodeupClient", FakeCodeupClient(make_change_request()))
    reviewer = ChangeRequestReviewer(
        user_id="u1", name="Alice", username="alice", state="active", review_opinion="PASS"
    )
    task = plugin._task_for(
        make_change_request(),
        "poll_reviewer",
        None,
        trigger_kind="reviewer_perspective",
        trigger_summary="Review requested from `Alice`.",
        reviewer=reviewer,
    )

    prepared = await plugin.prepare_task(task, (), None)

    assert "Requested reviewer perspective: Alice" in prepared.prompt
    assert "PASS" in prepared.prompt
    assert prepared.metadata["reviewer"]["name"] == "Alice"
    assert prepared.metadata["reviewer_scope"]["requested"] == ["Alice"]
