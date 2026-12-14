from __future__ import annotations

import hmac
import re
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import Field

from nyanpasu_yunxiao.models import ChangeRequest, YunxiaoModel, YunxiaoRepoSettings

if TYPE_CHECKING:
    from collections.abc import Mapping

MERGE_REQUEST_HEADER = "Merge Request Hook"
NOTE_HEADER = "Note Hook"
MENTION_RE = re.compile(r"(?<![\w-])@([A-Za-z0-9_.:@-]+)")
REVIEW_COMMAND_RE = re.compile(r"(?<![\w/])/review(?![\w/-])", flags=re.IGNORECASE)
MENTION_LOGIN_RE = re.compile(r'data-login=\\?"([^"\\]+)\\?"')
MENTION_NAME_RE = re.compile(r'data-name=\\?"([^"\\]+)\\?"')
JSON_LOGIN_RE = re.compile(r'"login"\s*:\s*"([^"]+)"')
JSON_NAME_RE = re.compile(r'"name"\s*:\s*"([^"]+)"')


class YunxiaoWebhookError(ValueError):
    pass


class ReviewAction(StrEnum):
    REVIEW = "review"
    CLEANUP = "cleanup"
    IGNORED = "ignored"


class ReviewEvent(YunxiaoModel):
    delivery_id: str
    source: str
    action: ReviewAction
    change_request: ChangeRequest | None = None
    reason: str = ""
    trigger: str = ""
    trigger_summary: str = ""
    actor: str = ""
    comment_id: str = ""
    comment_body: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


def verify_webhook_token(*, header_token: str | None, query_token: str | None, secret: str | None) -> None:
    if not secret:
        return
    provided = header_token or query_token
    if not provided or not hmac.compare_digest(provided, secret):
        raise YunxiaoWebhookError("invalid Yunxiao webhook token")


def parse_codeup_event(
    event_header: str | None,
    delivery_id: str,
    payload: dict[str, Any],
    *,
    repos_by_id: dict[int, YunxiaoRepoSettings],
    agent_login: str | None = None,
    agent_user_id: str | None = None,
) -> ReviewEvent:
    object_kind = str(payload.get("object_kind") or "")
    header = (event_header or "").strip().lower()
    if header == NOTE_HEADER.lower() or object_kind == "note":
        return _parse_note(
            delivery_id,
            payload,
            repos_by_id=repos_by_id,
            agent_login=agent_login,
            agent_user_id=agent_user_id,
        )
    merge_request_header = header == MERGE_REQUEST_HEADER.lower()
    if not merge_request_header and object_kind != "merge_request":
        return ReviewEvent(
            delivery_id=delivery_id,
            source=event_header or object_kind or "unknown",
            action=ReviewAction.IGNORED,
            reason="only Codeup merge request and note events are review triggers",
            raw=payload,
        )
    return _parse_merge_request(delivery_id, payload, repos_by_id=repos_by_id)


def comment_trigger(
    text: str,
    *,
    agent_login: str | None,
    agent_user_id: str | None,
) -> tuple[str, str] | None:
    """Return (trigger kind, summary) when a comment mentions the agent or requests review."""
    identities = {value.casefold() for value in (agent_login, agent_user_id) if value}
    if identities:
        for match in MENTION_LOGIN_RE.findall(text):
            if match.casefold() in identities:
                return "mention", f"Comment mentioned `{match}`."
        for match in MENTION_NAME_RE.findall(text):
            if match.casefold() in identities:
                return "mention", f"Comment mentioned `{match}`."
        for match in JSON_LOGIN_RE.findall(text):
            if match.casefold() in identities:
                return "mention", f"Comment mentioned `{match}`."
        for match in JSON_NAME_RE.findall(text):
            if match.casefold() in identities:
                return "mention", f"Comment mentioned `{match}`."
        for match in MENTION_RE.findall(text):
            if match.casefold() in identities:
                return "mention", f"Comment mentioned `@{match}`."
    if REVIEW_COMMAND_RE.search(text):
        return "review_command", "Comment requested review with `/review`."
    return None


def comment_is_from_agent(
    *,
    author_id: str | None,
    author_login: str | None,
    agent_user_id: str | None,
    agent_login: str | None,
) -> bool:
    if agent_user_id and author_id and str(author_id) == str(agent_user_id):
        return True
    if agent_login and author_login and author_login.casefold() == agent_login.casefold():
        return True
    return False


def _parse_merge_request(
    delivery_id: str,
    payload: dict[str, Any],
    *,
    repos_by_id: dict[int, YunxiaoRepoSettings],
) -> ReviewEvent:
    attributes = payload.get("object_attributes")
    if not isinstance(attributes, dict):
        return ReviewEvent(
            delivery_id=delivery_id,
            source=MERGE_REQUEST_HEADER,
            action=ReviewAction.IGNORED,
            reason="merge request event has no object_attributes",
            raw=payload,
        )
    repo_id = _int(attributes.get("target_project_id"))
    settings = repos_by_id.get(repo_id)
    if settings is None:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=MERGE_REQUEST_HEADER,
            action=ReviewAction.IGNORED,
            reason=f"repository {repo_id} is not configured",
            raw=payload,
        )
    change_request = ChangeRequest.from_api(settings.repo, attributes)
    action = str(attributes.get("action") or "").lower()
    if action in {"merge", "close"} or not change_request.is_open:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=MERGE_REQUEST_HEADER,
            action=ReviewAction.CLEANUP,
            change_request=change_request,
            trigger="cleanup",
            trigger_summary="Merge request was closed or merged.",
            raw=payload,
        )
    if change_request.draft:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=MERGE_REQUEST_HEADER,
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason="merge request is a draft",
            raw=payload,
        )
    if not change_request.targets_any(settings.base_branches):
        return ReviewEvent(
            delivery_id=delivery_id,
            source=MERGE_REQUEST_HEADER,
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason=f"target branch {change_request.target_branch} is not configured for review",
            raw=payload,
        )
    return ReviewEvent(
        delivery_id=delivery_id,
        source=MERGE_REQUEST_HEADER,
        action=ReviewAction.REVIEW,
        change_request=change_request,
        trigger="merge_request",
        trigger_summary="Merge request event.",
        raw=payload,
    )


def _parse_note(
    delivery_id: str,
    payload: dict[str, Any],
    *,
    repos_by_id: dict[int, YunxiaoRepoSettings],
    agent_login: str | None,
    agent_user_id: str | None,
) -> ReviewEvent:
    attributes = payload.get("object_attributes")
    if not isinstance(attributes, dict):
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            reason="note event has no object_attributes",
            raw=payload,
        )
    if str(attributes.get("noteable_type") or "").casefold() not in {"mergerequest", "merge_request"}:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            reason="note event is not a merge request comment",
            raw=payload,
        )
    merge_request = payload.get("merge_request")
    if not isinstance(merge_request, dict):
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            reason="note event has no merge request context",
            raw=payload,
        )
    repo_id = _int(
        merge_request.get("target_project_id") or merge_request.get("project_id") or payload.get("project_id")
    )
    settings = repos_by_id.get(repo_id)
    if settings is None:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            reason=f"repository {repo_id} is not configured",
            raw=payload,
        )
    change_request = ChangeRequest.from_api(settings.repo, merge_request)
    if not change_request.is_open or change_request.draft:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason="merge request is not open for review",
            raw=payload,
        )
    if not change_request.targets_any(settings.base_branches):
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason=f"target branch {change_request.target_branch} is not configured for review",
            raw=payload,
        )
    user = _dict(payload.get("user"))
    author_id = str(user.get("id") or user.get("userId") or attributes.get("author_id") or "")
    author_login = str(user.get("username") or user.get("name") or "")
    if comment_is_from_agent(
        author_id=author_id,
        author_login=author_login,
        agent_user_id=agent_user_id,
        agent_login=agent_login,
    ):
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason="comment was authored by the configured agent",
            raw=payload,
        )
    body = str(attributes.get("note") or "")
    trigger = comment_trigger(body, agent_login=agent_login, agent_user_id=agent_user_id)
    if trigger is None:
        return ReviewEvent(
            delivery_id=delivery_id,
            source=NOTE_HEADER,
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason="comment does not mention the agent or request review",
            raw=payload,
        )
    kind, summary = trigger
    return ReviewEvent(
        delivery_id=delivery_id,
        source=NOTE_HEADER,
        action=ReviewAction.REVIEW,
        change_request=change_request,
        trigger=kind,
        trigger_summary=summary,
        actor=str(user.get("name") or author_login),
        comment_id=str(attributes.get("id") or ""),
        comment_body=body,
        raw=payload,
    )


def repos_by_id(repos: Mapping[str, YunxiaoRepoSettings]) -> dict[int, YunxiaoRepoSettings]:
    return {settings.repo_id: settings for settings in repos.values()}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
