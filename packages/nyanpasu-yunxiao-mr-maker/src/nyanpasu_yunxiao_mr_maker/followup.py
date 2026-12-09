from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from loguru import logger

from nyanpasu.models import AgentTask, TaskAction
from nyanpasu_yunxiao.instructions import instruction_documents_for_repo
from nyanpasu_yunxiao.workspace import branch_workspace_ref
from nyanpasu_yunxiao_mr_maker.models import (
    FOLLOWUP_KIND,
    ManagedMergeRequest,
    MergeRequestPublishMetadata,
    YunxiaoMrMakerConfig,
)
from nyanpasu_yunxiao_mr_maker.prompt import build_follow_up_instructions, build_follow_up_prompt

if TYPE_CHECKING:
    from nyanpasu_yunxiao.client import CodeupClient
    from nyanpasu_yunxiao.models import ChangeRequest, ChangeRequestComment, FlowCISnapshot
    from nyanpasu_yunxiao_mr_maker.store import YunxiaoMrMakerStore

Submit = Callable[[AgentTask], Awaitable[dict]]


class YunxiaoMrMakerFollowUpPoller:
    def __init__(
        self,
        config: YunxiaoMrMakerConfig,
        *,
        store: YunxiaoMrMakerStore,
        client: CodeupClient,
        submit: Submit,
    ) -> None:
        self.config = config
        self.store = store
        self.client = client
        self.submit = submit
        self._stop = asyncio.Event()

    async def run_forever(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    await self.run_once()
                except Exception:
                    logger.exception("yunxiao mr maker follow-up poll cycle failed")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.config.follow_up_interval_seconds)
                except TimeoutError:
                    pass
        finally:
            logger.info("yunxiao mr maker follow-up poller stopped")

    async def shutdown(self) -> None:
        self._stop.set()

    async def run_once(self) -> int:
        records = await asyncio.to_thread(self.store.list_active_managed)
        submitted = 0
        for record in records:
            settings = self.config.repos.get(record.repo)
            if settings is None:
                logger.info("yunxiao mr maker follow-up skipped unmanaged repo task_id={}", record.task_id)
                continue
            try:
                mr = await self.client.get_change_request(settings, record.mr_iid)
            except Exception:
                logger.exception(
                    "yunxiao mr maker follow-up fetch failed task_id={} repo={} mr={}",
                    record.task_id,
                    record.repo,
                    record.mr_iid,
                )
                continue
            if not mr.is_open:
                cleanup = build_cleanup_task(self.config, record)
                try:
                    result = await self.submit(cleanup)
                except Exception:
                    logger.exception(
                        "yunxiao mr maker could not clean up closed mr task_id={} repo={} mr={}",
                        record.task_id,
                        record.repo,
                        record.mr_iid,
                    )
                    continue
                await asyncio.to_thread(
                    self.store.update_managed_cursor,
                    task_id=record.task_id,
                    last_digest=merge_request_digest(mr),
                    active=False,
                )
                logger.info(
                    "yunxiao mr maker cleaned up closed mr task_id={} repo={} mr={} accepted={}",
                    record.task_id,
                    record.repo,
                    record.mr_iid,
                    bool(result.get("accepted", False)),
                )
                continue
            comments = ()
            try:
                comments = (await self.client.list_comments(settings, record.mr_iid, resolved=False))[-50:]
            except Exception:
                logger.exception("yunxiao mr maker could not read comments mr={}", record.mr_iid)
            ci = None
            if settings.pipeline_ids:
                try:
                    ci = await self.client.flow_ci_snapshot(
                        settings,
                        mr,
                        max_runs=self.config.ci_max_runs,
                        log_jobs=self.config.ci_log_jobs,
                    )
                except Exception:
                    logger.exception("yunxiao mr maker could not read Flow CI mr={}", record.mr_iid)
                    continue
            digest = merge_request_digest(mr, ci_status=ci.status if ci is not None else "")
            if not record.last_digest:
                await asyncio.to_thread(
                    self.store.update_managed_cursor,
                    task_id=record.task_id,
                    last_digest=digest,
                    active=True,
                )
                continue
            if record.last_digest == digest:
                continue
            task = build_follow_up_task(self.config, record, mr, comments=comments, ci=ci)
            result = await self.submit(task)
            accepted = bool(result.get("accepted", False))
            submitted += int(accepted)
            logger.info(
                "yunxiao mr maker follow-up dispatched task_id={} follow_up_task_id={} repo={} mr={} accepted={}",
                record.task_id,
                task.task_id,
                record.repo,
                record.mr_iid,
                accepted,
            )
            await asyncio.to_thread(
                self.store.update_managed_cursor,
                task_id=record.task_id,
                last_digest=digest,
                active=True,
            )
        return submitted


def build_cleanup_task(config: YunxiaoMrMakerConfig, record: ManagedMergeRequest) -> AgentTask:
    settings = config.repos[record.repo]
    dedupe_key = f"yunxiao-mr-maker:{record.repo}#{record.mr_iid}:cleanup"
    return AgentTask(
        kind=FOLLOWUP_KIND,
        task_id=f"{record.task_id}-cleanup",
        action=TaskAction.CLEANUP,
        context_key=record.context_key,
        prompt=(
            f"Yunxiao merge request !{record.mr_iid} in {record.repo} is closed or merged. Clean up local agent state."
        ),
        dedupe_key=dedupe_key,
        workspace=branch_workspace_ref(repo=record.repo, settings=settings, branch=record.branch_name),
        metadata={"plugin_id": "yunxiao_mr_maker", "cleanup": True},
    )


def build_follow_up_task(
    config: YunxiaoMrMakerConfig,
    record: ManagedMergeRequest,
    mr: ChangeRequest,
    *,
    comments: tuple[ChangeRequestComment, ...] = (),
    ci: FlowCISnapshot | None = None,
) -> AgentTask:
    settings = config.repos[record.repo]
    publish = MergeRequestPublishMetadata(
        repo=record.repo,
        base_branch=record.base_branch,
        branch_name=record.branch_name,
        title=record.title,
        body=record.body,
        task=record.task,
        context_key=record.context_key,
        draft=False,
        dry_run=config.dry_run,
        git_author_name=config.git_author_name,
        git_author_email=config.git_author_email,
        remote_url=settings.git_remote,
        existing_mr_iid=record.mr_iid,
        existing_mr_url=record.mr_url,
    )
    task_id = f"{record.task_id}-followup-{int(time.time() * 1000)}"
    instructions = build_follow_up_instructions(config, dry_run=config.dry_run)
    return AgentTask(
        kind=FOLLOWUP_KIND,
        memory=settings.memory_access(record.repo),
        task_id=task_id,
        action=TaskAction.RUN,
        context_key=record.context_key,
        prompt=build_follow_up_prompt(
            publish=publish,
            mr=mr,
            comments=comments,
            ci=ci,
            include_original_task=True,
        ),
        developer_instructions=instructions,
        instruction_docs=instruction_documents_for_repo(
            repo=record.repo,
            plugin_instruction_docs=config.instruction_docs,
            repo_settings=config.repos,
        ),
        coalesce_key=f"yunxiao-mr-followup:{record.repo}#{record.mr_iid}",
        dedupe_key=task_id,
        workspace=branch_workspace_ref(repo=record.repo, settings=settings, branch=record.branch_name),
        metadata={
            "plugin_id": "yunxiao_mr_maker",
            "follow_up": True,
            "managed_mr": {
                "task_id": record.task_id,
                "repo": record.repo,
                "mr_iid": record.mr_iid,
                "mr_url": record.mr_url,
            },
            "publish": publish.model_dump(mode="json"),
        },
    )


def merge_request_digest(mr: ChangeRequest, *, ci_status: str = "") -> str:
    return f"{mr.state}:{mr.head_sha}:{mr.total_comments}:{mr.unresolved_comments}:{mr.updated_at}:{ci_status}"
