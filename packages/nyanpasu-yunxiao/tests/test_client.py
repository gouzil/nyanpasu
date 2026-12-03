from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

import httpx
import pytest

from nyanpasu_yunxiao.client import CodeupClient, YunxiaoApiError
from nyanpasu_yunxiao.models import YunxiaoIntegrationConfig, YunxiaoRepoSettings


def make_client(handler: Any) -> CodeupClient:
    config = YunxiaoIntegrationConfig(
        endpoint="openapi-rdc.aliyuncs.com",
        organization="org-1",
        token="pt-test",
    )
    return CodeupClient(config, transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_load_change_request_reads_patch_sets_and_changed_files(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/changeRequests/7"):
            return httpx.Response(
                200,
                json={
                    "localId": 7,
                    "bizId": "biz-7",
                    "title": "feat: add support",
                    "status": "UNDER_REVIEW",
                    "sourceBranch": "feat/yunxiao",
                    "targetBranch": "main",
                    "projectId": 42,
                    "sourceProjectId": 42,
                    "webUrl": "https://codeup.aliyun.com/org/proj/repo/change/7",
                },
            )
        if path.endswith("/diffs/patches"):
            return httpx.Response(
                200,
                json=[
                    {
                        "commitId": "base-sha",
                        "patchSetBizId": "base-ps",
                        "versionNo": 1,
                        "relatedMergeItemType": "MERGE_TARGET",
                    },
                    {
                        "commitId": "head-sha",
                        "patchSetBizId": "head-ps",
                        "versionNo": 2,
                        "relatedMergeItemType": "MERGE_SOURCE",
                    },
                ],
            )
        if path.endswith("/diffs/changeTree"):
            assert request.url.params["fromPatchSetId"] == "base-ps"
            assert request.url.params["toPatchSetId"] == "head-ps"
            return httpx.Response(
                200,
                json={
                    "changedTreeItems": [
                        {
                            "newPath": "src/app.py",
                            "oldPath": "src/app.py",
                            "addLines": 4,
                            "delLines": 1,
                            "isBinary": False,
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    try:
        mr = await client.load_change_request(repo, 7)
    finally:
        await client.aclose()

    assert requests[0].headers["x-yunxiao-token"] == "pt-test"
    assert mr.head_sha == "head-sha"
    assert mr.base_sha == "base-sha"
    assert mr.changed_files[0].path == "src/app.py"
    assert mr.changed_files[0].additions == 4


@pytest.mark.anyio
async def test_create_comment_uses_global_comment_body(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "comment-1"})

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    try:
        response = await client.create_comment(repo, 7, "looks good", patch_set_id="head-ps")
    finally:
        await client.aclose()

    assert captured["path"] == "/oapi/v1/codeup/organizations/org-1/repositories/42/changeRequests/7/comments"
    assert captured["body"] == {
        "comment_type": "GLOBAL_COMMENT",
        "content": "looks good",
        "draft": False,
        "resolved": False,
        "patchset_biz_id": "head-ps",
    }
    assert response == {"id": "comment-1"}


@pytest.mark.anyio
async def test_api_error_exposes_status_and_code(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"errorCode": "NotFound", "errorMessage": "missing"})

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    try:
        with pytest.raises(YunxiaoApiError) as excinfo:
            await client.get_change_request(repo, 7)
    finally:
        await client.aclose()

    assert excinfo.value.status == 404
    assert excinfo.value.code == "NotFound"


@pytest.mark.anyio
async def test_create_change_request_uses_codeup_body(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"localId": 123, "iid": "123", "webUrl": "https://codeup.aliyun.com/org/proj/repo/change/123"},
        )

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    try:
        mr = await client.create_change_request(
            repo,
            source_branch="feat/yunxiao",
            target_branch="main",
            title="feat: add support",
            description="body",
            draft=True,
        )
    finally:
        await client.aclose()

    assert captured["path"] == "/oapi/v1/codeup/organizations/org-1/repositories/42/changeRequests"
    assert captured["body"] == {
        "description": "body",
        "draft": True,
        "sourceBranch": "feat/yunxiao",
        "sourceProjectId": 42,
        "targetBranch": "main",
        "targetProjectId": 42,
        "title": "feat: add support",
        "triggerAIReviewRun": False,
    }
    assert mr.iid == 123
    assert mr.web_url.endswith("/change/123")
