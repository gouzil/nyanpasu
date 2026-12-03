from __future__ import annotations

import asyncio
import re
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException
from loguru import logger

from nyanpasu.git_ops import safe_slug
from nyanpasu.models import AgentTask, TaskAction, TaskStatus
from nyanpasu_yunxiao.client import CodeupClient
from nyanpasu_yunxiao.errors import YunxiaoApiError, YunxiaoCliError
from nyanpasu_yunxiao.instructions import instruction_documents_for_repo
from nyanpasu_yunxiao.models import (
    ChangeRequest,
    YunxiaoIntegrationConfig,
    yunxiao_integration_from_config,
)
from nyanpasu_yunxiao.workspace import branch_workspace_ref
from nyanpasu_yunxiao_mr_maker.followup import YunxiaoMrMakerFollowUpPoller
from nyanpasu_yunxiao_mr_maker.models import (
    CREATE_KIND,
    CreateMergeRequestTaskRequest,
    ManagedMergeRequest,
    MergeRequestPlan,
    MergeRequestPublishMetadata,
    MergeRequestResult,
    YunxiaoMrMakerConfig,
)
from nyanpasu_yunxiao_mr_maker.prompt import (
    build_mr_maker_instructions,
    build_mr_maker_prompt,
    default_mr_body,
    title_from_task,
)
from nyanpasu_yunxiao_mr_maker.store import YunxiaoMrMakerStore

if TYPE_CHECKING:
    from pydantic import BaseModel

    from nyanpasu.models import AgentContext, TaskRunResult
    from nyanpasu.plugins import PluginRuntime

PLUGIN_ID = "yunxiao_mr_maker"


class YunxiaoMrMakerPlugin:
    id = PLUGIN_ID
    config_model: type[BaseModel] | None = YunxiaoMrMakerConfig

    def __init__(self) -> None:
        self.config: YunxiaoMrMakerConfig | None = None
        self.integration: YunxiaoIntegrationConfig | None = None
        self.runtime: PluginRuntime | None = None
        self.client: CodeupClient | None = None
        self.store: YunxiaoMrMakerStore | None = None
        self.follow_up_poller: YunxiaoMrMakerFollowUpPoller | None = None
        self.follow_up_task: asyncio.Task[None] | None = None

    async def setup(self, runtime: PluginRuntime, config: BaseModel | dict[str, Any]) -> None:
        if not isinstance(config, YunxiaoMrMakerConfig):
            config = YunxiaoMrMakerConfig.model_validate(config)
        self.config = config
        self.runtime = runtime
        self.integration = yunxiao_integration_from_config(
            runtime.config.integrations.get("yunxiao"), cwd=runtime.config.state_dir
        )
        self.client = CodeupClient(self.integration)
        self.store = YunxiaoMrMakerStore(runtime.config.db_path)
        runtime.add_router(self._router(), prefix="/plugins/yunxiao-mr-maker", tags=["yunxiao-mr-maker"])
        runtime.add_task_preparer(self.id, self.prepare_task)
        runtime.add_post_process_hook(self.id, self.post_process)
        if config.follow_up_enabled:
            self.follow_up_poller = YunxiaoMrMakerFollowUpPoller(
                config, store=self.store, client=self.client, submit=self._submit
            )
            self.follow_up_task = asyncio.create_task(self.follow_up_poller.run_forever())
        logger.info("yunxiao mr maker plugin started repos={}", ",".join(config.repos))

    async def shutdown(self) -> None:
        if self.follow_up_poller is not None:
            await self.follow_up_poller.shutdown()
        if self.follow_up_task is not None:
            self.follow_up_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.follow_up_task
        if self.client is not None:
            await self.client.aclose()
        logger.info("yunxiao mr maker plugin shutdown finished")

    def _router(self) -> APIRouter:
        router = APIRouter()

        @router.post("/tasks", status_code=202)
        async def create_task(request: CreateMergeRequestTaskRequest) -> dict[str, Any]:
            if self.runtime is None:
                raise HTTPException(status_code=503, detail="yunxiao mr maker plugin is not initialized")
            task = self.request_to_task(request)
            return await self.runtime.submit(task)

        @router.get("/tasks/{task_id}")
        async def task_result(task_id: str) -> dict[str, Any]:
            if self.store is None:
                raise HTTPException(status_code=503, detail="yunxiao mr maker plugin is not initialized")
            record = await asyncio.to_thread(self.store.get_result, task_id)
            if record is None:
                raise HTTPException(status_code=404, detail="task result is not available")
            return record.model_dump(mode="json")

        return router

    async def _submit(self, task: AgentTask) -> dict[str, Any]:
        assert self.runtime is not None
        return await self.runtime.submit(task)

    def request_to_task(self, request: CreateMergeRequestTaskRequest) -> AgentTask:
        if self.config is None:
            raise RuntimeError("yunxiao mr maker plugin is not initialized")
        settings = self.config.repos.get(request.repo)
        if settings is None:
            raise HTTPException(status_code=400, detail=f"repository is not configured: {request.repo}")
        base_branch = request.base_branch or self.config.default_base_branch
        if settings.base_branches and base_branch not in settings.base_branches:
            raise HTTPException(status_code=400, detail=f"base branch is not allowed: {base_branch}")
        task_id = request.task_id or _task_id(request.repo)
        branch_name = request.branch_name or _branch_name(self.config.branch_prefix, task_id)
        title = request.title or title_from_task(request.task)
        body = request.body or default_mr_body(request.task)
        context_key = request.context_key or f"yunxiao-mr-maker:{request.repo}:{task_id}"
        dry_run = self.config.dry_run if request.dry_run is None else request.dry_run
        draft = self.config.draft if request.draft is None else request.draft
        plan = MergeRequestPlan(
            repo=request.repo,
            base_branch=base_branch,
            branch_name=branch_name,
            title=title,
            body=body,
            task=request.task,
            commit_message=request.commit_message or title,
            draft=draft,
            dry_run=dry_run,
            git_author_name=self.config.git_author_name,
            git_author_email=self.config.git_author_email,
            remote_url=settings.git_remote,
        )
        publish = MergeRequestPublishMetadata(
            **plan.model_dump(),
            context_key=context_key,
        )
        return AgentTask(
            kind=CREATE_KIND,
            task_id=task_id,
            action=TaskAction.RUN,
            context_key=context_key,
            prompt=build_mr_maker_prompt(plan=plan),
            developer_instructions=build_mr_maker_instructions(self.config, dry_run=dry_run),
            workspace=branch_workspace_ref(repo=request.repo, settings=settings, branch=base_branch),
            memory=settings.memory_access(request.repo),
            instruction_docs=instruction_documents_for_repo(
                repo=request.repo,
                plugin_instruction_docs=self.config.instruction_docs,
                repo_settings=self.config.repos,
            ),
            dedupe_key=task_id,
            metadata={
                "plugin_id": self.id,
                "request": request.model_dump(mode="json"),
                "plan": plan.model_dump(mode="json"),
                "publish": publish.model_dump(mode="json"),
            },
        )

    async def prepare_task(
        self, task: AgentTask, coalesced: tuple[AgentTask, ...], context: AgentContext | None
    ) -> AgentTask:
        if self.config is None:
            raise RuntimeError("yunxiao mr maker plugin is not initialized")
        if task.action is not TaskAction.RUN:
            return task
        publish = MergeRequestPublishMetadata.model_validate(task.metadata["publish"])
        settings = self.config.repos.get(publish.repo)
        if settings is None:
            return task.model_copy(
                update={"action": TaskAction.IGNORED, "prompt": f"Repository is not configured: {publish.repo}"}
            )
        if task.kind == CREATE_KIND and settings.base_branches and publish.base_branch not in settings.base_branches:
            return task.model_copy(
                update={
                    "action": TaskAction.IGNORED,
                    "prompt": f"Base branch is not allowed: {publish.base_branch}",
                }
            )
        return task

    async def post_process(self, task: AgentTask, result: TaskRunResult) -> None:
        if self.config is None or self.client is None or self.store is None:
            raise RuntimeError("yunxiao mr maker plugin is not initialized")
        if task.kind != CREATE_KIND:
            return
        publish = MergeRequestPublishMetadata.model_validate(task.metadata["publish"])
        if result.status != TaskStatus.COMPLETED:
            await self._record_failure(publish, task.task_id, result.error or "agent task did not complete")
            return
        outcome = parse_merge_request_outcome(result.final_message)
        if publish.dry_run or outcome.status == "dry_run":
            await self._record(publish, task.task_id, "dry_run", error=outcome.reason)
            logger.info("yunxiao mr maker dry run finished task_id={}", task.task_id)
            return
        if outcome.status == "no_changes":
            await self._record(publish, task.task_id, "no_changes", error=outcome.reason)
            logger.info("yunxiao mr maker skipped task_id={} reason={}", task.task_id, outcome.reason)
            return
        if outcome.status != "ready":
            await self._record_failure(
                publish,
                task.task_id,
                "agent final message did not include `MR_READY: <branch>` or `NO_MR: <reason>`",
            )
            return
        if outcome.branch != publish.branch_name:
            await self._record_failure(
                publish,
                task.task_id,
                f"agent reported branch {outcome.branch!r}, expected {publish.branch_name!r}",
            )
            return
        settings = self.config.repos.get(publish.repo)
        if settings is None:
            await self._record_failure(publish, task.task_id, f"repository is not configured: {publish.repo}")
            return
        try:
            mr = await self.client.create_change_request(
                settings,
                source_branch=publish.branch_name,
                target_branch=publish.base_branch,
                title=publish.title,
                description=publish.body,
                draft=publish.draft,
            )
        except (YunxiaoApiError, YunxiaoCliError) as exc:
            logger.exception("yunxiao mr maker could not create merge request task_id={}", task.task_id)
            await self._record_failure(publish, task.task_id, str(exc))
            return
        if mr.iid <= 0:
            await self._record_failure(publish, task.task_id, "Codeup did not return a merge request id")
            return
        try:
            detailed = await self.client.get_change_request(settings, mr.iid)
        except (YunxiaoApiError, YunxiaoCliError):
            logger.warning("yunxiao mr maker could not refresh created merge request {}", mr.iid)
            detailed = mr
        published = detailed if detailed.web_url else detailed.model_copy(update={"web_url": mr.web_url})
        await self._record(publish, task.task_id, "published", mr=published)
        now = time.time()
        await asyncio.to_thread(
            self.store.upsert_managed,
            ManagedMergeRequest(
                task_id=task.task_id,
                repo=publish.repo,
                mr_iid=published.iid,
                mr_url=published.web_url,
                branch_name=publish.branch_name,
                base_branch=publish.base_branch,
                title=publish.title,
                body=publish.body,
                task=publish.task,
                context_key=publish.context_key,
                last_digest="",
                active=True,
                created_at=now,
                updated_at=now,
            ),
        )
        logger.info(
            "yunxiao mr maker published task_id={} repo={} mr={} url={}",
            task.task_id,
            publish.repo,
            published.iid,
            published.web_url,
        )

    async def _record(
        self,
        publish: MergeRequestPublishMetadata,
        task_id: str,
        status: str,
        *,
        mr: ChangeRequest | None = None,
        error: str | None = None,
    ) -> None:
        assert self.store is not None
        await asyncio.to_thread(
            self.store.upsert_result,
            MergeRequestResult(
                task_id=task_id,
                status=status,
                repo=publish.repo,
                branch_name=publish.branch_name,
                mr_iid=mr.iid if mr is not None else None,
                mr_url=mr.web_url if mr is not None else None,
                error=error,
                updated_at=time.time(),
            ),
        )

    async def _record_failure(self, publish: MergeRequestPublishMetadata, task_id: str, error: str) -> None:
        logger.warning("yunxiao mr maker failed task_id={} error={}", task_id, error)
        await self._record(publish, task_id, "failed", error=error)


class MergeRequestOutcome:
    def __init__(self, status: str, branch: str = "", reason: str = "") -> None:
        self.status = status
        self.branch = branch
        self.reason = reason


def parse_merge_request_outcome(message: str) -> MergeRequestOutcome:
    ready = _last_marker(message, r"MR_READY:\s*(\S+)")
    if ready is not None:
        return MergeRequestOutcome("ready", branch=ready)
    no_mr = _last_marker(message, r"NO_MR:\s*(.+)")
    if no_mr is not None:
        return MergeRequestOutcome("no_changes", reason=no_mr)
    dry_run = _last_marker(message, r"DRY_RUN:\s*(.+)")
    if dry_run is not None:
        return MergeRequestOutcome("dry_run", reason=dry_run)
    return MergeRequestOutcome("unknown")


def _last_marker(message: str, pattern: str) -> str | None:
    matches = re.findall(pattern, message)
    return matches[-1].strip() if matches else None


def _task_id(repo: str) -> str:
    return f"mr-maker-{safe_slug(repo)}-{int(time.time() * 1000)}"


def _branch_name(prefix: str, task_id: str) -> str:
    return f"{safe_slug(prefix)}/{safe_slug(task_id)}"


plugin = YunxiaoMrMakerPlugin()
