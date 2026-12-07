from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .util import now


class Result(BaseModel):
    model_config = ConfigDict(extra="allow")
    schema_version: str = "1.0"
    fetched_at: str = Field(default_factory=now)
    from_cache: bool = False
    outcome: Literal["ok", "partial", "error"] = "ok"
    warnings: list[str] = Field(default_factory=list)
    error: dict[str, Any] | None = None


class WorkIdentity(BaseModel):
    course_id: int
    cmid: int
    instance_id: int | None = None
    modname: str
    title: str
    section_id: int
    section_title: str
    number: str | None = None
    kind: Literal["lab", "practical", "other", "uncertain"]
    classification_reason: str


class LocalState(BaseModel):
    status: Literal["not_started", "in_progress", "blocked", "completed"] = "not_started"
    state_revision: int = 0
    reviewed_source_revision: str | None = None
    source_changed: bool = False
    summary: str = ""
    missing_inputs: list[str] = Field(default_factory=list)
    evidence_paths: list[str] = Field(default_factory=list)
