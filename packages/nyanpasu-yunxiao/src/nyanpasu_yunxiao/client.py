from __future__ import annotations

from typing import Any

import httpx

from nyanpasu_yunxiao.models import (
    ChangedFile,
    ChangeRequest,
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

    async def create_comment(
        self,
        repo: YunxiaoRepoSettings,
        iid: int,
        content: str,
        *,
        patch_set_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "comment_type": "GLOBAL_COMMENT",
            "content": content,
            "draft": False,
            "resolved": False,
        }
        if patch_set_id:
            body["patchset_biz_id"] = patch_set_id
        data = await self._request("POST", self._repo_path(repo, f"changeRequests/{iid}/comments"), json=body)
        return data if isinstance(data, dict) else {}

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


def _object(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        value = data.get("object")
        if isinstance(value, dict):
            return value
        return data
    return {}


def _repo_key(repo: YunxiaoRepoSettings) -> str:
    return repo.repo or str(repo.repo_id)
