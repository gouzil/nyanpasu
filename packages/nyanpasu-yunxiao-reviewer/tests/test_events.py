from __future__ import annotations

import pytest

from nyanpasu_yunxiao.models import YunxiaoRepoSettings
from nyanpasu_yunxiao_reviewer.events import (
    ReviewAction,
    YunxiaoWebhookError,
    parse_codeup_event,
    repos_by_id,
    verify_webhook_token,
)


def repo(tmp_path) -> YunxiaoRepoSettings:
    return YunxiaoRepoSettings(repo="org/proj/repo", repo_id=42, local_path=tmp_path, base_branches=("main",))


def merge_request_payload(**overrides) -> dict:
    attributes = {
        "iid": 7,
        "title": "feat: add yunxiao support",
        "description": "",
        "state": "opened",
        "action": "open",
        "source_branch": "feat/yunxiao",
        "target_branch": "main",
        "source_project_id": 42,
        "target_project_id": 42,
        "url": "https://codeup.aliyun.com/org/proj/repo/change/7",
        "last_commit": {"id": "head-sha"},
        "work_in_progress": False,
    }
    attributes.update(overrides)
    return {"object_kind": "merge_request", "object_attributes": attributes}


def test_merge_request_event_is_reviewable(tmp_path) -> None:
    event = parse_codeup_event(
        "Merge Request Hook",
        "delivery-1",
        merge_request_payload(),
        repos_by_id=repos_by_id({"org/proj/repo": repo(tmp_path)}),
    )

    assert event.action is ReviewAction.REVIEW
    assert event.change_request is not None
    assert event.change_request.key == "org/proj/repo#7"
    assert event.change_request.head_sha == "head-sha"


def test_unconfigured_repository_and_draft_are_ignored(tmp_path) -> None:
    configured = repos_by_id({"org/proj/repo": repo(tmp_path)})

    unconfigured = parse_codeup_event(
        "Merge Request Hook", "d1", merge_request_payload(target_project_id=99), repos_by_id=configured
    )
    draft = parse_codeup_event(
        "Merge Request Hook", "d2", merge_request_payload(work_in_progress=True), repos_by_id=configured
    )

    assert unconfigured.action is ReviewAction.IGNORED
    assert "not configured" in unconfigured.reason
    assert draft.action is ReviewAction.IGNORED
    assert "draft" in draft.reason


def test_note_and_push_events_are_ignored(tmp_path) -> None:
    event = parse_codeup_event(
        "Note Hook", "d1", {"object_kind": "note"}, repos_by_id=repos_by_id({"org/proj/repo": repo(tmp_path)})
    )

    assert event.action is ReviewAction.IGNORED


def test_webhook_token_is_checked_when_configured() -> None:
    verify_webhook_token(header_token=None, query_token=None, secret=None)
    verify_webhook_token(header_token="secret", query_token=None, secret="secret")
    verify_webhook_token(header_token=None, query_token="secret", secret="secret")

    with pytest.raises(YunxiaoWebhookError):
        verify_webhook_token(header_token=None, query_token=None, secret="secret")
    with pytest.raises(YunxiaoWebhookError):
        verify_webhook_token(header_token="wrong", query_token=None, secret="secret")


def note_payload(note: str, *, author_id: str = "user-1", author_name: str = "alice") -> dict:
    return {
        "object_kind": "note",
        "user": {"id": author_id, "name": author_name, "username": author_name},
        "project_id": 42,
        "object_attributes": {
            "id": 99,
            "note": note,
            "noteable_type": "MergeRequest",
            "author_id": author_id,
        },
        "merge_request": {
            "iid": 7,
            "title": "feat: add yunxiao support",
            "state": "opened",
            "source_branch": "feat/yunxiao",
            "target_branch": "main",
            "source_project_id": 42,
            "target_project_id": 42,
            "url": "https://codeup.aliyun.com/org/proj/repo/change/7",
        },
    }


def test_note_mention_triggers_review(tmp_path) -> None:
    event = parse_codeup_event(
        "Note Hook",
        "d1",
        note_payload('<span data-type="mention" data-login="bot-id">@nyanpasu</span> 看一下'),
        repos_by_id=repos_by_id({"org/proj/repo": repo(tmp_path)}),
        agent_login="nyanpasu",
        agent_user_id="bot-id",
    )

    assert event.action is ReviewAction.REVIEW
    assert event.trigger == "mention"
    assert event.comment_id == "99"
    assert event.change_request is not None and event.change_request.iid == 7


def test_note_review_command_and_self_comment(tmp_path) -> None:
    configured = repos_by_id({"org/proj/repo": repo(tmp_path)})
    command = parse_codeup_event(
        "Note Hook",
        "d2",
        note_payload("please /review"),
        repos_by_id=configured,
        agent_login="nyanpasu",
        agent_user_id="bot-id",
    )
    self_comment = parse_codeup_event(
        "Note Hook",
        "d3",
        note_payload("@nyanpasu ping", author_id="bot-id", author_name="nyanpasu"),
        repos_by_id=configured,
        agent_login="nyanpasu",
        agent_user_id="bot-id",
    )

    assert command.action is ReviewAction.REVIEW
    assert command.trigger == "review_command"
    assert self_comment.action is ReviewAction.IGNORED
    assert "authored by the configured agent" in self_comment.reason


def test_closed_merge_request_is_cleanup(tmp_path) -> None:
    event = parse_codeup_event(
        "Merge Request Hook",
        "closed-1",
        merge_request_payload(state="closed", action="close"),
        repos_by_id=repos_by_id({"org/proj/repo": repo(tmp_path)}),
    )

    assert event.action is ReviewAction.CLEANUP
    assert event.change_request is not None
    assert event.change_request.iid == 7
    assert event.trigger == "cleanup"
