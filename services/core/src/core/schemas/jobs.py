from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from core.contracts.stages import PublicStage


JobStatus = Literal["queued", "running", "succeeded", "failed", "canceled"]


class JobStepDTO(BaseModel):
    """Per-step status/duration exposed to the frontend."""

    stage: PublicStage
    status: Literal["pending", "running", "succeeded", "failed", "skipped"] | str
    startedAtMs: int | None = None
    finishedAtMs: int | None = None
    durationMs: int | None = None
    timeoutS: float | None = None
    error: dict[str, Any] | None = None
    attempt: int = 0
    model: str | None = None
    videoUrl: str | None = None
    source: str | None = None


class JobDTO(BaseModel):
    jobId: str
    projectId: str
    type: str
    status: JobStatus | str
    stage: PublicStage
    progress: float | None
    error: dict[str, Any] | None
    createdAtMs: int | None = None
    startedAtMs: int | None = None
    finishedAtMs: int | None = None
    updatedAtMs: int
    steps: list[JobStepDTO] | None = None


class CreateJobRequest(BaseModel):
    sourceType: str | None = None
    sourceUrl: str
    title: str | None = None
    outputLanguage: str | None = None
    llmMode: Literal["backend", "external"] | None = None
    categoryId: str | None = None


class JobCreatedDTO(BaseModel):
    jobId: str
    projectId: str
    status: JobStatus | str
    createdAtMs: int


class ResumeProjectJobRequest(BaseModel):
    jobId: str | None = None


class RerunStepRequest(BaseModel):
    """Rerun a single pipeline step (public stage) and its downstream steps."""

    stage: PublicStage
