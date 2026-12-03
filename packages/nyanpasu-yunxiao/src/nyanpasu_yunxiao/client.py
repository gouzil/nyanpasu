from __future__ import annotations

from typing import Any

import httpx

from nyanpasu_yunxiao.models import (
    ChangedFile,
    ChangeRequest,
    ChangeRequestComment,
    FlowCISnapshot,
    FlowJobLog,
    FlowPipeline,
    FlowRun,
    FlowRunRef,
    PatchSet,
    YunxiaoIntegrationConfig,
    YunxiaoRepoSettings,
)

PAGE_SIZE = 100
MAX_PAGES = 20


class YunxiaoApiError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, code: str, message: str) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.code = code
        self.message = message
        super().__init__(f"{method} {path} failed with {status} {code}: {message}")


class CodeupClient:
    """Small async client for the Yunxiao Codeup merge request OpenAPI."""

    def __init__(
        self,
        config: YunxiaoIntegrationConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30,
    ) -> None:
        self.config = config
        self._client = httpx.AsyncClient(
            base_url=config.api_base,
            headers=config.headers(),
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_change_request(self, repo: YunxiaoRepoSettings, iid: int) -> ChangeRequest:
        data = await self._request("GET", self._repo_path(repo, f"changeRequests/{iid}"))
        return ChangeRequest.from_api(_repo_key(repo), _object(data))

    async def list_open_change_requests(self, repo: YunxiaoRepoSettings) -> list[ChangeRequest]:
        path = f"/oapi/v1/codeup/organizations/{self.config.organization}/changeRequests"
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            data = await self._request(
                "GET",
                path,
                params={"projectIds": repo.repo_id, "state": "opened", "perPage": PAGE_SIZE, "page": page},
            )
            batch = data if isinstance(data, list) else []
            items.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < PAGE_SIZE:
                break
        return [ChangeRequest.from_api(_repo_key(repo), item) for item in items]

    async def list_patch_sets(self, repo: YunxiaoRepoSettings, iid: int) -> tuple[PatchSet, ...]:
        data = await self._request("GET", self._repo_path(repo, f"changeRequests/{iid}/diffs/patches"))
        return tuple(PatchSet.from_api(item) for item in data if isinstance(item, dict))

    async def list_changed_files(
        self, repo: YunxiaoRepoSettings, iid: int, *, from_patch_set: str, to_patch_set: str
    ) -> tuple[ChangedFile, ...]:
        data = await self._request(
            "GET",
            self._repo_path(repo, f"changeRequests/{iid}/diffs/changeTree"),
            params={"fromPatchSetId": from_patch_set, "toPatchSetId": to_patch_set},
        )
        tree = data.get("changedTreeItems") if isinstance(data, dict) else None
        return tuple(ChangedFile.from_api(item) for item in tree or [] if isinstance(item, dict))

    async def load_change_request(self, repo: YunxiaoRepoSettings, iid: int) -> ChangeRequest:
        change_request = await self.get_change_request(repo, iid)
        patch_sets = await self.list_patch_sets(repo, iid)
        change_request = change_request.with_patch_sets(patch_sets)
        if change_request.base_sha and change_request.patch_set_id:
            base_patch_set = next(
                (
                    item.patch_set_id
                    for item in patch_sets
                    if item.item_type == "MERGE_TARGET" and item.commit_id == change_request.base_sha
                ),
                "",
            )
            if base_patch_set:
                files = await self.list_changed_files(
                    repo,
                    iid,
                    from_patch_set=base_patch_set,
                    to_patch_set=change_request.patch_set_id,
                )
                change_request = change_request.model_copy(update={"changed_files": files})
        return change_request

    async def create_change_request(
        self,
        repo: YunxiaoRepoSettings,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str = "",
        draft: bool = False,
    ) -> ChangeRequest:
        body = {
            "description": description,
            "draft": draft,
            "sourceBranch": source_branch,
            "sourceProjectId": repo.repo_id,
            "targetBranch": target_branch,
            "targetProjectId": repo.repo_id,
            "title": title,
            "triggerAIReviewRun": False,
        }
        data = await self._request("POST", self._repo_path(repo, "changeRequests"), json=body)
        return ChangeRequest.from_api(_repo_key(repo), _object(data))

    async def list_comments(
        self,
        repo: YunxiaoRepoSettings,
        iid: int,
        *,
        comment_type: str | None = None,
        state: str = "OPENED",
        resolved: bool | None = None,
        patch_set_ids: tuple[str, ...] = (),
        file_path: str | None = None,
    ) -> tuple[ChangeRequestComment, ...]:
        types = (comment_type,) if comment_type else ("GLOBAL_COMMENT", "INLINE_COMMENT")
        resolved_values = (resolved,) if resolved is not None else (False, True)
        comments: dict[str, ChangeRequestComment] = {}
        for item_type in types:
            for item_resolved in resolved_values:
                body: dict[str, Any] = {
                    "patchSetBizIds": list(patch_set_ids),
                    "commentType": item_type,
                    "state": state,
                    "resolved": item_resolved,
                }
                if file_path:
                    body["filePath"] = file_path
                data = await self._request(
                    "POST", self._repo_path(repo, f"changeRequests/{iid}/comments/list"), json=body
                )
                for item in data if isinstance(data, list) else []:
                    if not isinstance(item, dict):
                        continue
                    comment = ChangeRequestComment.from_api(item)
                    key = comment.comment_id or f"{comment.author}:{comment.created_at}:{comment.content[:80]}"
                    comments[key] = comment
        return tuple(sorted(comments.values(), key=lambda item: item.created_at))

    async def create_comment(
        self,
        repo: YunxiaoRepoSettings,
        iid: int,
        content: str,
        *,
        comment_type: str = "GLOBAL_COMMENT",
        patch_set_id: str = "",
        file_path: str | None = None,
        line_number: int | None = None,
        from_patch_set_id: str | None = None,
        to_patch_set_id: str | None = None,
        parent_comment_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "comment_type": comment_type,
            "content": content,
            "draft": False,
            "resolved": False,
        }
        if patch_set_id:
            body["patchset_biz_id"] = patch_set_id
        if comment_type == "INLINE_COMMENT":
            if not file_path or not line_number or not from_patch_set_id or not to_patch_set_id:
                raise ValueError(
                    "inline comments require file_path, line_number, from_patch_set_id, and to_patch_set_id"
                )
            body.update(
                {
                    "file_path": file_path,
                    "line_number": line_number,
                    "from_patchset_biz_id": from_patch_set_id,
                    "to_patchset_biz_id": to_patch_set_id,
                }
            )
        if parent_comment_id:
            body["parent_comment_biz_id"] = parent_comment_id
        data = await self._request("POST", self._repo_path(repo, f"changeRequests/{iid}/comments"), json=body)
        return data if isinstance(data, dict) else {}

    async def list_pipelines(self, *, name: str | None = None) -> tuple[FlowPipeline, ...]:
        params: dict[str, Any] = {"perPage": 100}
        if name:
            params["pipelineName"] = name
        data = await self._request(
            "GET", f"/oapi/v1/flow/organizations/{self.config.organization}/pipelines", params=params
        )
        return (
            tuple(FlowPipeline.from_api(item) for item in data if isinstance(item, dict))
            if isinstance(data, list)
            else ()
        )

    async def list_pipeline_runs(self, pipeline_id: int, *, per_page: int = 20) -> tuple[FlowRunRef, ...]:
        data = await self._request(
            "GET",
            f"/oapi/v1/flow/organizations/{self.config.organization}/pipelines/{pipeline_id}/runs",
            params={"perPage": per_page},
        )
        return (
            tuple(FlowRunRef.from_api(item) for item in data if isinstance(item, dict))
            if isinstance(data, list)
            else ()
        )

    async def get_pipeline_run(self, pipeline_id: int, run_id: int) -> FlowRun:
        data = await self._request(
            "GET",
            f"/oapi/v1/flow/organizations/{self.config.organization}/pipelines/{pipeline_id}/runs/{run_id}",
        )
        return FlowRun.from_api(pipeline_id, _object(data))

    async def get_job_log(self, pipeline_id: int, run_id: int, job_id: int) -> str:
        data = await self._request(
            "GET",
            f"/oapi/v1/flow/organizations/{self.config.organization}/pipelines/{pipeline_id}/runs/{run_id}/job/{job_id}/log",
        )
        return str(data.get("content") or "") if isinstance(data, dict) else ""

    async def find_change_request_run(
        self, repo: YunxiaoRepoSettings, mr: ChangeRequest, *, max_runs: int = 10
    ) -> FlowRun | None:
        for pipeline_id in repo.pipeline_ids:
            runs = await self.list_pipeline_runs(pipeline_id, per_page=min(max_runs, 30))
            for ref in runs:
                if not ref.run_id:
                    continue
                run = await self.get_pipeline_run(pipeline_id, ref.run_id)
                if mr.iid in run.mr_iids or any(_commit_matches(mr.head_sha, item) for item in run.commit_ids):
                    return run
        return None

    async def flow_ci_snapshot(
        self,
        repo: YunxiaoRepoSettings,
        mr: ChangeRequest,
        *,
        max_runs: int = 10,
        log_jobs: int = 3,
        log_chars: int = 4000,
    ) -> FlowCISnapshot | None:
        if not repo.pipeline_ids:
            return None
        run = await self.find_change_request_run(repo, mr, max_runs=max_runs)
        if run is None:
            return None
        logs: list[FlowJobLog] = []
        for job in run.failing_jobs[:log_jobs]:
            content = await self.get_job_log(run.pipeline_id, run.run_id, job.job_id)
            if len(content) > log_chars:
                content = content[-log_chars:]
            logs.append(FlowJobLog(job_id=job.job_id, name=job.name, content=content))
        return FlowCISnapshot(
            pipeline_id=run.pipeline_id,
            run_id=run.run_id,
            status=run.status,
            failing_jobs=run.failing_jobs,
            logs=tuple(logs),
        )

    def _repo_path(self, repo: YunxiaoRepoSettings, suffix: str) -> str:
        return f"/oapi/v1/codeup/organizations/{self.config.organization}/repositories/{repo.repo_id}/{suffix}"

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._client.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise _api_error(method, path, response)
        if not response.content:
            return None
        return response.json()


def _api_error(method: str, path: str, response: httpx.Response) -> YunxiaoApiError:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = str(payload.get("errorCode") or payload.get("code") or "")
    message = str(payload.get("errorMessage") or payload.get("message") or response.text[:500])
    return YunxiaoApiError(method, path, response.status_code, code, message)


def _commit_matches(head_sha: str, candidate: str) -> bool:
    if not head_sha or not candidate:
        return False
    return head_sha.startswith(candidate) or candidate.startswith(head_sha)


def _object(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        value = data.get("object")
        if isinstance(value, dict):
            return value
        return data
    return {}


def _repo_key(repo: YunxiaoRepoSettings) -> str:
    return repo.repo or str(repo.repo_id)
