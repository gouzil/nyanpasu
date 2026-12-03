from __future__ import annotations

import hmac
from enum import StrEnum
from typing import Any

from pydantic import Field

from nyanpasu_yunxiao.models import ChangeRequest, YunxiaoModel, YunxiaoRepoSettings

MERGE_REQUEST_HEADER = "Merge Request Hook"


class YunxiaoWebhookError(ValueError):
    pass


class ReviewAction(StrEnum):
    REVIEW = "review"
    IGNORED = "ignored"


class ReviewEvent(YunxiaoModel):
    delivery_id: str
    source: str
    action: ReviewAction
    change_request: ChangeRequest | None = None
    reason: str = ""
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
) -> ReviewEvent:
    object_kind = str(payload.get("object_kind") or "")
    merge_request_header = (event_header or "").strip().lower() == MERGE_REQUEST_HEADER.lower()
    if not merge_request_header and object_kind != "merge_request":
        return ReviewEvent(
            delivery_id=delivery_id,
            source=event_header or object_kind or "unknown",
            action=ReviewAction.IGNORED,
            reason="only Codeup merge request events are review triggers",
            raw=payload,
        )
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
            action=ReviewAction.IGNORED,
            change_request=change_request,
            reason=f"merge request is not open for review ({action or change_request.state})",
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
        raw=payload,
    )


def repos_by_id(repos: dict[str, YunxiaoRepoSettings]) -> dict[int, YunxiaoRepoSettings]:
    return {settings.repo_id: settings for settings in repos.values()}


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
