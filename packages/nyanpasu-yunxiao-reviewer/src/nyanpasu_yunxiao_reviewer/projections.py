from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator


class YunxiaoReviewerModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class Projection(YunxiaoReviewerModel):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
    section: Literal["architecture", "cli", "env", "commands", "config", "api", "http", "formats", "ui"]
    paths: tuple[str, ...] = Field(min_length=1)
    # Interface projections can select the public declarations from a mixed extraction.
    entity_kinds: tuple[str, ...] = ()
    trust: bool = False

    @field_validator("entity_kinds")
    @classmethod
    def _interface_kinds(cls, kinds: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        if kinds and info.data.get("section") == "architecture":
            raise ValueError("entity_kinds applies only to user interface projections")
        return kinds


class ProjectionAssets(YunxiaoReviewerModel):
    model_config = ConfigDict(extra="forbid")
    branch: str = Field(min_length=1)


PYTHON_GRAPHS = {"python-imports": "Python 跨包依赖", "python-calls": "Python 跨模块调用与继承"}


class RepoProjections(YunxiaoReviewerModel):
    definitions: Path | None = None
    enabled: tuple[Projection, ...]
    assets: ProjectionAssets | None = None
    python_roots: tuple[str, ...] = Field(default=(".",), min_length=1)
    python_ignore: tuple[str, ...] = ()

    @field_validator("definitions")
    @classmethod
    def _absolute_directory(cls, path: Path | None) -> Path | None:
        if path is not None and not path.is_absolute():
            raise ValueError("definitions must be a trusted absolute directory outside PR worktrees")
        return path

    @field_validator("python_roots")
    @classmethod
    def _source_roots(cls, roots: tuple[str, ...]) -> tuple[str, ...]:
        if any(not root or Path(root).is_absolute() or ".." in Path(root).parts for root in roots):
            raise ValueError("python_roots must be repository-relative source directories")
        return tuple(Path(root).as_posix() for root in roots)

    @model_validator(mode="after")
    def _check_definitions(self):
        if self.definitions is None and any(item.id not in PYTHON_GRAPHS for item in self.enabled):
            raise ValueError("provide definitions for external projections")
        return self

    @field_validator("enabled")
    @classmethod
    def _unique_ids(cls, enabled: tuple[Projection, ...]) -> tuple[Projection, ...]:
        if len({projection.id for projection in enabled}) != len(enabled):
            raise ValueError("projection IDs must be unique")
        return enabled
