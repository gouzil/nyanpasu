from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

from nyanpasu_yunxiao.models import ChangeRequest, PatchSet, YunxiaoRepoSettings, as_str_tuple


def test_change_request_from_api_normalizes_codeup_fields() -> None:
    data = {
        "localId": 2597,
        "bizId": "biz-2597",
        "title": "fix: keep the daily report",
        "description": json.dumps({"htmlValue": "**body**", "jsonMLValue": []}),
        "status": "UNDER_REVIEW",
        "sourceBranch": "codex/fix",
        "targetBranch": "rdev",
        "sourceProjectId": 5460192,
        "projectId": 5460192,
        "webUrl": "https://codeup.aliyun.com/org/repo/change/2597",
        "author": {"name": "Reviewer"},
        "updateTime": "2026-12-02T17:31:11+08:00",
        "reviewers": [
            {
                "userId": "u1",
                "name": "Alice",
                "username": "alice",
                "state": "active",
                "hasReviewed": True,
                "reviewOpinionStatus": "PASS",
            }
        ],
    }

    mr = ChangeRequest.from_api("org/repo", data)

    assert mr.key == "org/repo#2597"
    assert mr.is_open
    assert mr.description == "**body**"
    assert mr.source_repo_id == 5460192
    assert mr.author == "Reviewer"
    assert mr.reviewers[0].user_id == "u1"
    assert mr.reviewers[0].name == "Alice"
    assert mr.reviewers[0].has_reviewed
    assert mr.reviewers[0].review_opinion == "PASS"
    assert not mr.draft


def test_change_request_marks_wip_and_merges_latest_patch_sets() -> None:
    mr = ChangeRequest.from_api("org/repo", {"localId": 1, "title": "WIP: thing", "state": "OPENED"})
    patch_sets = (
        PatchSet(commit_id="old", patch_set_id="p1", version_no=1, item_type="MERGE_SOURCE"),
        PatchSet(commit_id="new", patch_set_id="p2", version_no=2, item_type="MERGE_SOURCE"),
        PatchSet(commit_id="base", patch_set_id="p0", version_no=1, item_type="MERGE_TARGET"),
    )

    updated = mr.with_patch_sets(patch_sets)

    assert mr.draft
    assert updated.head_sha == "new"
    assert updated.base_sha == "base"
    assert updated.patch_set_id == "p2"
    assert updated.base_patch_set_id == "p0"


def test_repo_settings_fill_repo_key_and_memory_domain(tmp_path: Path) -> None:
    settings = YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path, base_branches="main,rdev")

    assert settings.base_branches == ("main", "rdev")
    assert settings.memory_access("org/proj/repo").write_domain == "shared:yunxiao:org/proj/repo"
    assert as_str_tuple(["main", "rdev"]) == ("main", "rdev")
