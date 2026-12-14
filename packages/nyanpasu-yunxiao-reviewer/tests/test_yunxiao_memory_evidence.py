from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from nyanpasu_yunxiao.models import ChangeRequest, ChangeRequestComment, ChangeRequestReviewer
from nyanpasu_yunxiao_reviewer.memory_evidence import fetch_review_feedback
from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig
from nyanpasu_yunxiao_reviewer.plugin import YunxiaoReviewerPlugin

if TYPE_CHECKING:
    from pathlib import Path


def make_review() -> ChangeRequest:
    return ChangeRequest(
        repo="org/proj/repo",
        repo_id=42,
        iid=7,
        title="feat: add support",
        web_url="https://codeup.aliyun.com/org/proj/repo/change/7",
        author="Author",
        updated_at="2026-12-01T00:00:00+00:00",
        reviewers=(
            ChangeRequestReviewer(
                user_id="alice-id",
                name="Alice",
                username="alice",
                state="active",
                has_reviewed=True,
                review_opinion="PASS",
                review_time="2026-12-01T01:00:00+00:00",
            ),
            ChangeRequestReviewer(
                user_id="bot-id",
                name="Nyanpasu",
                username="nyanpasu",
                state="active",
                has_reviewed=True,
                review_opinion="PASS",
                review_time="2026-12-01T01:00:00+00:00",
            ),
        ),
    )


def test_review_feedback_keeps_human_comments_and_verdicts() -> None:
    comments = (
        ChangeRequestComment(
            comment_id="c1",
            content="Please check the nil path.",
            author="Alice",
            author_id="alice-id",
            author_username="alice",
            comment_type="INLINE_COMMENT",
            file_path="src/app.py",
            created_at="2026-12-01T01:00:00+00:00",
        ),
        ChangeRequestComment(
            comment_id="c2",
            content="Agent reply",
            author="Nyanpasu",
            author_id="bot-id",
            author_username="nyanpasu",
            created_at="2026-12-01T02:00:00+00:00",
        ),
    )

    records = fetch_review_feedback(
        make_review(),
        comments,
        agent_login="nyanpasu",
        agent_user_id="bot-id",
    )

    assert [item["reference"] for item in records] == [
        "https://codeup.aliyun.com/org/proj/repo/change/7#comment-c1",
        "https://codeup.aliyun.com/org/proj/repo/change/7#reviewer-alice-id",
    ]
    assert records[0]["participation"]["actor"] == "Alice"
    assert records[0]["participation"]["role"] == "inline comment"
    assert not any("Nyanpasu" in item["title"] for item in records)


def test_memory_policy_has_reviewer_audiences(tmp_path: Path) -> None:
    plugin = YunxiaoReviewerPlugin()
    config = YunxiaoReviewerConfig(repos={"org/proj/repo": {"repo_id": 42, "local_path": tmp_path / "repo"}})
    runtime = SimpleNamespace(
        state_dir=tmp_path,
        integrations={"yunxiao": {"organization": "org-1"}},
    )

    policies = plugin.memory_policies(config, runtime)

    policy = policies["yunxiao_reviewer.review"]
    assert "yunxiao_reviewer.review" in policy.audiences
    assert "yunxiao_reviewer.codenip" in policy.audiences
    assert policy.evidence_provider is not None
