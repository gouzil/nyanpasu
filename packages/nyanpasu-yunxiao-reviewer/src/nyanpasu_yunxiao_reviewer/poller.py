from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from loguru import logger

from nyanpasu_yunxiao.models import ChangeRequest, YunxiaoRepoSettings

if TYPE_CHECKING:
    from nyanpasu_yunxiao.client import CodeupClient
    from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
    from nyanpasu_yunxiao_reviewer.store import YunxiaoReviewerStore

Submit = Callable[[ChangeRequest, str, str | None], Awaitable[dict]]


class YunxiaoPoller:
    """Polls open Codeup merge requests and submits reviews for new heads."""

    def __init__(
        self,
        config: YunxiaoReviewerConfig,
        client: CodeupClient,
        store: YunxiaoReviewerStore,
        submit: Submit,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.client = client
        self.store = store
        self.submit = submit
        self.sleep = sleep

    async def run_forever(self) -> None:
        while True:
            await self.run_cycle()
            await self.sleep(self.config.poll_interval_seconds)

    async def run_cycle(self) -> None:
        for repo in self.config.repos.values():
            try:
                merge_requests = await self.client.list_open_change_requests(repo)
            except Exception:
                logger.exception("yunxiao poller could not list merge requests repo={}", repo.repo)
                continue
            for merge_request in merge_requests:
                try:
                    await self._consider(repo, merge_request)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "yunxiao poller could not inspect merge request repo={} iid={}",
                        repo.repo,
                        merge_request.iid,
                    )

    async def _consider(self, repo: YunxiaoRepoSettings, listed: ChangeRequest) -> None:
        if listed.draft or not listed.targets_any(repo.base_branches):
            return
        if listed.source_repo_id not in {0, repo.repo_id}:
            logger.info(
                "yunxiao poller skips cross-project merge request repo={} iid={} source_repo={}",
                repo.repo,
                listed.iid,
                listed.source_repo_id,
            )
            return
        detail = await self.client.get_change_request(repo, listed.iid)
        patch_sets = await self.client.list_patch_sets(repo, listed.iid)
        merge_request = detail.with_patch_sets(patch_sets)
        if not merge_request.head_sha:
            logger.warning("yunxiao poller found no head for repo={} iid={}", repo.repo, listed.iid)
            return
        ci_status: str | None = None
        if repo.pipeline_ids:
            try:
                ci = await self.client.flow_ci_snapshot(
                    repo,
                    merge_request,
                    max_runs=self.config.ci_max_runs,
                    log_jobs=self.config.ci_log_jobs,
                )
                ci_status = ci.status if ci is not None else ""
            except Exception:
                logger.exception("yunxiao poller could not read Flow CI repo={} iid={}", repo.repo, merge_request.iid)
        changed, first, head_changed, ci_changed = self.store.observe(
            repo=repo.repo,
            iid=merge_request.iid,
            head_sha=merge_request.head_sha,
            updated_at=merge_request.updated_at,
            ci_status=ci_status,
        )
        if not changed:
            return
        if first and not self.config.poll_review_existing:
            logger.info(
                "yunxiao poller baselined merge request repo={} iid={} head={}",
                repo.repo,
                merge_request.iid,
                merge_request.head_sha[:12],
            )
            return
        trigger = "poll"
        delivery_id: str | None = None
        if not head_changed and ci_changed:
            trigger = "ci_changed"
            delivery_id = f"{merge_request.head_sha}:{ci_status}:{int(time.time())}"
        try:
            await self.submit(merge_request, trigger, delivery_id)
        except Exception:
            self.store.forget(repo=repo.repo, iid=merge_request.iid)
            raise
        logger.info(
            "yunxiao poller submitted review repo={} iid={} head={} trigger={}",
            repo.repo,
            merge_request.iid,
            merge_request.head_sha[:12],
            trigger,
        )
