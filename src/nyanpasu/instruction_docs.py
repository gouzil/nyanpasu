from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from nyanpasu.models import InstructionDocument


class InstructionDocumentSettings(BaseModel):
    """A trusted instruction document attached to an agent task."""

    model_config = ConfigDict(frozen=True)

    name: str | None = None
    path: Path | None = None
    content: str | None = None
    required: bool = True

    @field_validator("path", mode="before")
    @classmethod
    def _path(cls, value: Any) -> Path | None:
        if value is None or value == "":
            return None
        return Path(value).expanduser().resolve()

    @model_validator(mode="after")
    def _source_required(self) -> InstructionDocumentSettings:
        if self.path is None and not self.content:
            raise ValueError("instruction document requires either path or content")
        return self


def instruction_document_from_settings(setting: InstructionDocumentSettings) -> InstructionDocument | None:
    if setting.content is not None:
        return InstructionDocument(name=setting.name or "inline-instructions", content=setting.content, source=None)
    if setting.path is None:
        return None
    try:
        content = setting.path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if setting.required:
            raise
        logger.warning("instruction document skipped missing path={}", setting.path)
        return None
    return InstructionDocument(name=setting.name or setting.path.name, content=content, source=str(setting.path))


def instruction_documents(
    *groups: tuple[InstructionDocumentSettings, ...],
) -> tuple[InstructionDocument, ...]:
    docs: list[InstructionDocument] = []
    for settings in groups:
        for setting in settings:
            doc = instruction_document_from_settings(setting)
            if doc is not None:
                docs.append(doc)
    return tuple(docs)
