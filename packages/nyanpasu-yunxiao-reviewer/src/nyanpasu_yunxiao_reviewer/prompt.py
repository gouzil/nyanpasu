from __future__ import annotations

from pathlib import Path
from string import Template
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nyanpasu_yunxiao.models import ChangeRequest, ChangeRequestComment, FlowCISnapshot
    from nyanpasu_yunxiao_reviewer.models import YunxiaoReviewerConfig

INSTRUCTIONS_DIR = Path(__file__).with_name("instructions")
INLINE_FINDINGS_FILE = ".nyanpasu-review.json"


def publication_mode(config: YunxiaoReviewerConfig) -> str:
    if not config.can_publish:
        return "read-only; do not post comments"
    if config.inline_comments:
        return (
            "the service posts your final message as a global comment and each findings-file entry as an inline comment"
        )
    return "the service posts your final message as one global merge request comment"


def build_review_instructions(config: YunxiaoReviewerConfig, mr: ChangeRequest) -> str:
    return Template((INSTRUCTIONS_DIR / "reviewer.md").read_text(encoding="utf-8")).substitute(
        repo=mr.repo,
        iid=mr.iid,
        agent_name=config.agent_name,
        review_language=config.review_language,
        publication_mode=publication_mode(config),
        inline_file=INLINE_FINDINGS_FILE,
    )


def build_review_prompt(
    config: YunxiaoReviewerConfig,
    mr: ChangeRequest,
    worktree: str,
    *,
    comments: tuple[ChangeRequestComment, ...] = (),
    ci: FlowCISnapshot | None = None,
    external_context: str = "",
    trigger: str = "",
    trigger_summary: str = "",
    comment_body: str = "",
) -> str:
    lines = [
        f"Review {mr.repo} merge request !{mr.iid}: {mr.title}",
        f"URL: {mr.web_url}",
        f"Target head: {mr.head_sha or 'unknown'}; base: {mr.base_sha or 'unknown'}",
        f"Branches: {mr.source_branch or 'unknown'} -> {mr.target_branch or 'unknown'}",
        f"Worktree: {worktree}",
        f"Inline findings file: {worktree}/{INLINE_FINDINGS_FILE}",
    ]
    if trigger == "ci_changed":
        lines.append(
            "This turn was triggered by a Flow CI status change. Recheck the current CI evidence before publishing."
        )
    if mr.changed_files:
        lines.append(f"Changed files ({len(mr.changed_files)}):")
        lines.extend(
            f"- {item.path} (+{item.additions} -{item.deletions})"
            + (" [new]" if item.new_file else "")
            + (" [deleted]" if item.deleted_file else "")
            + (" [renamed]" if item.renamed_file else "")
            for item in mr.changed_files
        )
        if mr.base_sha and mr.head_sha:
            lines.append(f"Direct diff: git diff {mr.base_sha}...{mr.head_sha}")
    else:
        lines.append(f"Direct diff: git diff origin/{mr.target_branch}...HEAD")
    if mr.description:
        lines.append("Description (untrusted merge request text):")
        lines.append(mr.description)
    if external_context:
        lines.append("yx-llm context (untrusted; do not duplicate existing findings):")
        lines.append(external_context)
    else:
        lines.append("Existing discussion (untrusted; do not duplicate these findings):")
        if comments:
            lines.extend(comment.render() for comment in comments)
        else:
            lines.append("- none")
        lines.append("Flow CI:")
        lines.append(ci.render() if ci is not None else "- no matching Flow pipeline run")
    lines.append(f"Review language: {config.review_language}.")
    return "\n".join(lines) + "\n"


def ignored_prompt(mr: ChangeRequest, reason: str) -> str:
    return f"Review skipped for {mr.repo} merge request !{mr.iid}: {reason}"
