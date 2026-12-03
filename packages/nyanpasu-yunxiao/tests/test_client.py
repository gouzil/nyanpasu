from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from nyanpasu_yunxiao.client import CodeupClient
from nyanpasu_yunxiao.errors import YunxiaoApiError
from nyanpasu_yunxiao.models import ChangeRequest, YunxiaoIntegrationConfig, YunxiaoRepoSettings

if TYPE_CHECKING:
    from pathlib import Path


class FakeRunner:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.requests: list[tuple[str, str, Any, Any]] = []

    def api(self, method: str, path: str, *, params: Any = None, json_body: Any = None) -> Any:
        self.requests.append((method, path, params, json_body))
        return self.handler(method, path, params, json_body)


def make_client(handler: Any) -> CodeupClient:
    config = YunxiaoIntegrationConfig(endpoint="openapi-rdc.aliyuncs.com", organization="org-1")
    return CodeupClient(config, runner=FakeRunner(handler))


@pytest.mark.anyio
async def test_load_change_request_reads_patch_sets_and_changed_files(tmp_path: Path) -> None:
    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        if path.endswith("/changeRequests/7"):
            return {
                "localId": 7,
                "bizId": "biz-7",
                "title": "feat: add support",
                "status": "UNDER_REVIEW",
                "sourceBranch": "feat/yunxiao",
                "targetBranch": "main",
                "projectId": 42,
                "sourceProjectId": 42,
                "webUrl": "https://codeup.aliyun.com/org/proj/repo/change/7",
            }
        if path.endswith("/diffs/patches"):
            return [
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
            ]
        if path.endswith("/diffs/changeTree"):
            assert params == {"fromPatchSetId": "base-ps", "toPatchSetId": "head-ps"}
            return {
                "changedTreeItems": [
                    {
                        "newPath": "src/app.py",
                        "oldPath": "src/app.py",
                        "addLines": 4,
                        "delLines": 1,
                        "isBinary": False,
                    }
                ]
            }
        raise AssertionError(f"unexpected request: {method} {path}")

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    mr = await client.load_change_request(repo, 7)

    assert mr.head_sha == "head-sha"
    assert mr.base_sha == "base-sha"
    assert mr.base_patch_set_id == "base-ps"
    assert mr.changed_files[0].path == "src/app.py"
    assert mr.changed_files[0].additions == 4


@pytest.mark.anyio
async def test_create_comment_uses_global_comment_body(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        captured["method"] = method
        captured["path"] = path
        captured["body"] = body
        return {"id": "comment-1"}

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    response = await client.create_comment(repo, 7, "looks good", patch_set_id="head-ps")

    assert captured["method"] == "POST"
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
async def test_api_error_is_raised(tmp_path: Path) -> None:
    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        raise YunxiaoApiError(method, path, 404, "NotFound", "missing")

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    with pytest.raises(YunxiaoApiError) as excinfo:
        await client.get_change_request(repo, 7)

    assert excinfo.value.status == 404
    assert excinfo.value.code == "NotFound"


@pytest.mark.anyio
async def test_create_change_request_uses_codeup_body(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        captured["path"] = path
        captured["body"] = body
        return {"localId": 123, "iid": "123", "webUrl": "https://codeup.aliyun.com/org/proj/repo/change/123"}

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    mr = await client.create_change_request(
        repo,
        source_branch="feat/yunxiao",
        target_branch="main",
        title="feat: add support",
        description="body",
        draft=True,
    )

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


@pytest.mark.anyio
async def test_list_comments_merges_global_and_inline(tmp_path: Path) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        bodies.append(body)
        if body["commentType"] == "GLOBAL_COMMENT" and body["resolved"] is False:
            return [
                {
                    "comment_biz_id": "c1",
                    "content": "global",
                    "comment_type": "GLOBAL_COMMENT",
                    "comment_time": "2026-01-01T00:00:00Z",
                    "author": {"name": "alice"},
                    "resolved": False,
                }
            ]
        if body["commentType"] == "INLINE_COMMENT" and body["resolved"] is False:
            return [
                {
                    "comment_biz_id": "c2",
                    "content": "inline",
                    "comment_type": "INLINE_COMMENT",
                    "comment_time": "2026-01-02T00:00:00Z",
                    "filePath": "src/app.py",
                    "line_number": 7,
                    "author": {"name": "bob"},
                }
            ]
        return []

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    comments = await client.list_comments(repo, 7)

    assert [item.comment_id for item in comments] == ["c1", "c2"]
    assert comments[1].file_path == "src/app.py"
    assert {body["commentType"] for body in bodies} == {"GLOBAL_COMMENT", "INLINE_COMMENT"}


@pytest.mark.anyio
async def test_create_inline_comment_body(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        captured["body"] = body
        return {"comment_biz_id": "c1"}

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    await client.create_comment(
        repo,
        7,
        "fix this",
        comment_type="INLINE_COMMENT",
        patch_set_id="head-ps",
        file_path="src/app.py",
        line_number=7,
        from_patch_set_id="base-ps",
        to_patch_set_id="head-ps",
    )

    assert captured["body"] == {
        "comment_type": "INLINE_COMMENT",
        "content": "fix this",
        "draft": False,
        "resolved": False,
        "patchset_biz_id": "head-ps",
        "file_path": "src/app.py",
        "line_number": 7,
        "from_patchset_biz_id": "base-ps",
        "to_patchset_biz_id": "head-ps",
    }


@pytest.mark.anyio
async def test_flow_ci_snapshot_matches_merge_request(tmp_path: Path) -> None:
    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        if path.endswith("/pipelines/9/runs"):
            return [{"pipelineRunId": 41, "status": "FAIL", "startTime": 1}]
        if path.endswith("/pipelines/9/runs/41"):
            return {
                "pipelineId": 9,
                "pipelineRunId": 41,
                "status": "FAIL",
                "sources": [{"data": {"codeupMrLocalId": 7, "commitId": "head-sha", "branch": "feat/x"}}],
                "stages": [
                    {
                        "stageInfo": {
                            "jobs": [
                                {"id": 1, "name": "lint", "status": "SUCCESS"},
                                {"id": 2, "name": "test", "status": "FAIL"},
                            ]
                        }
                    }
                ],
            }
        if path.endswith("/runs/41/job/2/log"):
            return {"content": "boom"}
        raise AssertionError(f"unexpected request: {method} {path}")

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path, pipeline_ids=(9,))
    mr = ChangeRequest(repo="org/proj/repo", repo_id=42, iid=7, title="t", head_sha="head-sha", source_branch="feat/x")
    snapshot = await client.flow_ci_snapshot(repo, mr)

    assert snapshot is not None
    assert snapshot.status == "FAIL"
    assert [job.name for job in snapshot.failing_jobs] == ["test"]
    assert snapshot.logs[0].content == "boom"


@pytest.mark.anyio
async def test_review_change_request_body(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(method: str, path: str, params: Any, body: Any) -> Any:
        captured["path"] = path
        captured["body"] = body
        return {"result": True}

    client = make_client(handler)
    repo = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path)
    response = await client.review_change_request(repo, 7, opinion="NOT_PASS", comment="needs work")

    assert captured["path"] == "/oapi/v1/codeup/organizations/org-1/repositories/42/changeRequests/7/review"
    assert captured["body"] == {"reviewOpinion": "NOT_PASS", "reviewComment": "needs work"}
    assert response == {"result": True}
