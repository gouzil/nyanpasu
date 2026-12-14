from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from loguru import logger

from nyanpasu_yunxiao.models import ChangeRequest, ChangeRequestComment, ChangeRequestReviewer, YunxiaoRepoSettings
from nyanpasu_yunxiao_reviewer.events import comment_is_from_agent, comment_trigger

if TYPE_CHECKING:
    from nyanpasu_yunxiao.client import CodeupClient
    from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
    from nyanpasu_yunxiao_reviewer.store import YunxiaoReviewerStore

Submit = Callable[[ChangeRequest, str, str | None], Awaitable[dict]]
SubmitComment = Callable[[ChangeRequest, ChangeRequestComment, str, str], Awaitable[dict]]
SubmitCleanup = Callable[[YunxiaoRepoSettings, int], Awaitable[dict]]
SubmitReviewer = Callable[[ChangeRequest, ChangeRequestReviewer, str], Awaitable[dict]]


class YunxiaoPoller:
    """Polls open Codeup merge requests and submits reviews for new heads."""

    def __init__(
        self,
        config: YunxiaoReviewerConfig,
        client: CodeupClient,
        store: YunxiaoReviewerStore,
        submit: Submit,
        *,
        submit_comment: SubmitComment | None = None,
        submit_cleanup: SubmitCleanup | None = None,
        submit_reviewer: SubmitReviewer | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self.client = client
        self.store = store
        self.submit = submit
        self.submit_comment = submit_comment
        self.submit_cleanup = submit_cleanup
        self.submit_reviewer = submit_reviewer
        self.sleep = sleep
        self._baselined_repos: set[str] = set()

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
            baseline_cycle = repo.repo not in self._baselined_repos
            for merge_request in merge_requests:
                try:
                    await self._consider(repo, merge_request, baseline_cycle=baseline_cycle)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "yunxiao poller could not inspect merge request repo={} iid={}",
                        repo.repo,
                        merge_request.iid,
                    )
            self._baselined_repos.add(repo.repo)
            await self._cleanup_closed(repo, {merge_request.iid for merge_request in merge_requests})

    async def _cleanup_closed(self, repo: YunxiaoRepoSettings, open_iids: set[int]) -> None:
        if self.submit_cleanup is None:
            return
        for iid, _head_sha in await asyncio.to_thread(self.store.heads, repo.repo):
            if iid in open_iids:
                continue
            try:
                await self.submit_cleanup(repo, iid)
            except Exception:
                logger.exception(
                    "yunxiao poller could not clean up closed merge request repo={} iid={}", repo.repo, iid
                )
                continue
            await asyncio.to_thread(self.store.forget, repo=repo.repo, iid=iid)
            logger.info("yunxiao poller cleaned up closed merge request repo={} iid={}", repo.repo, iid)

    async def _consider(self, repo: YunxiaoRepoSettings, listed: ChangeRequest, *, baseline_cycle: bool) -> None:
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
        if self.submit_reviewer is not None:
            try:
                await self._poll_reviewers(repo, merge_request)
            except Exception:
                logger.exception("yunxiao poller could not poll reviewers repo={} iid={}", repo.repo, merge_request.iid)
        if self.config.poll_comments and self.submit_comment is not None:
            try:
                await self._poll_comments(repo, merge_request)
            except Exception:
                logger.exception("yunxiao poller could not poll comments repo={} iid={}", repo.repo, merge_request.iid)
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
        if first and baseline_cycle and not self.config.poll_review_existing:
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

    async def _poll_reviewers(self, repo: YunxiaoRepoSettings, merge_request: ChangeRequest) -> None:
        assert self.submit_reviewer is not None
        for reviewer in self.store.new_reviewers(
            repo=repo.repo, iid=merge_request.iid, reviewers=merge_request.reviewers
        ):
            if reviewer.state and reviewer.state.casefold() != "active":
                self.store.record_reviewer(repo=repo.repo, iid=merge_request.iid, reviewer=reviewer)
                continue
            if self._is_agent_or_author(reviewer, merge_request):
                self.store.record_reviewer(repo=repo.repo, iid=merge_request.iid, reviewer=reviewer)
                continue
            await self.submit_reviewer(merge_request, reviewer, "poll_reviewer")
            self.store.record_reviewer(repo=repo.repo, iid=merge_request.iid, reviewer=reviewer)
            logger.info(
                "yunxiao poller submitted reviewer-perspective review repo={} iid={} reviewer={}",
                repo.repo,
                merge_request.iid,
                reviewer.name or reviewer.username or reviewer.user_id,
            )

    def _is_agent_or_author(self, reviewer: ChangeRequestReviewer, merge_request: ChangeRequest) -> bool:
        identities = {value.casefold() for value in (self.config.agent_login, merge_request.author) if value}
        if self.config.agent_user_id and reviewer.user_id == self.config.agent_user_id:
            return True
        return reviewer.name.casefold() in identities or reviewer.username.casefold() in identities

    async def _poll_comments(self, repo: YunxiaoRepoSettings, merge_request: ChangeRequest) -> None:
        comments = await self.client.list_comments(repo, merge_request.iid, resolved=False)
        for comment in self.store.new_comments(repo=repo.repo, iid=merge_request.iid, comments=comments):
            if comment_is_from_agent(
                author_id=comment.author_id,
                author_login=comment.author_username or comment.author,
                agent_user_id=self.config.agent_user_id,
                agent_login=self.config.agent_login,
            ):
                self.store.record_comment(repo=repo.repo, iid=merge_request.iid, comment=comment)
                continue
            trigger = comment_trigger(
                comment.content,
                agent_login=self.config.agent_login,
                agent_user_id=self.config.agent_user_id,
            )
            if trigger is None:
                self.store.record_comment(repo=repo.repo, iid=merge_request.iid, comment=comment)
                continue
            assert self.submit_comment is not None
            await self.submit_comment(merge_request, comment, "poll_comment", trigger[0])
            self.store.record_comment(repo=repo.repo, iid=merge_request.iid, comment=comment)
            logger.info(
                "yunxiao poller submitted comment-triggered review repo={} iid={} comment={} trigger={}",
                repo.repo,
                merge_request.iid,
                comment.comment_id,
                trigger[0],
            )
