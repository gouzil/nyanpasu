from __future__ import annotations

from typing import TYPE_CHECKING

from nyanpasu.instruction_docs import instruction_documents

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nyanpasu.instruction_docs import InstructionDocumentSettings
    from nyanpasu.models import InstructionDocument
    from nyanpasu_yunxiao.models import YunxiaoRepoSettings


def instruction_documents_for_repo(
    *,
    repo: str,
    plugin_instruction_docs: tuple[InstructionDocumentSettings, ...],
    repo_settings: Mapping[str, YunxiaoRepoSettings],
) -> tuple[InstructionDocument, ...]:
    settings = list(plugin_instruction_docs)
    if repo_config := repo_settings.get(repo):
        settings.extend(repo_config.instruction_docs)
    return instruction_documents(tuple(settings))
