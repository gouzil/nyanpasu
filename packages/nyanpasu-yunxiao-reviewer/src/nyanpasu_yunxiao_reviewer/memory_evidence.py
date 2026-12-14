from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nyanpasu_yunxiao.models import ChangeRequest, ChangeRequestComment, ChangeRequestReviewer

BOT_RE = re.compile(r"(?:^|[-_])bot(?:$|[-_])", re.IGNORECASE)


def _timestamp(value: str) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _automated(actor: str, actor_id: str, author: str, *, agent_login: str | None, agent_user_id: str | None) -> bool:
    if agent_user_id and actor_id and actor_id == agent_user_id:
        return True
    if agent_login and actor.casefold() == agent_login.casefold():
        return True
    if author and actor.casefold() == author.casefold():
        return True
    return bool(BOT_RE.search(actor))


def _feedback_record(
    *,
    title: str,
    reference: str,
    payload: dict[str, Any],
    participation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "kind": "yunxiao_feedback",
        "title": title,
        "origin": "yunxiao",
        "reference": reference,
        "blocks": [json.dumps(payload, ensure_ascii=False)],
    }
    if participation is not None:
        record["participation"] = participation
    return record


def _comment_url(change_request: ChangeRequest, comment: ChangeRequestComment) -> str:
    suffix = f"#comment-{comment.comment_id}"
    return (change_request.web_url or change_request.repo) + suffix


def _reviewer_url(change_request: ChangeRequest, reviewer: ChangeRequestReviewer) -> str:
    return (change_request.web_url or change_request.repo) + f"#reviewer-{reviewer.key}"


def fetch_review_feedback(
    change_request: ChangeRequest,
    comments: tuple[ChangeRequestComment, ...],
    *,
    agent_login: str | None,
    agent_user_id: str | None,
    cutoff: float | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for comment in comments:
        actor = comment.author or comment.author_username or comment.author_id
        if not actor or _automated(
            actor,
            comment.author_id,
            change_request.author,
            agent_login=agent_login,
            agent_user_id=agent_user_id,
        ):
            continue
        detail = comment.content.strip()
        if not detail:
            continue
        observed_at = comment.created_at or change_request.updated_at
        timestamp = _timestamp(observed_at)
        if cutoff is not None and (timestamp is None or timestamp > cutoff):
            continue
        url = _comment_url(change_request, comment)
        role = "inline comment" if comment.comment_type == "INLINE_COMMENT" else "comment"
        participation = {
            "repository": change_request.repo,
            "actor": actor,
            "role": role,
            "path": comment.file_path,
            "detail": detail[:4000],
            "observed_at": observed_at,
            "url": url,
        }
        records.append(
            _feedback_record(
                title=f"Codeup {role} by {actor}",
                reference=url,
                payload={
                    "author": actor,
                    "author_id": comment.author_id,
                    "created_at": observed_at,
                    "url": url,
                    "body": detail[:4000],
                    "path": comment.file_path,
                    "comment_type": comment.comment_type,
                    "resolved": comment.resolved,
                },
                participation=participation,
            )
        )
    for reviewer in change_request.reviewers:
        actor = reviewer.name or reviewer.username or reviewer.user_id
        if not actor or _automated(
            actor,
            reviewer.user_id,
            change_request.author,
            agent_login=agent_login,
            agent_user_id=agent_user_id,
        ):
            continue
        if not reviewer.has_reviewed and not reviewer.review_opinion:
            continue
        observed_at = reviewer.review_time or change_request.updated_at
        timestamp = _timestamp(observed_at)
        if cutoff is not None and (timestamp is None or timestamp > cutoff):
            continue
        url = _reviewer_url(change_request, reviewer)
        records.append(
            _feedback_record(
                title=f"Codeup review by {actor}",
                reference=url,
                payload={
                    "author": actor,
                    "author_id": reviewer.user_id,
                    "created_at": observed_at,
                    "url": url,
                    "state": reviewer.review_opinion,
                    "has_reviewed": reviewer.has_reviewed,
                    "state_of_reviewer": reviewer.state,
                },
            )
        )
    return sorted(records, key=lambda item: (item["reference"], item["title"]))
