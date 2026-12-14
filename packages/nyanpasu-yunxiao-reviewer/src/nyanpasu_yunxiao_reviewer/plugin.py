from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import suppress
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request
from loguru import logger
from nyanpasu_memory.consolidation import MemoryPolicy

from nyanpasu.control_tools import ToolSpec
from nyanpasu.models import AgentTask, SubtaskRequest, TaskAction, TaskStatus, WorkspaceRef
from nyanpasu.store import StateStore
from nyanpasu_yunxiao.cli import YunxiaoCli
from nyanpasu_yunxiao.client import CodeupClient
from nyanpasu_yunxiao.errors import YunxiaoApiError, YunxiaoCliError
from nyanpasu_yunxiao.instructions import instruction_documents_for_repo
from nyanpasu_yunxiao.models import (
    ChangeRequest,
    ChangeRequestComment,
    ChangeRequestReviewer,
    YunxiaoIntegrationConfig,
    YunxiaoRepoSettings,
    yunxiao_integration_from_config,
)
from nyanpasu_yunxiao.workspace import change_request_workspace_ref
from nyanpasu_yunxiao.yx_llm import YxLlm
from nyanpasu_yunxiao_reviewer.codenip import (
    CODENIP_PURPOSES,
    CODENIP_RULE_CONCURRENCY,
    KIND_PREFIX,
    CodenipDispatchInput,
    codenip_rule_request,
    prepare_codenip,
)
from nyanpasu_yunxiao_reviewer.events import (
    ReviewAction,
    ReviewEvent,
    YunxiaoWebhookError,
    parse_codeup_event,
    repos_by_id,
    verify_webhook_token,
)
from nyanpasu_yunxiao_reviewer.memory_evidence import fetch_review_feedback
from nyanpasu_yunxiao_reviewer.models import REVIEW_KIND, ReviewFinding, YunxiaoReviewerConfig
from nyanpasu_yunxiao_reviewer.poller import YunxiaoPoller
from nyanpasu_yunxiao_reviewer.projection_runner import compare_projections, render_architecture_images
from nyanpasu_yunxiao_reviewer.prompt import (
    INLINE_FINDINGS_FILE,
    INSTRUCTIONS_DIR,
    build_review_instructions,
    build_review_prompt,
    ignored_prompt,
)
from nyanpasu_yunxiao_reviewer.store import YunxiaoReviewerStore

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic import BaseModel

    from nyanpasu.models import AgentContext, TaskRunResult
    from nyanpasu.plugins import PluginRuntime

PLUGIN_ID = "yunxiao_reviewer"


def _projection_context(results: dict[str, Any] | None) -> str:
    if not results:
        return ""
    lines: list[str] = []
    for name, result in results.items():
        if result.get("status") != "changed" or result.get("section") != "architecture":
            continue
        summaries = [
            str(candidate["summary"])
            for candidate in result.get("candidates", {}).values()
            if isinstance(candidate, dict) and candidate.get("summary")
        ]
        if summaries:
            lines.append(f"- {name}: " + "；".join(summaries[:4]))
    return "\n".join(lines)


class YunxiaoReviewerPlugin:
    id = PLUGIN_ID
    config_model: type[BaseModel] | None = YunxiaoReviewerConfig

    def memory_policies(self, config: BaseModel | dict[str, Any], runtime_config: Any) -> dict[str, MemoryPolicy]:
        if not isinstance(config, YunxiaoReviewerConfig):
            config = YunxiaoReviewerConfig.model_validate(config)
        integration = yunxiao_integration_from_config(
            runtime_config.integrations.get("yunxiao"), cwd=runtime_config.state_dir
        )

        async def evidence(source: AgentTask, cutoff: float) -> list[dict[str, Any]]:
            raw = source.metadata.get("change_request")
            if not isinstance(raw, dict):
                return []
            current = self.config or config
            change = ChangeRequest.model_validate(raw)
            settings = current.repos.get(change.repo)
            if settings is None:
                return []
            client = self.client
            if client is None:
                client = CodeupClient(integration, runner=self.cli or YunxiaoCli(integration))
            try:
                live = await client.get_change_request(settings, change.iid)
                comments = await client.list_comments(settings, change.iid)
            except Exception:
                logger.exception("yunxiao reviewer could not collect memory feedback for {}", change.key)
                return []
            return fetch_review_feedback(
                live,
                comments,
                agent_login=current.agent_login,
                agent_user_id=current.agent_user_id,
                cutoff=cutoff,
            )

        return {
            "yunxiao_reviewer.review": MemoryPolicy(
                extraction=(INSTRUCTIONS_DIR / "memory-extraction.md").read_text(encoding="utf-8"),
                summary=(INSTRUCTIONS_DIR / "memory-summary.md").read_text(encoding="utf-8"),
                audiences=("yunxiao_reviewer.review", "yunxiao_reviewer.codenip"),
                evidence_provider=evidence,
            )
        }

    def __init__(self) -> None:
        self.config: YunxiaoReviewerConfig | None = None
        self.integration: YunxiaoIntegrationConfig | None = None
        self.runtime: PluginRuntime | None = None
        self.cli: YunxiaoCli | None = None
        self.client: CodeupClient | None = None
        self.yx_llm: YxLlm | None = None
        self.store: YunxiaoReviewerStore | None = None
        self.state_store: StateStore | None = None
        self.poller_task: asyncio.Task[None] | None = None

    async def setup(self, runtime: PluginRuntime, config: BaseModel | dict[str, Any]) -> None:
        if not isinstance(config, YunxiaoReviewerConfig):
            config = YunxiaoReviewerConfig.model_validate(config)
        self.runtime = runtime
        self.integration = yunxiao_integration_from_config(
            runtime.config.integrations.get("yunxiao"), cwd=runtime.config.state_dir
        )
        self.cli = YunxiaoCli(self.integration)
        self.client = CodeupClient(self.integration, runner=self.cli)
        if config.auto_detect_agent and (not config.agent_login or not config.agent_user_id):
            try:
                user = await asyncio.to_thread(self.cli.auth_user)
            except (YunxiaoApiError, YunxiaoCliError):
                logger.exception("yunxiao reviewer could not auto-detect the CLI account")
            else:
                updates: dict[str, str] = {}
                if not config.agent_login:
                    login = user.get("username") or user.get("displayName")
                    if login:
                        updates["agent_login"] = login
                if not config.agent_user_id and user.get("id"):
                    updates["agent_user_id"] = user["id"]
                if updates:
                    config = config.model_copy(update=updates)
        self.config = config
        self.yx_llm = (
            YxLlm(
                self.integration,
                bin=config.yx_llm_bin,
                timeout=config.yx_llm_timeout_seconds,
            )
            if config.yx_llm_bin
            else None
        )
        self.store = YunxiaoReviewerStore(runtime.config.db_path)
        self.state_store = StateStore(runtime.config.db_path)
        runtime.add_router(
            self._router(),
            prefix="/plugins/yunxiao-reviewer",
            tags=["yunxiao-reviewer"],
            require_auth=not bool(config.webhook_secret),
        )
        runtime.add_task_preparer(self.id, self.prepare_task)
        runtime.add_subtask_preparer(self.id, self.prepare_subtask)
        runtime.add_task_control_tools(self.id, self.task_control_tools())
        runtime.limit_subtask_concurrency(f"{KIND_PREFIX}.codenip-rule", CODENIP_RULE_CONCURRENCY)
        runtime.add_post_process_hook(self.id, self.post_process)
        if config.poll_enabled:
            poller = YunxiaoPoller(
                config,
                self.client,
                self.store,
                self.submit_change_request,
                submit_comment=self.submit_comment,
                submit_cleanup=self.submit_cleanup,
                submit_reviewer=self.submit_reviewer,
            )
            self.poller_task = asyncio.create_task(poller.run_forever())
            logger.info(
                "yunxiao reviewer poller started repos={} interval_sec={}",
                ",".join(config.repos),
                config.poll_interval_seconds,
            )

    async def shutdown(self) -> None:
        if self.poller_task is not None:
            self.poller_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.poller_task
        if self.client is not None:
            await self.client.aclose()
        logger.info("yunxiao reviewer plugin shutdown finished")

    def _router(self) -> APIRouter:
        router = APIRouter()

        @router.post("/webhook", status_code=202)
        async def webhook(
            request: Request,
            codeup_event: Annotated[str | None, Header(alias="Codeup-Event")] = None,
            codeup_token: Annotated[str | None, Header(alias="X-Codeup-Token")] = None,
        ) -> dict[str, Any]:
            if self.config is None or self.runtime is None:
                raise HTTPException(status_code=503, detail="yunxiao reviewer plugin is not initialized")
            body = await request.body()
            try:
                verify_webhook_token(
                    header_token=codeup_token,
                    query_token=request.query_params.get("token"),
                    secret=self.config.webhook_secret,
                )
            except YunxiaoWebhookError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=400, detail=f"invalid JSON payload: {exc}") from exc
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="webhook payload must be a JSON object")
            delivery_id = request.headers.get("X-Codeup-Delivery") or hashlib.sha256(body).hexdigest()
            event = parse_codeup_event(
                codeup_event,
                delivery_id,
                payload,
                repos_by_id=repos_by_id(self.config.repos),
                agent_login=self.config.agent_login,
                agent_user_id=self.config.agent_user_id,
            )
            if event.action not in {ReviewAction.REVIEW, ReviewAction.CLEANUP}:
                logger.info("yunxiao review admission declined delivery_id={} reason={}", delivery_id, event.reason)
                return {"accepted": False, "delivery_id": delivery_id, "reason": event.reason}
            return await self.dispatch_event(event)

        return router

    async def dispatch_event(self, event: ReviewEvent) -> dict[str, Any]:
        assert self.config is not None
        assert self.client is not None
        change_request = event.change_request
        if change_request is None:
            raise HTTPException(status_code=400, detail="review event has no merge request")
        settings = self.config.repos.get(change_request.repo)
        if settings is None:
            raise HTTPException(status_code=400, detail=f"repository is not configured: {change_request.repo}")
        if event.action is ReviewAction.CLEANUP:
            return await self.submit_cleanup(settings, change_request.iid)
        try:
            live = await self.client.load_change_request(settings, change_request.iid)
        except (YunxiaoApiError, YunxiaoCliError) as exc:
            logger.warning("yunxiao webhook could not refresh {}: {}", change_request.key, exc)
            raise HTTPException(status_code=503, detail="could not refresh the merge request") from exc
        if event.source == "Note Hook" and event.comment_id:
            try:
                comments = await self.client.list_comments(settings, live.iid)
                match = next(
                    (
                        item
                        for item in comments
                        if item.note_id == event.comment_id or item.comment_id == event.comment_id
                    ),
                    None,
                )
                if match is not None:
                    event = event.model_copy(
                        update={
                            "comment_id": match.comment_id,
                            "comment_body": match.content or event.comment_body,
                        }
                    )
            except Exception:
                logger.exception("yunxiao reviewer could not resolve the note comment id")
        reason = self._ineligible(live, settings)
        if reason is not None:
            logger.info("yunxiao review admission declined {} reason={}", live.key, reason)
            return {"accepted": False, "delivery_id": event.delivery_id, "reason": reason}
        return await self.submit_event(live, event)

    async def submit_cleanup(self, settings: YunxiaoRepoSettings, iid: int) -> dict[str, Any]:
        assert self.runtime is not None
        context_key = f"yunxiao:{settings.repo}#{iid}"
        dedupe_key = f"{context_key}:cleanup"
        task = AgentTask(
            task_id="yunxiao-" + hashlib.sha256(dedupe_key.encode()).hexdigest()[:24],
            action=TaskAction.CLEANUP,
            kind=REVIEW_KIND,
            context_key=context_key,
            prompt=f"Yunxiao merge request !{iid} in {settings.repo} is closed or merged. Clean up local agent state.",
            dedupe_key=dedupe_key,
            workspace=WorkspaceRef(key=settings.repo, local_path=settings.local_path, remote=settings.git_remote),
            metadata={"plugin_id": self.id, "cleanup": True},
        )
        return await self.runtime.submit(task)

    async def submit_event(self, change_request: ChangeRequest, event: ReviewEvent) -> dict[str, Any]:
        assert self.runtime is not None
        task = self._task_for(
            change_request,
            event.source,
            event.delivery_id,
            trigger_kind=event.trigger,
            trigger_summary=event.trigger_summary,
            comment_id=event.comment_id,
            comment_body=event.comment_body,
        )
        return await self.runtime.submit(task)

    async def submit_reviewer(
        self,
        change_request: ChangeRequest,
        reviewer: ChangeRequestReviewer,
        source: str,
    ) -> dict[str, Any]:
        assert self.runtime is not None
        name = reviewer.name or reviewer.username or reviewer.user_id
        task = self._task_for(
            change_request,
            source,
            None,
            trigger_kind="reviewer_perspective",
            trigger_summary=f"Review requested from `{name}`.",
            reviewer=reviewer,
        )
        return await self.runtime.submit(task)

    async def submit_comment(
        self,
        change_request: ChangeRequest,
        comment: ChangeRequestComment,
        source: str,
        trigger: str,
    ) -> dict[str, Any]:
        assert self.runtime is not None
        assert self.config is not None
        summary = (
            "Comment requested review with `/review`."
            if trigger == "review_command"
            else f"Comment mentioned `@{self.config.agent_login or self.config.agent_user_id or 'agent'}`."
        )
        task = self._task_for(
            change_request,
            source,
            None,
            trigger_kind=trigger,
            trigger_summary=summary,
            comment_id=comment.comment_id,
            comment_body=comment.content,
        )
        return await self.runtime.submit(task)

    async def submit_change_request(
        self, change_request: ChangeRequest, source: str, delivery_id: str | None = None
    ) -> dict[str, Any]:
        assert self.runtime is not None
        task = self._task_for(change_request, source, delivery_id)
        return await self.runtime.submit(task)

    def _task_for(
        self,
        change_request: ChangeRequest,
        source: str,
        delivery_id: str | None,
        *,
        trigger_kind: str = "",
        trigger_summary: str = "",
        comment_id: str = "",
        comment_body: str = "",
        reviewer: ChangeRequestReviewer | None = None,
    ) -> AgentTask:
        assert self.config is not None
        settings = self.config.repos[change_request.repo]
        head = change_request.head_sha or delivery_id or "unknown"
        dedupe_key = f"yunxiao:{change_request.repo}#{change_request.iid}@{head}"
        if reviewer is not None:
            dedupe_key = f"{dedupe_key}:reviewer:{reviewer.key}"
        elif comment_id:
            dedupe_key = f"{dedupe_key}:comment:{comment_id}"
        elif source == "ci_changed" and delivery_id:
            dedupe_key = f"{dedupe_key}:ci:{delivery_id}"
        context_key = f"yunxiao:{change_request.repo}#{change_request.iid}"
        return AgentTask(
            task_id="yunxiao-" + hashlib.sha256(dedupe_key.encode()).hexdigest()[:24],
            action=TaskAction.RUN,
            kind=REVIEW_KIND,
            context_key=context_key,
            prompt=f"Review {change_request.repo} merge request !{change_request.iid}.",
            dedupe_key=dedupe_key,
            workspace=change_request_workspace_ref(change_request, settings),
            memory=settings.memory_access(change_request.repo),
            metadata={
                "plugin_id": self.id,
                "change_request": change_request.model_dump(mode="json"),
                "trigger": trigger_kind or source,
                "trigger_summary": trigger_summary,
                "comment_id": comment_id,
                "comment_body": comment_body,
                "merge_request_author": change_request.author,
                "reviewer_scope": self._reviewer_scope(change_request, reviewer),
                **({"reviewer": reviewer.model_dump(mode="json")} if reviewer is not None else {}),
            },
        )

    def _reviewer_scope(
        self, change_request: ChangeRequest, selected: ChangeRequestReviewer | None = None
    ) -> dict[str, Any]:
        """Identify only the explicitly requested reviewer, matching the GitHub scope contract."""
        names: list[str] = []
        if selected is not None:
            name = selected.name or selected.username or selected.user_id
            if name:
                names.append(name)
        return {"repository": change_request.repo, "requested": names}

    async def prepare_task(
        self, task: AgentTask, coalesced: tuple[AgentTask, ...], context: AgentContext | None
    ) -> AgentTask:
        assert self.config is not None
        assert self.client is not None
        if task.action is not TaskAction.RUN:
            return task
        queued = ChangeRequest.model_validate(task.metadata["change_request"])
        settings = self.config.repos.get(queued.repo)
        if settings is None:
            return task.model_copy(
                update={"action": TaskAction.IGNORED, "prompt": ignored_prompt(queued, "repository is not configured")}
            )
        live = await self.client.load_change_request(settings, queued.iid)
        reason = self._ineligible(live, settings)
        if reason is not None:
            return task.model_copy(
                update={
                    "action": TaskAction.IGNORED,
                    "prompt": ignored_prompt(live, reason),
                    "metadata": {**task.metadata, "change_request": live.model_dump(mode="json")},
                }
            )
        external_context = ""
        if self.yx_llm is not None:
            try:
                external_context = (await asyncio.to_thread(self.yx_llm.view, settings, live.iid))[:30000]
            except (YunxiaoCliError, OSError):
                logger.exception("yunxiao reviewer could not read yx-llm context for {}", live.key)
        comments = ()
        ci = None
        if not external_context:
            try:
                comments = (await self.client.list_comments(settings, live.iid))[-50:]
            except Exception:
                logger.exception("yunxiao reviewer could not read comments for {}", live.key)
            try:
                ci = await self.client.flow_ci_snapshot(
                    settings,
                    live,
                    max_runs=self.config.ci_max_runs,
                    log_jobs=self.config.ci_log_jobs,
                )
            except Exception:
                logger.exception("yunxiao reviewer could not read Flow CI for {}", live.key)
        trigger = str(task.metadata.get("trigger") or "")
        trigger_summary = str(task.metadata.get("trigger_summary") or "")
        comment_body = str(task.metadata.get("comment_body") or "")
        raw_reviewer = task.metadata.get("reviewer")
        reviewer = ChangeRequestReviewer.model_validate(raw_reviewer) if isinstance(raw_reviewer, dict) else None
        projection_results: dict[str, Any] | None = None
        if (
            settings.projections is not None
            and live.changed_files
            and live.base_sha
            and live.head_sha
            and self.runtime is not None
        ):
            inventory = {
                "merge_base_sha": live.base_sha,
                "head_sha": live.head_sha,
                "files": [{"path": item.path} for item in live.changed_files],
                "web_url": live.web_url,
            }
            try:
                results = await asyncio.to_thread(
                    compare_projections,
                    settings.projections,
                    live.repo,
                    settings.local_path,
                    inventory,
                    self.runtime.config,
                )
            except Exception:
                logger.exception("yunxiao reviewer could not compare projections for {}", live.key)
            else:
                if any(result.get("status") != "unmatched" for result in results.values()):
                    projection_results = results
        metadata = {
            **task.metadata,
            "change_request": live.model_dump(mode="json"),
            "merge_request_author": live.author,
            "reviewer_scope": self._reviewer_scope(live, reviewer),
            "memory_query": "\n".join([live.title, live.description, *(item.path for item in live.changed_files)]),
        }
        if projection_results is not None:
            metadata["review_projections"] = projection_results
        return task.model_copy(
            update={
                "workspace": change_request_workspace_ref(live, settings),
                "prompt": build_review_prompt(
                    self.config,
                    live,
                    "{{NYANPASU_WORKTREE}}",
                    comments=comments,
                    ci=ci,
                    external_context=external_context,
                    trigger=trigger,
                    trigger_summary=trigger_summary,
                    comment_body=comment_body,
                    projection_context=_projection_context(projection_results),
                    reviewer=reviewer,
                ),
                "developer_instructions": build_review_instructions(self.config, live),
                "instruction_docs": instruction_documents_for_repo(
                    repo=live.repo,
                    plugin_instruction_docs=self.config.instruction_docs,
                    repo_settings=self.config.repos,
                ),
                "metadata": metadata,
            }
        )

    async def prepare_subtask(self, parent: AgentTask, request: SubtaskRequest) -> SubtaskRequest:
        assert self.config is not None
        assert self.runtime is not None
        parent_purpose = parent.metadata.get("purpose")
        if parent_purpose == "codenip-rule":
            raise ValueError("Codenip rule workers cannot dispatch subtasks")
        if request.purpose not in CODENIP_PURPOSES:
            raise ValueError("the Yunxiao reviewer only dispatches Codenip subtasks")
        if request.developer_instructions.strip():
            raise ValueError(
                "reviewer child roles are supplied by the plugin; omit developer_instructions "
                "and put task-specific constraints in the prompt"
            )
        if request.revision not in {None, parent.workspace.revision if parent.workspace else None}:
            raise ValueError("Codenip subtasks must use the pinned merge request head")
        if parent_purpose == "codenip":
            if request.purpose != "codenip-rule":
                raise ValueError("the Codenip coordinator only dispatches Codenip rule workers")
            inputs = parent.metadata["inputs"]
            selection = inputs.get("codenip_selection", inputs["codenip_rules"])
            identity = request.request_key.removeprefix("codenip:")
            if selection is None or identity not in selection or request != codenip_rule_request(parent, identity):
                raise ValueError("use codenip-dispatch to admit the frozen Codenip rule assignments")
            files = request.inputs["review_files"]
        else:
            if request.purpose != "codenip":
                raise ValueError("Codenip coordination must be requested by the root reviewer")
            files = self._review_files(parent, request.inputs.get("review_files"))
            request = request.model_copy(
                update={"inputs": {key: value for key, value in request.inputs.items() if key != "review_files"}}
            )
        prepared = await asyncio.to_thread(
            prepare_codenip, self.runtime.config, self.config.codenip_skill, parent, request
        )
        return prepared.model_copy(
            update={
                "prompt": prepared.prompt
                + "\n\nPinned review assignment (JSON data):\n"
                + json.dumps({"review_files": files}, ensure_ascii=False),
                "inputs": {**prepared.inputs, "review_scope": {"files": files}},
            }
        )

    def _review_files(self, parent: AgentTask, files: object) -> list[str]:
        if not isinstance(files, list) or not files or not all(isinstance(path, str) and path for path in files):
            raise ValueError("inputs.review_files must list the changed files owned by this audit")
        if len(files) != len(set(files)):
            raise ValueError("inputs.review_files must contain unique changed files")
        change_request = ChangeRequest.model_validate(parent.metadata["change_request"])
        allowed = {item.path for item in change_request.changed_files}
        if outside := sorted(set(files) - allowed):
            raise ValueError("Codenip review files are outside the merge request: " + ", ".join(outside))
        return files

    def task_control_tools(self) -> tuple[ToolSpec[Any], ...]:
        return (
            ToolSpec(
                "codenip-dispatch",
                "Codenip coordinator: freeze and queue the selected rule_ids. Omit rule_ids to retry a frozen "
                "selection. Await the returned active_task_ids when present.",
                CodenipDispatchInput,
                self.codenip_dispatch_control,
                lambda task: (
                    task.kind == f"{KIND_PREFIX}.codenip" and bool(task.metadata.get("inputs", {}).get("codenip_rules"))
                ),
            ),
        )

    async def codenip_dispatch_control(self, task: AgentTask, request: CodenipDispatchInput) -> dict[str, Any]:
        assert self.runtime is not None
        assert self.state_store is not None
        store = self.state_store
        inputs = task.metadata["inputs"]
        catalog = inputs["codenip_rules"]
        selection = inputs.get("codenip_selection", sorted(catalog))
        if request.rule_ids is not None:
            requested = sorted(set(request.rule_ids))
            if len(requested) != len(request.rule_ids):
                raise ValueError("rule_ids must be distinct")
            if unknown := sorted(set(requested) - catalog.keys()):
                raise ValueError(f"rule_ids are outside the frozen Codenip catalog: {', '.join(unknown)}")
            if selection is None:
                await asyncio.to_thread(store.freeze_task_input, task.task_id, "codenip_selection", requested)
                selection = requested
            elif selection != requested:
                raise ValueError("the Codenip rule selection is already frozen")
        if selection is None:
            raise ValueError("rule_ids are required to select Codenip rules")

        def queued_rules() -> set[str]:
            return {
                store.task_request(child.task_id).metadata["inputs"]["rule_id"]
                for child in store.subtasks(task.task_id, previous_rounds=True)
            }

        for identity in sorted(set(selection) - await asyncio.to_thread(queued_rules)):
            await self.runtime.create_subtask(task.task_id, codenip_rule_request(task, identity))
        workers = await asyncio.to_thread(store.subtasks, task.task_id)
        active = [
            child.task_id
            for child in workers
            if child.status in {TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.WAITING}
        ]
        return {"rule_ids": selection, "total": len(selection), "remaining": 0, "active_task_ids": active}

    def _ineligible(self, change_request: ChangeRequest, settings: YunxiaoRepoSettings) -> str | None:
        if not change_request.is_open:
            return f"merge request is {change_request.state}"
        if change_request.draft:
            return "merge request is a draft"
        if not change_request.targets_any(settings.base_branches):
            return f"target branch {change_request.target_branch} is not configured for review"
        if change_request.source_repo_id not in {0, settings.repo_id}:
            return "cross-project merge requests are not supported yet"
        if not change_request.head_sha:
            return "merge request has no source commit"
        return None

    async def post_process(self, task: AgentTask, result: TaskRunResult) -> None:
        if self.config is None or self.client is None or self.store is None:
            raise RuntimeError("yunxiao reviewer plugin is not initialized")
        if task.action is not TaskAction.RUN or task.kind != REVIEW_KIND or result.status != TaskStatus.COMPLETED:
            return
        if not self.config.can_publish:
            logger.info("yunxiao reviewer publication disabled task_id={}", task.task_id)
            return
        if self.store.was_published(task.task_id):
            return
        change_request = ChangeRequest.model_validate(task.metadata["change_request"])
        settings = self.config.repos.get(change_request.repo)
        if settings is None:
            logger.warning("yunxiao reviewer cannot publish unconfigured repo={}", change_request.repo)
            return
        content = result.final_message.strip()[:65000]
        reply_to = str(task.metadata.get("comment_id") or "") or None
        projection_images = await self._projection_images(task, settings)
        projection_branch = (
            settings.projections.assets.branch
            if settings.projections is not None and settings.projections.assets is not None
            else None
        )
        comment_id = ""
        if content:
            if self.yx_llm is not None:
                try:
                    await asyncio.to_thread(
                        self.yx_llm.comment,
                        settings,
                        change_request.iid,
                        content,
                        reply_to=reply_to,
                        images=[str(image) for image in projection_images]
                        if projection_images and reply_to is None
                        else None,
                        image_branch=projection_branch if reply_to is None else None,
                    )
                except (YunxiaoCliError, OSError):
                    logger.exception("yunxiao reviewer could not publish global review through yx-llm")
                    response = await self._publish_global_api(
                        change_request, settings, content, task.task_id, reply_to=reply_to
                    )
                    if response is None:
                        return
                    comment_id = response
                else:
                    comment_id = "yx-llm"
            else:
                response = await self._publish_global_api(
                    change_request, settings, content, task.task_id, reply_to=reply_to
                )
                if response is None:
                    return
                comment_id = response
        if projection_images and reply_to is not None and self.yx_llm is not None and projection_branch:
            await self._publish_projection_comment(settings, change_request, projection_images, projection_branch)
        findings = (
            load_review_findings(
                result.session_worktree,
                changed_paths={item.path for item in change_request.changed_files},
                limit=self.config.max_inline_comments,
            )
            if (self.config.inline_comments or self.config.submit_review_opinion)
            else []
        )
        inline_count = await self._publish_inline(change_request, settings, findings)
        if not content and inline_count == 0:
            logger.info("yunxiao reviewer had no review body or inline findings task_id={}", task.task_id)
            return
        if self.config.submit_review_opinion:
            opinion = "NOT_PASS" if findings else "PASS"
            if self.yx_llm is not None:
                try:
                    await asyncio.to_thread(
                        self.yx_llm.review,
                        settings,
                        change_request.iid,
                        opinion=opinion,
                        body=content or None,
                    )
                except (YunxiaoCliError, OSError):
                    logger.exception("yunxiao reviewer could not submit review opinion through yx-llm")
                    await self._submit_review_api(settings, change_request, opinion, content)
            else:
                await self._submit_review_api(settings, change_request, opinion, content)
        self.store.record_publication(
            task_id=task.task_id,
            repo=change_request.repo,
            iid=change_request.iid,
            head_sha=change_request.head_sha,
            comment_id=comment_id,
        )
        logger.info(
            "yunxiao reviewer published review repo={} iid={} head={} task_id={} inline={}",
            change_request.repo,
            change_request.iid,
            change_request.head_sha[:12],
            task.task_id,
            inline_count,
        )

    async def _projection_images(self, task: AgentTask, settings: Any) -> list[Path]:
        results = task.metadata.get("review_projections")
        if not isinstance(results, dict) or settings.projections is None or settings.projections.assets is None:
            return []
        try:
            return await asyncio.to_thread(render_architecture_images, results)
        except Exception:
            logger.exception("yunxiao reviewer could not render architecture projections task_id={}", task.task_id)
            return []

    async def _publish_projection_comment(
        self,
        settings: Any,
        change_request: ChangeRequest,
        images: list[Path],
        image_branch: str,
    ) -> None:
        assert self.yx_llm is not None
        try:
            await asyncio.to_thread(
                self.yx_llm.comment,
                settings,
                change_request.iid,
                "Architecture projections for this merge request.",
                images=[str(image) for image in images],
                image_branch=image_branch,
            )
        except (YunxiaoCliError, OSError):
            logger.exception("yunxiao reviewer could not publish architecture projections")

    async def _submit_review_api(
        self,
        settings: YunxiaoRepoSettings,
        change_request: ChangeRequest,
        opinion: str,
        content: str,
    ) -> None:
        assert self.client is not None
        try:
            await self.client.review_change_request(
                settings,
                change_request.iid,
                opinion=opinion,
                comment=content or None,
            )
        except (YunxiaoApiError, YunxiaoCliError):
            logger.exception("yunxiao reviewer could not submit review opinion through yunxiao api")

    async def _publish_global_api(
        self,
        change_request: ChangeRequest,
        settings: YunxiaoRepoSettings,
        content: str,
        task_id: str,
        *,
        reply_to: str | None = None,
    ) -> str | None:
        assert self.client is not None
        try:
            response = await self.client.create_comment(
                settings,
                change_request.iid,
                content,
                patch_set_id=change_request.patch_set_id,
                parent_comment_id=reply_to,
            )
        except (YunxiaoApiError, YunxiaoCliError):
            logger.exception(
                "yunxiao reviewer could not publish global review repo={} iid={} task_id={}",
                change_request.repo,
                change_request.iid,
                task_id,
            )
            if reply_to is None:
                return None
            try:
                response = await self.client.create_comment(
                    settings,
                    change_request.iid,
                    content,
                    patch_set_id=change_request.patch_set_id,
                )
            except (YunxiaoApiError, YunxiaoCliError):
                logger.exception("yunxiao reviewer could not publish the global fallback either")
                return None
        return str(
            response.get("comment_biz_id")
            or response.get("id")
            or response.get("commentId")
            or response.get("bizId")
            or ""
        )

    async def _publish_inline(
        self,
        change_request: ChangeRequest,
        settings: YunxiaoRepoSettings,
        findings: list[ReviewFinding],
    ) -> int:
        assert self.config is not None
        assert self.client is not None
        if not self.config.inline_comments or self.config.max_inline_comments <= 0:
            return 0
        if not change_request.patch_set_id or not change_request.base_patch_set_id:
            logger.warning("yunxiao reviewer cannot publish inline comments without patch set ids")
            return 0
        published = 0
        for finding in findings:
            body = f"[{finding.severity}] {finding.body}".strip()[:65000]
            try:
                if self.yx_llm is not None:
                    await asyncio.to_thread(
                        self.yx_llm.review_comment,
                        settings,
                        change_request.iid,
                        path=finding.path,
                        line=finding.line,
                        patchset=change_request.patch_set_id,
                        from_patchset=change_request.base_patch_set_id,
                        to_patchset=change_request.patch_set_id,
                        body=body,
                    )
                else:
                    await self.client.create_comment(
                        settings,
                        change_request.iid,
                        body,
                        comment_type="INLINE_COMMENT",
                        patch_set_id=change_request.patch_set_id,
                        file_path=finding.path,
                        line_number=finding.line,
                        from_patch_set_id=change_request.base_patch_set_id,
                        to_patch_set_id=change_request.patch_set_id,
                    )
            except (YunxiaoApiError, YunxiaoCliError, ValueError, OSError):
                logger.exception(
                    "yunxiao reviewer could not publish inline finding through yx-llm repo={} iid={} path={} line={}",
                    change_request.repo,
                    change_request.iid,
                    finding.path,
                    finding.line,
                )
                if self.yx_llm is not None:
                    try:
                        await self.client.create_comment(
                            settings,
                            change_request.iid,
                            body,
                            comment_type="INLINE_COMMENT",
                            patch_set_id=change_request.patch_set_id,
                            file_path=finding.path,
                            line_number=finding.line,
                            from_patch_set_id=change_request.base_patch_set_id,
                            to_patch_set_id=change_request.patch_set_id,
                        )
                    except (YunxiaoApiError, YunxiaoCliError, ValueError):
                        logger.exception("yunxiao reviewer could not publish inline finding through the API either")
                        continue
                else:
                    continue
            published += 1
        return published


def load_review_findings(
    worktree: Path | None,
    *,
    changed_paths: set[str],
    limit: int,
) -> list[ReviewFinding]:
    if worktree is None or limit <= 0:
        return []
    path = worktree / INLINE_FINDINGS_FILE
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("yunxiao reviewer ignored unreadable findings file path={}", path)
        return []
    items = raw.get("findings") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    findings: list[ReviewFinding] = []
    for item in items:
        try:
            finding = ReviewFinding.model_validate(item)
        except ValueError:
            logger.warning("yunxiao reviewer ignored invalid finding path={}", path)
            continue
        normalized = finding.path.strip()
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        normalized = normalized.removeprefix("b/")
        if normalized not in changed_paths:
            logger.info("yunxiao reviewer skipped finding outside the diff path={}", normalized)
            continue
        findings.append(finding.model_copy(update={"path": normalized}))
        if len(findings) >= limit:
            break
    return findings


plugin = YunxiaoReviewerPlugin()
