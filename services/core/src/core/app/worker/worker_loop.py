from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from core.app.sse.event_bus import GLOBAL_JOB_EVENT_BUS
from core.app.logs.job_logs import append_job_log
from core.app.logs.pipeline_timings import append_pipeline_timing, time_pipeline_step
from core.app.pipeline.analyze_provider import AnalyzeError
from core.app.pipeline.keyframes import extract_keyframes_at_times, map_keyframes_error
from core.app.pipeline.chunk_summaries import ensure_chunk_summaries, estimate_duration_ms, should_use_long_video_path
from core.app.pipeline.llm_plan import backfill_highlight_timestamps, generate_plan, validate_plan
from core.app.pipeline.llm_usage_context import clear_llm_usage_context, set_llm_usage_context
from core.app.pipeline.keyframe_verify import (
    VerifyPassState,
    drop_retried_highlights_missing_asset,
    get_verify_budget,
    get_verify_mode,
    verify_keyframes_after_retry,
    verify_keyframes_initial,
)
from core.app.pipeline.transcribe_real import download_project_media, map_transcribe_error, run_real_transcribe
from core.asr.runtime import asr_runtime_for_jobs
from core.contracts.error_codes import ErrorCode
from core.contracts.stages import DEFAULT_STEP_TIMEOUTS_S, PUBLIC_STAGES_ORDER
from core.app.pipeline.analysis_style import normalize_style
from core.db.session import get_sessionmaker
from core.db.session import get_data_dir
from core.pipeline.stages.assemble_result import AssembleResultError, assemble_result
from core.db.repositories.job_queue import (
    _normalize_running_steps_for_terminal_status,
    claim_next_queued_job,
    count_running_jobs,
    mark_job_failed,
    mark_job_succeeded,
    requeue_running_jobs,
)
from core.db.repositories.app_settings import get_app_setting
from core.db.repositories.llm_settings import get_llm_active
from core.db.models.job import Job
from core.db.models.asset import Asset
from core.db.models.project import Project
from core.db.models.result import Result


logger = logging.getLogger(__name__)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{_now_ms()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str), encoding="utf-8")
    json.loads(tmp.read_text("utf-8"))
    tmp.replace(path)


def _plan_artifacts_dir(*, project_id: str, job_id: str) -> Path:
    data_dir = get_data_dir().resolve()
    base_dir = (data_dir / project_id / "artifacts" / "plan" / job_id).resolve()
    if not base_dir.is_relative_to(data_dir):
        raise ValueError("plan artifact dir escapes DATA_DIR")

    return base_dir


def _plan_request_artifacts_dir(*, project_id: str, job_id: str) -> Path:
    return _plan_artifacts_dir(project_id=project_id, job_id=job_id) / "llm_requests"


def _persist_plan_chain_metadata(*, project_id: str, job_id: str, chain_type: str, duration_ms: int | None, summaries_count: int | None) -> None:
    data_dir = get_data_dir().resolve()
    base_dir = _plan_artifacts_dir(project_id=project_id, job_id=job_id)
    meta_path = (base_dir / "analysis_chain.json").resolve()
    if not meta_path.is_relative_to(data_dir):
        raise ValueError("plan chain metadata escapes DATA_DIR")

    payload = {
        "projectId": project_id,
        "jobId": job_id,
        "chainType": chain_type,
        "durationMs": duration_ms,
        "summariesCount": summaries_count,
    }
    _write_json_atomic(meta_path, payload)


def _persist_plan_request_event(*, project_id: str, job_id: str, chain_type: str, event: dict, sequence: int) -> None:
    data_dir = get_data_dir().resolve()
    base_dir = _plan_request_artifacts_dir(project_id=project_id, job_id=job_id)
    base_dir.mkdir(parents=True, exist_ok=True)

    request_path = (base_dir / f"{sequence:02d}-{event.get('task', 'request')}.json").resolve()
    if not request_path.is_relative_to(data_dir):
        raise ValueError("plan request artifact escapes DATA_DIR")

    payload = {
        "projectId": project_id,
        "jobId": job_id,
        "chainType": chain_type,
        **event,
    }
    _write_json_atomic(request_path, payload)


def _persist_plan_content_blocks_artifacts(*, project_id: str, job_id: str, payload: dict, chain_type: str | None = None) -> None:
    data_dir = get_data_dir().resolve()
    base_dir = _plan_artifacts_dir(project_id=project_id, job_id=job_id)

    schema_version = payload.get("schemaVersion") if isinstance(payload.get("schemaVersion"), str) else "2026-02-06"
    manifest_path = (base_dir / "manifest.json").resolve()
    if not manifest_path.is_relative_to(data_dir):
        raise ValueError("plan manifest escapes DATA_DIR")

    manifest = {
        "schemaVersion": schema_version,
        "projectId": project_id,
        "jobId": job_id,
        "stage": "content_blocks",
        "contentBlocksFile": "content_blocks.json",
    }
    if isinstance(chain_type, str) and chain_type:
        manifest["chainType"] = chain_type

    content_blocks = payload.get("contentBlocks") if isinstance(payload.get("contentBlocks"), list) else None

    _write_json_atomic(manifest_path, manifest)
    if content_blocks is not None:
        _write_json_atomic((base_dir / "content_blocks.json").resolve(), {"schemaVersion": schema_version, "contentBlocks": content_blocks})


def _persist_plan_artifacts(*, project_id: str, job_id: str, payload: dict, chain_type: str | None = None) -> None:
    data_dir = get_data_dir().resolve()
    base_dir = _plan_artifacts_dir(project_id=project_id, job_id=job_id)

    schema_version = payload.get("schemaVersion") if isinstance(payload.get("schemaVersion"), str) else "2026-02-06"
    manifest_path = (base_dir / "manifest.json").resolve()
    if not manifest_path.is_relative_to(data_dir):
        raise ValueError("plan manifest escapes DATA_DIR")

    manifest = {
        "schemaVersion": schema_version,
        "projectId": project_id,
        "jobId": job_id,
        "stage": "complete",
        "contentBlocksFile": "content_blocks.json",
        "mindmapFile": "mindmap.json",
    }
    if isinstance(chain_type, str) and chain_type:
        manifest["chainType"] = chain_type

    content_blocks = payload.get("contentBlocks") if isinstance(payload.get("contentBlocks"), list) else None
    mindmap = payload.get("mindmap") if isinstance(payload.get("mindmap"), dict) else None

    _write_json_atomic(manifest_path, manifest)
    if content_blocks is not None:
        _write_json_atomic((base_dir / "content_blocks.json").resolve(), {"schemaVersion": schema_version, "contentBlocks": content_blocks})
    if mindmap is not None:
        _write_json_atomic((base_dir / "mindmap.json").resolve(), {"schemaVersion": schema_version, "mindmap": mindmap})


def _persist_plan_failure_trace(*, project_id: str, job_id: str, details: dict, chain_type: str | None = None) -> None:
    data_dir = get_data_dir().resolve()
    base_dir = _plan_artifacts_dir(project_id=project_id, job_id=job_id)
    base_dir.mkdir(parents=True, exist_ok=True)

    failure_path = (base_dir / "mindmap_repair_failed.json").resolve()
    if not failure_path.is_relative_to(data_dir):
        raise ValueError("plan failure artifact escapes DATA_DIR")

    payload: dict = {
        "projectId": project_id,
        "jobId": job_id,
        "stage": details.get("task") if isinstance(details.get("task"), str) else "plan",
        "details": details,
    }
    if isinstance(chain_type, str) and chain_type:
        payload["chainType"] = chain_type

    trace_ref = details.get("traceRef")
    if isinstance(trace_ref, str) and trace_ref:
        trace_path = (data_dir / trace_ref).resolve()
        if trace_path.is_relative_to(data_dir) and trace_path.exists() and trace_path.is_file():
            try:
                payload["repairTrace"] = json.loads(trace_path.read_text("utf-8"))
            except Exception:
                payload["repairTraceRaw"] = trace_path.read_text("utf-8", errors="ignore")

    _write_json_atomic(failure_path, payload)


def _abort_if_canceled(*, session: Session, job: Job, project_id: str, stage: str) -> bool:
    """Best-effort cancel check.

    Returns True when the job is canceled and processing should stop.
    """

    try:
        session.refresh(job)
    except Exception:
        # If refresh fails, keep going (best-effort).
        return False

    if job.status != "canceled":
        return False

    # Ensure we release the slot/lease.
    job.lease_expires_at_ms = None
    job.claimed_by = None
    job.claim_token = None
    job.updated_at_ms = _now_ms()
    session.add(job)
    session.commit()

    GLOBAL_JOB_EVENT_BUS.emit_state(
        job_id=job.job_id,
        project_id=project_id,
        stage=stage,
        message="status=canceled",
    )
    _log(job_id=job.job_id, project_id=project_id, stage=stage, level="info", message="job canceled; stopping pipeline")
    return True


def _recover_artifacts(*, session: Session, job: Job, project: Project) -> None:
    """Best-effort recovery of artifacts from DATA_DIR for resumability.

    This is used when a job failed or the app was interrupted mid-stage.
    It must be safe and idempotent.
    """

    data_dir = get_data_dir().resolve()

    # A full retry (jobs.py retry_job) resets stage to "ingest" and clears stale
    # artifacts (transcript/external_plan/source_path).  Skip recovery in that
    # case so old disk artifacts do not resurrect those cleared fields, which
    # would make the retry reuse the previous media/transcript instead of
    # regenerating (MD/mindmap re-generation and media re-download).
    if getattr(job, "stage", None) == "ingest":
        return

    # Single-step rerun (jobs.py rerun_job_step): when the transcribe step has
    # been reset to pending, its transcript/audio are being regenerated on
    # purpose.  Do NOT resurrect the stale disk artifacts, otherwise the
    # worker would see job.transcript as non-None and skip the transcribe
    # stage, so the transcript MD would never be rewritten.
    transcribe_reset = False
    if isinstance(getattr(job, "steps", None), dict):
        _rec = job.steps.get("transcribe")
        if isinstance(_rec, dict) and _rec.get("status") == "pending":
            transcribe_reset = True

    # Recover downloaded media path for URL projects when project.source_path is missing.
    if (not isinstance(getattr(project, "source_path", None), str)) or not project.source_path:
        try:
            dl_dir = (data_dir / project.project_id / "downloads").resolve()
            if dl_dir.is_relative_to(data_dir) and dl_dir.exists() and dl_dir.is_dir():
                candidates = [
                    p
                    for p in dl_dir.glob("*")
                    if p.is_file()
                    and p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".ts"}
                    and not p.name.endswith(".part")
                    and p.stat().st_size > 0
                ]
                if candidates:
                    media_abs = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0].resolve()
                    if media_abs.is_relative_to(data_dir):
                        project.source_path = media_abs.relative_to(data_dir).as_posix()
                        project.updated_at_ms = _now_ms()
                        session.add(project)
                        session.commit()
        except Exception:
            pass

    # Recover audio_ref/transcript from artifacts if DB fields are missing.
    # Skip entirely when the transcribe step is being rerun: its artifacts
    # will be regenerated from scratch.
    if not transcribe_reset:
        try:
            artifacts_dir = (data_dir / project.project_id / "artifacts" / job.job_id).resolve()
            if artifacts_dir.is_relative_to(data_dir) and artifacts_dir.exists() and artifacts_dir.is_dir():
                # audio.wav
                if (not isinstance(getattr(job, "audio_ref", None), str)) or not job.audio_ref:
                    audio_abs = (artifacts_dir / "audio.wav").resolve()
                    if audio_abs.is_relative_to(data_dir) and audio_abs.exists() and audio_abs.is_file() and audio_abs.stat().st_size > 0:
                        job.audio_ref = audio_abs.relative_to(data_dir).as_posix()

                # transcript.json
                if job.transcript is None:
                    tr_abs = (artifacts_dir / "transcript.json").resolve()
                    if tr_abs.is_relative_to(data_dir) and tr_abs.exists() and tr_abs.is_file() and tr_abs.stat().st_size > 0:
                        raw = tr_abs.read_bytes()
                        obj = json.loads(raw.decode("utf-8"))
                        if isinstance(obj, dict):
                            job.transcript = obj
                            job.transcript_ref = tr_abs.relative_to(data_dir).as_posix()

                            meta = job.transcript_meta if isinstance(job.transcript_meta, dict) else {}
                            # Preserve existing meta where possible.
                            meta = dict(meta)
                            if "sha256" not in meta:
                                meta["sha256"] = _sha256_bytes(raw)
                            if "provider" not in meta:
                                meta["provider"] = obj.get("provider") or "unknown"
                            if "language" not in meta and obj.get("language"):
                                meta["language"] = obj.get("language")
                            if "audioRef" not in meta and isinstance(job.audio_ref, str) and job.audio_ref:
                                meta["audioRef"] = job.audio_ref
                            job.transcript_meta = meta

                            session.add(job)
                            session.commit()
        except Exception:
            pass


def _now_ms() -> int:
    return int(time.time() * 1000)


class StepTimeoutError(Exception):
    """Raised when a step exceeds its configured timeout (checkpoint-style)."""

    def __init__(self, *, stage: str, timeout_s: float) -> None:
        self.stage = stage
        self.timeout_s = float(timeout_s)
        super().__init__(f"step {stage} timed out after {self.timeout_s:.0f}s")


class StepStoppedError(Exception):
    """Raised when a running step receives a user stop request (checkpoint-style).

    The API sets ``job.steps[stage]["stopRequested"] = true``; the worker polls
    for this flag between long-running sub-calls and aborts the pipeline at the
    next checkpoint.
    """

    def __init__(self, *, stage: str) -> None:
        self.stage = stage
        super().__init__(f"step {stage} stopped by user")


# ---------------------------------------------------------------------------
# Step-level state management.
#
# job.steps is a JSON column shaped as:
#   {
#     "<public_stage>": {
#       "status": "pending" | "running" | "succeeded" | "failed",
#       "startedAtMs": int | None,
#       "finishedAtMs": int | None,
#       "durationMs": int | None,
#       "error": dict | None,
#       "attempt": int,
#       "timeoutS": float,
#     },
#     ...
#   }
# ---------------------------------------------------------------------------

_PUBLIC_STAGE_FROM_INTERNAL = {
    "ingest": "ingest",
    "download": "ingest",
    "fetch_source": "ingest",
    "upload": "ingest",
    "decode": "ingest",
    "speech_to_text": "transcribe",
    "transcribe": "transcribe",
    "chunk_summaries": "analyze",
    "plan": "analyze",
    "highlights": "analyze",
    "mindmap": "analyze",
    "keyframes": "extract_keyframes",
    "keyframe_verify": "extract_keyframes",
    "assemble_result": "assemble_result",
    "assemble_result.snapshot": "assemble_result",
    "assemble_result.final": "assemble_result",
}


def _public_stage_for(internal_stage: str) -> str:
    return _PUBLIC_STAGE_FROM_INTERNAL.get(str(internal_stage), "analyze")


def _ensure_step_records(job: Job) -> dict:
    steps = job.steps if isinstance(job.steps, dict) else {}
    changed = False
    for st in PUBLIC_STAGES_ORDER:
        rec = steps.get(st)
        if not isinstance(rec, dict):
            steps[st] = {"status": "pending", "attempt": 0}
            changed = True
    if changed:
        job.steps = steps
    return steps


def _step_status(job: Job, stage: str) -> str:
    steps = job.steps if isinstance(job.steps, dict) else {}
    rec = steps.get(stage)
    if isinstance(rec, dict):
        return str(rec.get("status") or "pending")
    return "pending"


def _step_succeeded(job: Job, stage: str) -> bool:
    return _step_status(job, stage) == "succeeded"


def _step_should_run(job: Job, stage: str) -> bool:
    return not _step_succeeded(job, stage)


def _source_video_ready(project: Project) -> bool:
    """True when the project's source video is already available locally.

    upload: source_path points to the uploaded media file (set at creation).
    url: source_path is persisted by the worker after a successful download
        (or restored by _recover_artifacts on resume).

    Only the DB field is consulted: it is the single source of truth for
    "the video has been imported" and is written exactly when the media file
    lands on disk.
    """
    return isinstance(getattr(project, "source_path", None), str) and bool(project.source_path.strip())


def _ingest_source_label(project: Project) -> str | None:
    """Human-readable import source for the ingest step card.

    URL projects expose the original URL (source_url); upload projects expose
    the local relative path (source_path). Falls back to whichever is present.
    """
    url = getattr(project, "source_url", None)
    if isinstance(url, str) and url.strip():
        return url.strip()
    rel = getattr(project, "source_path", None)
    if isinstance(rel, str) and rel.strip():
        return rel.strip()
    return None


def _step_timeout_for(*, session: Session, stage: str) -> float:
    default_s = DEFAULT_STEP_TIMEOUTS_S.get(stage, 600)
    try:
        raw = get_app_setting(session, "step_timeouts")
    except Exception:
        raw = None
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            val = obj.get(stage)
            if isinstance(val, (int, float)) and float(val) > 0:
                return float(val)
    return float(default_s)


def _asr_model_label(*, session: Session) -> str:
    """Human-readable label for the ASR model used by the transcribe step."""
    try:
        runtime = asr_runtime_for_jobs(session)
    except Exception:
        return "unknown"
    if getattr(runtime, "cloud_enabled", False) and getattr(runtime, "configured", False):
        provider = getattr(runtime, "provider_id", "") or ""
        model = getattr(runtime, "model_id", "") or ""
        if provider and model:
            return f"{provider} / {model}"
    size = getattr(runtime, "local_model_size", "") or "base"
    return f"faster-whisper-{size}"


def _llm_model_label(*, session: Session) -> str:
    """Human-readable label for the LLM model used by analyze / keyframes steps."""
    try:
        active = get_llm_active(session)
    except Exception:
        return "unknown"
    if not isinstance(active, dict):
        return "unknown"
    provider = str(active.get("providerId") or "").strip()
    model = str(active.get("modelId") or "").strip()
    if not provider or not model:
        return "unknown"
    return f"{provider} / {model}"


def _step_begin(*, session: Session, job: Job, stage: str, timeout_s: float, model: str | None = None) -> None:
    steps = _ensure_step_records(job)
    rec = steps.get(stage)
    if not isinstance(rec, dict):
        rec = {}
        steps[stage] = rec
    rec["status"] = "running"
    rec["startedAtMs"] = _now_ms()
    rec["finishedAtMs"] = None
    rec["durationMs"] = None
    rec["error"] = None
    rec["attempt"] = int(rec.get("attempt") or 0) + 1
    rec["timeoutS"] = float(timeout_s)
    if isinstance(model, str) and model:
        rec["model"] = model
    job.steps = steps
    flag_modified(job, "steps")
    session.add(job)
    session.commit()
    GLOBAL_JOB_EVENT_BUS.emit_state(
        job_id=job.job_id,
        project_id=job.project_id,
        stage=stage,
        message="step=running",
    )


def _step_check_timeout(*, session: Session, job: Job, stage: str) -> None:
    """Checkpoint-style timeout: raises StepTimeoutError if the step's deadline
    has passed. Call this between long-running sub-calls (never inside one)."""
    steps = job.steps if isinstance(job.steps, dict) else {}
    rec = steps.get(stage)
    if not isinstance(rec, dict):
        return
    started = rec.get("startedAtMs")
    timeout_s = rec.get("timeoutS")
    if not isinstance(started, int) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        return
    elapsed_s = (_now_ms() - started) / 1000.0
    if elapsed_s > float(timeout_s):
        raise StepTimeoutError(stage=stage, timeout_s=float(timeout_s))


def _step_check_stop(*, session: Session, job: Job, stage: str) -> None:
    """Checkpoint-style stop: raises StepStoppedError if the current step has a
    pending user stop request.

    The stop flag is written by POST /jobs/{jobId}/steps/{stage}/stop through a
    separate DB session, so the job row must be refreshed here to observe it.
    Call between long-running sub-calls (never inside one).
    """
    try:
        session.refresh(job)
    except Exception:
        # If refresh fails, keep going (best-effort).
        return
    steps = job.steps if isinstance(job.steps, dict) else {}
    rec = steps.get(stage)
    if isinstance(rec, dict) and rec.get("stopRequested") is True:
        raise StepStoppedError(stage=stage)


def _step_succeed(*, session: Session, job: Job, stage: str, video_url: str | None = None, source: str | None = None) -> None:
    steps = job.steps if isinstance(job.steps, dict) else {}
    rec = steps.get(stage)
    if not isinstance(rec, dict):
        rec = {}
        steps[stage] = rec
    now_ms = _now_ms()
    started = rec.get("startedAtMs")
    rec["status"] = "succeeded"
    rec["finishedAtMs"] = now_ms
    rec["durationMs"] = int(now_ms - started) if isinstance(started, int) else None
    rec["error"] = None
    if isinstance(video_url, str) and video_url:
        rec["videoUrl"] = video_url
    if isinstance(source, str) and source:
        rec["source"] = source
    job.steps = steps
    flag_modified(job, "steps")
    session.add(job)
    session.commit()
    GLOBAL_JOB_EVENT_BUS.emit_state(
        job_id=job.job_id,
        project_id=job.project_id,
        stage=stage,
        message="step=succeeded",
    )


def _step_fail(*, session: Session, job: Job, stage: str, error: dict | None, timeout: bool = False) -> None:
    steps = job.steps if isinstance(job.steps, dict) else {}
    rec = steps.get(stage)
    if not isinstance(rec, dict):
        rec = {}
        steps[stage] = rec
    now_ms = _now_ms()
    started = rec.get("startedAtMs")
    rec["status"] = "failed"
    rec["finishedAtMs"] = now_ms
    rec["durationMs"] = int(now_ms - started) if isinstance(started, int) else None
    if isinstance(error, dict):
        rec["error"] = error
    if timeout:
        rec["timeout"] = True
    job.steps = steps
    flag_modified(job, "steps")
    session.add(job)
    session.commit()
    GLOBAL_JOB_EVENT_BUS.emit_state(
        job_id=job.job_id,
        project_id=job.project_id,
        stage=stage,
        message="step=failed",
    )


def _collect_plan_asset_refs(plan: dict) -> list[dict]:
    """Reconstruct asset refs from a cached plan's contentBlocks (used when the
    extract_keyframes step is skipped during a downstream rerun)."""
    refs: list[dict] = []
    seen: set[str] = set()
    blocks = plan.get("contentBlocks") if isinstance(plan, dict) else None
    if not isinstance(blocks, list):
        return refs
    for b in blocks:
        if not isinstance(b, dict):
            continue
        hls = b.get("highlights")
        if not isinstance(hls, list):
            continue
        for h in hls:
            if not isinstance(h, dict):
                continue
            kfs = h.get("keyframes")
            if isinstance(kfs, list):
                for kf in kfs:
                    if isinstance(kf, dict) and isinstance(kf.get("assetId"), str) and kf["assetId"] not in seen:
                        seen.add(kf["assetId"])
                        refs.append({"assetId": kf["assetId"], "kind": "image"})
            kf_single = h.get("keyframe")
            if isinstance(kf_single, dict) and isinstance(kf_single.get("assetId"), str) and kf_single["assetId"] not in seen:
                seen.add(kf_single["assetId"])
                refs.append({"assetId": kf_single["assetId"], "kind": "image"})
    return refs


def _backfill_keyframe_assets_from_db(*, session: Session, project_id: str, content_blocks: list) -> int:
    """Best-effort: fill missing assetId/contentUrl on plan keyframes from
    existing screenshot assets (same project + timeMs). Keyframes that still
    have no asset after the lookup are dropped so ResultDTO validation cannot
    fail with assetId=None (which previously made /results/latest return 500
    and the results page flicker between progress/result views).

    Returns the number of keyframes dropped.
    """
    if not isinstance(content_blocks, list):
        return 0
    need_times: set[int] = set()
    for b in content_blocks:
        if not isinstance(b, dict):
            continue
        hls = b.get("highlights")
        if not isinstance(hls, list):
            continue
        for h in hls:
            if not isinstance(h, dict):
                continue
            for kf in h.get("keyframes") if isinstance(h.get("keyframes"), list) else []:
                if isinstance(kf, dict) and not (isinstance(kf.get("assetId"), str) and kf["assetId"]):
                    if isinstance(kf.get("timeMs"), int):
                        need_times.add(int(kf["timeMs"]))
            kf_single = h.get("keyframe")
            if isinstance(kf_single, dict) and not (isinstance(kf_single.get("assetId"), str) and kf_single["assetId"]):
                if isinstance(kf_single.get("timeMs"), int):
                    need_times.add(int(kf_single["timeMs"]))
    if not need_times:
        return 0
    by_time: dict[int, str] = {}
    try:
        rows = (
            session.query(Asset)
            .filter(Asset.project_id == project_id)
            .filter(Asset.kind == "screenshot")
            .filter(Asset.time_ms.in_(list(need_times)))
            .all()
        )
        for a in rows:
            if isinstance(a.time_ms, int) and isinstance(a.asset_id, str) and a.asset_id:
                by_time.setdefault(int(a.time_ms), a.asset_id)
    except Exception:
        return 0
    dropped = 0
    for b in content_blocks:
        if not isinstance(b, dict):
            continue
        hls = b.get("highlights")
        if not isinstance(hls, list):
            continue
        for h in hls:
            if not isinstance(h, dict):
                continue
            kfs = h.get("keyframes")
            if isinstance(kfs, list):
                kept: list[dict] = []
                for kf in kfs:
                    if not isinstance(kf, dict):
                        continue
                    if not (isinstance(kf.get("assetId"), str) and kf["assetId"]):
                        tm = kf.get("timeMs")
                        asset_id = by_time.get(int(tm)) if isinstance(tm, int) else None
                        if isinstance(asset_id, str) and asset_id:
                            kf["assetId"] = asset_id
                            kf["contentUrl"] = f"/api/v1/assets/{asset_id}/content"
                            kept.append(kf)
                            continue
                        dropped += 1
                        continue
                    kept.append(kf)
                h["keyframes"] = kept
                if kept:
                    h["keyframe"] = dict(kept[0])
                else:
                    h.pop("keyframe", None)
            else:
                kf_single = h.get("keyframe")
                if isinstance(kf_single, dict) and not (isinstance(kf_single.get("assetId"), str) and kf_single["assetId"]):
                    tm = kf_single.get("timeMs")
                    asset_id = by_time.get(int(tm)) if isinstance(tm, int) else None
                    if isinstance(asset_id, str) and asset_id:
                        kf_single["assetId"] = asset_id
                        kf_single["contentUrl"] = f"/api/v1/assets/{asset_id}/content"
                        h["keyframe"] = kf_single
    return dropped


def _log(*, job_id: str, project_id: str, stage: str, level: str, message: str) -> None:
    ts = _now_ms()
    append_job_log(job_id=job_id, ts_ms=ts, level=level, message=message, stage=stage)  # type: ignore[arg-type]
    # Also mirror to process logs for operator visibility.
    try:
        line = f"job_id={job_id} project_id={project_id} stage={stage} {message}"
        if level.lower() == "error":
            logger.error(line)
        elif level.lower() in {"warn", "warning"}:
            logger.warning(line)
        elif level.lower() == "debug":
            logger.debug(line)
        else:
            logger.info(line)
    except Exception:
        pass
    # Best-effort: also push to SSE stream
    try:
        GLOBAL_JOB_EVENT_BUS.emit_log(job_id=job_id, project_id=project_id, stage=stage, message=message)
    except Exception:
        return


def _compact_json(value: object, *, max_len: int = 2000) -> str:
    try:
        s = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        s = str(value)
    if len(s) > max_len:
        return s[:max_len] + "...(truncated)"
    return s


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in {"1", "true", "yes", "y", "on"}:
        return True
    if raw in {"0", "false", "no", "n", "off"}:
        return False
    # Common operator expectation: any non-zero integer means true.
    # This makes values like "2" behave as enabled.
    try:
        if raw.isdigit() and int(raw) != 0:
            return True
    except Exception:
        pass
    return default


class JobProcessor(Protocol):
    async def process(self, *, job_id: str, project_id: str) -> None: ...


@dataclass(frozen=True)
class WorkerConfig:
    enabled: bool = False
    max_concurrent_jobs: int = 2
    poll_interval_ms: int = 500
    lease_ms: int = 30_000
    noop_process_ms: int = 0

    @staticmethod
    def from_env() -> "WorkerConfig":
        # Default behavior:
        # - Runtime (manual dev run): enable worker unless explicitly disabled.
        # - Pytest: disable by default to avoid background tasks affecting tests.
        default_enabled = not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        return WorkerConfig(
            enabled=_env_bool("WORKER_ENABLE", default_enabled),
            max_concurrent_jobs=max(1, _env_int("MAX_CONCURRENT_JOBS", 2)),
            poll_interval_ms=max(50, _env_int("WORKER_POLL_INTERVAL_MS", 500)),
            lease_ms=max(1_000, _env_int("WORKER_LEASE_MS", 30_000)),
            noop_process_ms=max(0, _env_int("WORKER_NOOP_PROCESS_MS", 0)),
        )


class NoopJobProcessor:
    def __init__(self, *, sleep_ms: int = 0):
        self._sleep_ms = max(0, int(sleep_ms))

    async def process(self, *, job_id: str, project_id: str) -> None:
        if self._sleep_ms:
            await asyncio.sleep(self._sleep_ms / 1000)

        SessionLocal = get_sessionmaker()
        with SessionLocal() as session:
            now_ms = _now_ms()
            mark_job_succeeded(session, job_id=job_id, now_ms=now_ms)
            session.commit()

        GLOBAL_JOB_EVENT_BUS.emit_state(
            job_id=job_id,
            project_id=project_id,
            stage="ingest",
            message="status=succeeded",
        )

        _log(job_id=job_id, project_id=project_id, stage="ingest", level="info", message="noop job succeeded")


def worker_tick(*, worker_id: str, max_concurrent_jobs: int, lease_ms: int) -> list[tuple[str, str]]:
    """Claim up to available slots and return (job_id, project_id) pairs."""

    SessionLocal = get_sessionmaker()
    claimed: list[tuple[str, str]] = []

    with SessionLocal() as session:
        now_ms = _now_ms()
        running = count_running_jobs(session)
        slots = max(0, int(max_concurrent_jobs) - running)

        for _ in range(slots):
            job = claim_next_queued_job(session, worker_id=worker_id, now_ms=now_ms, lease_ms=lease_ms)
            if job is None:
                break
            claimed.append((job.job_id, job.project_id))

        session.commit()

    return claimed


def _ensure_source_video_asset(*, session: Session, project: Project) -> str | None:
    """Best-effort: register the project's source media as an Asset.

    This enables the frontend video player to stream via /api/v1/assets/{assetId}/content.
    """

    rel = project.source_path
    if not isinstance(rel, str) or not rel:
        return None

    # Avoid duplicates: if we've already registered this file_path, reuse it.
    existing = (
        session.query(Asset)
        .filter(Asset.project_id == project.project_id, Asset.kind == "video", Asset.file_path == rel)
        .first()
    )
    if existing is not None:
        return existing.asset_id

    # Guess mime from extension; keep conservative fallback.
    mime, _ = mimetypes.guess_type(rel)
    if not mime:
        mime = "video/mp4"

    now_ms = _now_ms()
    asset_id = str(uuid.uuid4())
    session.add(
        Asset(
            asset_id=asset_id,
            project_id=project.project_id,
            kind="video",
            origin="generated",
            mime_type=mime,
            width=None,
            height=None,
            file_path=rel,
            chapter_id=None,
            time_ms=None,
            created_at_ms=now_ms,
        )
    )
    session.commit()
    return asset_id

class PipelineJobProcessor:
    """MVP pipeline runner for WT-BE-06.

    Executes:
            ingest → speech_to_text (public: transcribe) → plan (public: analyze)
                → keyframes (public: extract_keyframes) → assemble_result
    """

    def __init__(self, *, default_duration_ms: int = 60_000):
        self._default_duration_ms = max(1, int(default_duration_ms))

    async def process(self, *, job_id: str, project_id: str) -> None:
        # Pipeline steps are synchronous and can be long-running (yt-dlp/ffmpeg/ASR).
        # Run them in a thread so the FastAPI event loop stays responsive.
        def _run_with_llm_usage_context() -> None:
            set_llm_usage_context(project_id=project_id, job_id=job_id)
            try:
                self._process_sync(job_id=job_id, project_id=project_id)
            finally:
                clear_llm_usage_context()

        await asyncio.to_thread(_run_with_llm_usage_context)

    def _process_sync(self, *, job_id: str, project_id: str) -> None:
        SessionLocal = get_sessionmaker()
        with SessionLocal() as session:
            job = session.get(Job, job_id)
            project = session.get(Project, project_id)
            if job is None or project is None:
                return

            result_id: str | None = None

            # If canceled mid-flight, respect it.
            if job.status == "canceled":
                job.lease_expires_at_ms = None
                job.updated_at_ms = _now_ms()
                session.add(job)
                session.commit()
                return

            # Best-effort recovery for resumability (e.g., failed/canceled->resume).
            _recover_artifacts(session=session, job=job, project=project)

            # Ensure per-step records exist so the UI can render step state immediately.
            _ensure_step_records(job)
            session.add(job)
            session.commit()

            try:
                # ---- Ingest (import/download source video) ----
                # The public ingest step downloads the source video itself
                # (download_project_media) for URL projects, or marks ingest
                # succeeded immediately when the source video is already
                # available (upload path set at creation, URL download
                # persisted, or artifacts recovered on resume).
                if _step_should_run(job, "ingest"):
                    if _source_video_ready(project):
                        video_asset_id = _ensure_source_video_asset(session=session, project=project)
                        ingest_video_url = f"/api/v1/assets/{video_asset_id}/content" if video_asset_id else None
                        _step_succeed(
                            session=session,
                            job=job,
                            stage="ingest",
                            video_url=ingest_video_url,
                            source=_ingest_source_label(project),
                        )
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage="ingest",
                            level="info",
                            message="ingest succeeded (source video already available)",
                        )
                    else:
                        _step_begin(
                            session=session,
                            job=job,
                            stage="ingest",
                            timeout_s=_step_timeout_for(session=session, stage="ingest"),
                        )
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage="ingest",
                            level="info",
                            message="ingest started (downloading source video)",
                        )

                        obsidian_vault_path = get_app_setting(session, "obsidian_vault_path")

                        def _ingest_progress_cb(value: float, msg: str) -> None:
                            try:
                                value_f = float(value)
                            except (TypeError, ValueError):
                                return
                            value_f = max(0.0, min(1.0, value_f))
                            job.progress = max(job.progress or 0.0, value_f)
                            job.updated_at_ms = _now_ms()
                            session.add(job)
                            session.commit()
                            GLOBAL_JOB_EVENT_BUS.emit_progress(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage="ingest",
                                progress=job.progress,
                                message=msg,
                            )

                        def _ingest_log_cb(msg: str) -> None:
                            _log(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage="ingest",
                                level="info",
                                message=msg,
                            )

                        try:
                            dl = download_project_media(
                                project=project,
                                job_id=job.job_id,
                                obsidian_vault_path=obsidian_vault_path,
                                progress_cb=_ingest_progress_cb,
                                log_cb=_ingest_log_cb,
                            )
                        except Exception as exc:
                            error = map_transcribe_error(exc)
                            _step_fail(session=session, job=job, stage="ingest", error=error)
                            mark_job_failed(session, job_id=job.job_id, now_ms=_now_ms(), error=error)
                            session.commit()
                            GLOBAL_JOB_EVENT_BUS.emit_state(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage="ingest",
                                message="status=failed",
                            )
                            _log(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage="ingest",
                                level="error",
                                message=(
                                    f"job failed code={error.get('code')} message={error.get('message')} "
                                    f"details={_compact_json(error.get('details'))}"
                                ),
                            )
                            return
                        if dl is not None:
                            rel_path, abs_path = dl
                            project.source_path = rel_path
                            project.updated_at_ms = _now_ms()
                            session.add(project)
                            session.commit()

                        _step_check_timeout(session=session, job=job, stage="ingest")
                        _step_check_stop(session=session, job=job, stage="ingest")

                        video_asset_id = _ensure_source_video_asset(session=session, project=project)
                        ingest_video_url = f"/api/v1/assets/{video_asset_id}/content" if video_asset_id else None
                        _step_succeed(
                            session=session,
                            job=job,
                            stage="ingest",
                            video_url=ingest_video_url,
                            source=_ingest_source_label(project),
                        )
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage="ingest",
                            level="info",
                            message="ingest succeeded (source video downloaded)",
                        )

                # ---- Transcribe ----
                if job.transcript is None:
                    job.stage = "speech_to_text"
                    job.progress = 0.0
                    job.updated_at_ms = _now_ms()
                    session.add(job)
                    session.commit()

                    _step_begin(
                        session=session,
                        job=job,
                        stage="transcribe",
                        timeout_s=_step_timeout_for(session=session, stage="transcribe"),
                        model=_asr_model_label(session=session),
                    )

                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="transcribe started")

                    GLOBAL_JOB_EVENT_BUS.emit_state(
                        job_id=job.job_id,
                        project_id=job.project_id,
                        stage=job.stage,
                        message="status=running",
                    )
                    GLOBAL_JOB_EVENT_BUS.emit_progress(
                        job_id=job.job_id,
                        project_id=job.project_id,
                        stage=job.stage,
                        progress=job.progress,
                        message="progress=0.0",
                    )

                    def _progress_cb(value: float, msg: str) -> None:
                        # Keep progress in [0.0, 0.5] for transcribe stage.
                        try:
                            value = float(value)
                        except Exception:
                            return
                        value = max(0.0, min(0.5, value))
                        job.progress = max(job.progress or 0.0, value)
                        job.updated_at_ms = _now_ms()
                        session.add(job)
                        session.commit()
                        GLOBAL_JOB_EVENT_BUS.emit_progress(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            progress=job.progress,
                            message=msg,
                        )

                    def _log_cb(msg: str) -> None:
                        _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message=msg)

                    duration_ms = project.duration_ms if isinstance(project.duration_ms, int) and project.duration_ms else None
                    if duration_ms is None:
                        duration_ms = self._default_duration_ms

                    with time_pipeline_step(project_id=job.project_id, task_id=job.job_id, step="speech_to_text"):
                        obsidian_vault_path = get_app_setting(session, "obsidian_vault_path")
                        artifacts = run_real_transcribe(
                            project=project,
                            job_id=job.job_id,
                            default_duration_ms=duration_ms,
                            progress_cb=_progress_cb,
                            log_cb=_log_cb,
                            session=session,
                            obsidian_vault_path=obsidian_vault_path,
                            download=False,
                        )

                    _step_check_timeout(session=session, job=job, stage="transcribe")
                    _step_check_stop(session=session, job=job, stage="transcribe")

                    # If user canceled while transcribe was running, stop before persisting/continuing.
                    if _abort_if_canceled(session=session, job=job, project_id=job.project_id, stage="speech_to_text"):
                        return

                    if artifacts.updated_project_source_path and not project.source_path:
                        project.source_path = artifacts.updated_project_source_path
                        project.updated_at_ms = _now_ms()
                        session.add(project)

                    job.transcript = artifacts.transcript
                    job.audio_ref = artifacts.audio_ref
                    job.transcript_ref = artifacts.transcript_ref
                    job.transcript_meta = artifacts.transcript_meta
                    job.progress = 0.5
                    job.updated_at_ms = _now_ms()
                    session.add(job)
                    session.commit()

                    # Incremental artifact: write the transcript markdown as soon
                    # as transcribe completes (best-effort; final auto-export
                    # overwrites with the result-final version).
                    try:
                        from core.external.obsidian_exporter import write_stage_artifacts

                        written = write_stage_artifacts(session, project=project, job=job, stage="transcribe")
                        if written:
                            _log(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage=job.stage,
                                level="info",
                                message=f"stage artifact transcribe ok files={len(written)}",
                            )
                    except Exception as e:
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="warning",
                            message=f"stage artifact transcribe failed: {e}",
                        )

                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="transcribe finished")

                    GLOBAL_JOB_EVENT_BUS.emit_state(
                        job_id=job.job_id,
                        project_id=job.project_id,
                        stage=job.stage,
                        message="transcript=ready",
                    )
                    GLOBAL_JOB_EVENT_BUS.emit_progress(
                        job_id=job.job_id,
                        project_id=job.project_id,
                        stage=job.stage,
                        progress=job.progress,
                        message="progress=0.5",
                    )

                    _step_succeed(session=session, job=job, stage="transcribe")

                    # Source video is guaranteed to be ready once transcribe
                    # (including the optional yt-dlp download) succeeded; make
                    # sure the public ingest step reflects that.
                    if _step_should_run(job, "ingest"):
                        video_asset_id = _ensure_source_video_asset(session=session, project=project)
                        ingest_video_url = f"/api/v1/assets/{video_asset_id}/content" if video_asset_id else None
                        _step_succeed(
                            session=session,
                            job=job,
                            stage="ingest",
                            video_url=ingest_video_url,
                            source=_ingest_source_label(project),
                        )
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage="ingest",
                            level="info",
                            message="ingest succeeded (source video downloaded/reused)",
                        )

                # ---- Plan (LLM) ----
                if _abort_if_canceled(session=session, job=job, project_id=job.project_id, stage=job.stage):
                    return
                job.stage = "plan"

                if _step_should_run(job, "analyze"):
                    _step_begin(
                        session=session,
                        job=job,
                        stage="analyze",
                        timeout_s=_step_timeout_for(session=session, stage="analyze"),
                        model=_llm_model_label(session=session),
                    )
                    job.progress = max(job.progress or 0.0, 0.6)
                    job.updated_at_ms = _now_ms()
                    session.add(job)
                    session.commit()

                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="plan started")
                    GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="status=running")
                    GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.6")

                    llm_mode = (getattr(job, "llm_mode", None) or "backend").strip().lower()
                    if llm_mode == "external":
                        external = getattr(job, "external_plan", None)
                        if not isinstance(external, dict):
                            # Release the worker slot and wait for an external plan submission.
                            now_ms = _now_ms()
                            job.status = "blocked"
                            job.stage = "plan"
                            job.progress = max(job.progress or 0.0, 0.6)
                            job.claimed_by = None
                            job.claim_token = None
                            job.lease_expires_at_ms = None
                            job.updated_at_ms = now_ms
                            session.add(job)
                            session.commit()

                            _log(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage=job.stage,
                                level="info",
                                message="external plan required; job moved to blocked",
                            )
                            GLOBAL_JOB_EVENT_BUS.emit_state(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage=job.stage,
                                message="status=blocked",
                            )
                            return

                        plan = validate_plan(external)
                        # Persist normalized plan for consistency.
                        job.external_plan = plan
                        job.updated_at_ms = _now_ms()
                        session.add(job)
                        session.commit()
                    else:
                        transcript = job.transcript or {}
                        # Long-video routing: generate chunk summaries first, then let plan stage consume summaries (reduce).
                        segments_raw = transcript.get("segments") if isinstance(transcript, dict) else None
                        seg_dicts = [s for s in segments_raw if isinstance(s, dict)] if isinstance(segments_raw, list) else []
                        total_chars = 0
                        for s in seg_dicts:
                            t = s.get("text")
                            if isinstance(t, str):
                                total_chars += len(t)

                        # Prefer project.duration_ms / transcript_meta.durationMs; fall back to segment endMs.
                        duration_ms = project.duration_ms if isinstance(getattr(project, "duration_ms", None), int) and project.duration_ms else None
                        if duration_ms is None:
                            duration_ms = estimate_duration_ms(transcript=transcript, transcript_meta=job.transcript_meta)

                        use_long = should_use_long_video_path(duration_ms=duration_ms, segments=seg_dicts, total_chars=int(total_chars))
                        chain_type = "long_video" if use_long else "short_video"

                        try:
                            _persist_plan_chain_metadata(
                                project_id=job.project_id,
                                job_id=job.job_id,
                                chain_type=chain_type,
                                duration_ms=duration_ms,
                                summaries_count=None,
                            )
                        except Exception:
                            pass

                        summaries: list[dict] | None = None

                        def _generate_plan_with_reuse(*, summaries_in: list[dict] | None, checkpoint: Callable[[], None] | None = None) -> dict:
                            cached_blocks: list[dict] | None = None
                            cached_plan = getattr(job, "external_plan", None)
                            if isinstance(cached_plan, dict):
                                cb = cached_plan.get("contentBlocks")
                                if isinstance(cb, list) and cb:
                                    cached_blocks = cb

                            def _persist_partial_content_blocks(payload: dict) -> None:
                                cb2 = payload.get("contentBlocks") if isinstance(payload, dict) else None
                                sv2 = payload.get("schemaVersion") if isinstance(payload, dict) and isinstance(payload.get("schemaVersion"), str) else "2026-02-06"
                                if not isinstance(cb2, list) or not cb2:
                                    return
                                try:
                                    job.external_plan = {
                                        "schemaVersion": sv2,
                                        "contentBlocks": cb2,
                                        "mindmap": {"nodes": [], "edges": []},
                                        "_partial": "content_blocks",
                                    }
                                    job.updated_at_ms = _now_ms()
                                    session.add(job)
                                    session.commit()
                                    _persist_plan_content_blocks_artifacts(project_id=job.project_id, job_id=job.job_id, payload=payload, chain_type=chain_type)
                                except Exception:
                                    pass

                            request_sequence = 0

                            def _persist_request_event(event: dict) -> None:
                                nonlocal request_sequence
                                request_sequence += 1
                                try:
                                    _persist_plan_request_event(
                                        project_id=job.project_id,
                                        job_id=job.job_id,
                                        chain_type=chain_type,
                                        event=event,
                                        sequence=request_sequence,
                                    )
                                except Exception:
                                    pass

                            try:
                                return generate_plan(
                                    transcript=transcript,
                                    summaries=summaries_in,
                                    output_language=getattr(job, "output_language", None),
                                    analysis_style=normalize_style(get_app_setting(session, "analysis_style")),
                                    custom_prompt=get_app_setting(session, "analysis_custom_prompt"),
                                    cached_content_blocks=cached_blocks,
                                    on_content_blocks_ready=_persist_partial_content_blocks,
                                    on_mindmap_ready=lambda payload: _persist_plan_artifacts(project_id=job.project_id, job_id=job.job_id, payload=payload, chain_type=chain_type),
                                    on_request_ready=_persist_request_event,
                                    checkpoint=checkpoint,
                                )
                            except AnalyzeError as exc:
                                details = dict(exc.details or {})
                                if details.get("task") in {"plan_mindmap", "plan_content_blocks", "plan"}:
                                    try:
                                        _persist_plan_failure_trace(project_id=job.project_id, job_id=job.job_id, details=details, chain_type=chain_type)
                                    except Exception:
                                        pass
                                raise

                        if use_long:
                            job.stage = "chunk_summaries"
                            job.progress = max(job.progress or 0.0, 0.55)
                            job.updated_at_ms = _now_ms()
                            session.add(job)
                            session.commit()

                            _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="chunk_summaries started")
                            GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="status=running")
                            GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.55")

                            start_ts = time.perf_counter()
                            summaries = None
                            try:
                                summaries = ensure_chunk_summaries(
                                    project_id=project.project_id,
                                    job_id=job.job_id,
                                    transcript=transcript,
                                    transcript_meta=job.transcript_meta,
                                    output_language=getattr(job, "output_language", None),
                                    analysis_style=normalize_style(get_app_setting(session, "analysis_style")),
                                    custom_prompt=get_app_setting(session, "analysis_custom_prompt"),
                                    duration_ms=duration_ms,
                                )
                                _step_check_timeout(session=session, job=job, stage="analyze")
                                _step_check_stop(session=session, job=job, stage="analyze")
                            finally:
                                append_pipeline_timing(
                                    project_id=job.project_id,
                                    task_id=job.job_id,
                                    step="chunk_summaries",
                                    duration_ms=int(max(0.0, (time.perf_counter() - start_ts) * 1000.0)),
                                    status="ok",
                                )

                            try:
                                _persist_plan_chain_metadata(
                                    project_id=job.project_id,
                                    job_id=job.job_id,
                                    chain_type=chain_type,
                                    duration_ms=duration_ms,
                                    summaries_count=len(summaries or []),
                                )
                            except Exception:
                                pass

                            job.progress = max(job.progress or 0.0, 0.6)
                            job.updated_at_ms = _now_ms()
                            session.add(job)
                            session.commit()
                            _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message=f"chunk_summaries finished count={len(summaries or [])}")
                            GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="chunk_summaries=ready")
                            GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.6")

                            # Switch back to plan stage for reduce.
                            job.stage = "plan"
                            job.updated_at_ms = _now_ms()
                            session.add(job)
                            session.commit()

                            # IMPORTANT: When SSE is connected, the UI may rely on stage events rather than polling.
                            # Emit a stage update so the progress page can reflect that we're now in plan.
                            _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="plan started")
                            GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="status=running")
                            GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.6")

                            _step_check_timeout(session=session, job=job, stage="analyze")
                            _step_check_stop(session=session, job=job, stage="analyze")
                            with time_pipeline_step(project_id=job.project_id, task_id=job.job_id, step="plan"):
                                plan = _generate_plan_with_reuse(
                                    summaries_in=summaries,
                                    checkpoint=lambda: (
                                        _step_check_timeout(session=session, job=job, stage="analyze"),
                                        _step_check_stop(session=session, job=job, stage="analyze"),
                                    ),
                                )
                        else:
                            try:
                                _persist_plan_chain_metadata(
                                    project_id=job.project_id,
                                    job_id=job.job_id,
                                    chain_type=chain_type,
                                    duration_ms=duration_ms,
                                    summaries_count=0,
                                )
                            except Exception:
                                pass

                            _step_check_timeout(session=session, job=job, stage="analyze")
                            _step_check_stop(session=session, job=job, stage="analyze")
                            with time_pipeline_step(project_id=job.project_id, task_id=job.job_id, step="plan"):
                                plan = _generate_plan_with_reuse(
                                    summaries_in=None,
                                    checkpoint=lambda: (
                                        _step_check_timeout(session=session, job=job, stage="analyze"),
                                        _step_check_stop(session=session, job=job, stage="analyze"),
                                    ),
                                )

                        # Cache the validated plan for resumability (avoid re-calling LLM if later stages fail).
                        try:
                            job.external_plan = plan
                            job.updated_at_ms = _now_ms()
                            session.add(job)
                            session.commit()
                        except Exception:
                            pass

                    content_blocks = plan.get("contentBlocks") if isinstance(plan, dict) else None
                    mindmap = plan.get("mindmap") if isinstance(plan, dict) else None
                    if not isinstance(content_blocks, list) or not isinstance(mindmap, dict):
                        raise ValueError("plan output invalid")

                    # Backfill missing/zero highlight timestamps from the transcript
                    # (local LLMs often emit startMs=0, breaking MD/video jump links).
                    # Runs before snapshot/final persist so stored results carry real times.
                    try:
                        content_blocks = backfill_highlight_timestamps(content_blocks, job.transcript or {})
                    except Exception as _bf_exc:
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="warning",
                            message=f"highlight timestamp backfill failed: {_bf_exc}",
                        )

                    # Recoverability anchor: persist a renderable Result snapshot right after plan.
                    # This allows users to inspect LLM output even if later stages fail (e.g., ffmpeg keyframes).
                    try:
                        snapshot_asset_refs: list[dict] = []
                        video_asset_id = _ensure_source_video_asset(session=session, project=project)
                        if video_asset_id:
                            snapshot_asset_refs.append({"assetId": video_asset_id, "kind": "video"})

                            with time_pipeline_step(project_id=job.project_id, task_id=job.job_id, step="assemble_result.snapshot"):
                                result_id = assemble_result(
                                    session,
                                    project_id=project.project_id,
                                    content_blocks=content_blocks,
                                    mindmap=mindmap,
                                    asset_refs=snapshot_asset_refs,
                                    schema_version=plan.get("schemaVersion") if isinstance(plan.get("schemaVersion"), str) else "2026-02-06",
                                    pipeline_version=os.environ.get("PIPELINE_VERSION") or "0",
                                    analysis_style=normalize_style(get_app_setting(session, "analysis_style")),
                                    analysis_custom_prompt=get_app_setting(session, "analysis_custom_prompt"),
                                )
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="info",
                            message=f"result snapshot persisted result_id={result_id}",
                        )
                    except Exception as e:
                        # Non-fatal for the pipeline: if snapshot persistence fails, continue;
                        # final assemble_result will still attempt to persist.
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="warning",
                            message=f"result snapshot persist failed: {e}",
                        )

                    job.progress = max(job.progress or 0.0, 0.9)
                    job.updated_at_ms = _now_ms()
                    session.add(job)
                    session.commit()

                    # Incremental artifact: write summary + mindmap canvas as soon as
                    # plan completes, so operators can inspect LLM output even if a
                    # later stage (e.g. keyframes) fails. Best-effort; final
                    # auto-export overwrites with the result-final version.
                    try:
                        from core.external.obsidian_exporter import write_stage_artifacts

                        written = write_stage_artifacts(session, project=project, job=job, stage="plan")
                        if written:
                            _log(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage=job.stage,
                                level="info",
                                message=f"stage artifact plan ok files={len(written)}",
                            )
                    except Exception as e:
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="warning",
                            message=f"stage artifact plan failed: {e}",
                        )

                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="plan finished")
                    GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="plan=ready")
                    GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.9")
                    _step_succeed(session=session, job=job, stage="analyze")
                else:
                    _log(job_id=job.job_id, project_id=job.project_id, stage="plan", level="info", message="analyze skipped (already succeeded)")
                    cached_plan = getattr(job, "external_plan", None)
                    if not isinstance(cached_plan, dict) or not isinstance(cached_plan.get("contentBlocks"), list):
                        raise ValueError("analyze step succeeded but plan cache missing")
                    plan = cached_plan
                    content_blocks = plan.get("contentBlocks") if isinstance(plan, dict) else None
                    mindmap = plan.get("mindmap") if isinstance(plan, dict) else None
                    try:
                        content_blocks = backfill_highlight_timestamps(content_blocks, job.transcript or {})
                    except Exception as _bf_exc2:
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="warning",
                            message=f"highlight timestamp backfill failed: {_bf_exc2}",
                        )

                # ---- Keyframes (plan-driven) ----

                if _step_should_run(job, "extract_keyframes"):
                    _step_begin(
                        session=session,
                        job=job,
                        stage="extract_keyframes",
                        timeout_s=_step_timeout_for(session=session, stage="extract_keyframes"),
                        model=_llm_model_label(session=session),
                    )
                    if _abort_if_canceled(session=session, job=job, project_id=job.project_id, stage=job.stage):
                        return
                    job.stage = "keyframes"
                    job.progress = max(job.progress or 0.0, 0.96)
                    job.updated_at_ms = _now_ms()
                    session.add(job)
                    session.commit()

                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="extract_keyframes started")
                    GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="status=running")
                    GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.96")

                    times_ms: list[int] = []
                    for b in content_blocks:
                        if not isinstance(b, dict):
                            continue
                        hls = b.get("highlights")
                        if not isinstance(hls, list):
                            continue
                        for h in hls:
                            if not isinstance(h, dict):
                                continue
                            kf_single = h.get("keyframe")
                            if isinstance(kf_single, dict):
                                tm = kf_single.get("timeMs")
                                if isinstance(tm, int):
                                    times_ms.append(int(tm))

                            kfs = h.get("keyframes")
                            if isinstance(kfs, list):
                                for kf in kfs:
                                    if not isinstance(kf, dict):
                                        continue
                                    tm = kf.get("timeMs")
                                    if isinstance(tm, int):
                                        times_ms.append(int(tm))

                        with time_pipeline_step(project_id=job.project_id, task_id=job.job_id, step="keyframes.extract"):
                            keyframes_artifacts = extract_keyframes_at_times(
                                session=session,
                                project=project,
                                job_id=job.job_id,
                                times_ms=times_ms,
                                allow_skip_if_placeholder=True,
                                transcript_meta=job.transcript_meta,
                            )
                            _step_check_timeout(session=session, job=job, stage="extract_keyframes")
                            _step_check_stop(session=session, job=job, stage="extract_keyframes")

                    if _abort_if_canceled(session=session, job=job, project_id=job.project_id, stage="keyframes"):
                        return

                    # Backfill asset references into plan keyframes.
                    for b in content_blocks:
                        if not isinstance(b, dict):
                            continue
                        hls = b.get("highlights")
                        if not isinstance(hls, list):
                            continue
                        for h in hls:
                            if not isinstance(h, dict):
                                continue
                            # Backfill the legacy single keyframe too (keep in sync with keyframes list).
                            kf_single = h.get("keyframe")
                            if isinstance(kf_single, dict):
                                tm = kf_single.get("timeMs")
                                if isinstance(tm, int):
                                    info = keyframes_artifacts.keyframes_by_time.get(int(tm))
                                    if isinstance(info, dict):
                                        asset_id = info.get("assetId")
                                        if isinstance(asset_id, str) and asset_id:
                                            kf_single["assetId"] = asset_id
                                            kf_single["contentUrl"] = f"/api/v1/assets/{asset_id}/content"

                            kfs = h.get("keyframes")
                            if not isinstance(kfs, list):
                                continue
                            for kf in kfs:
                                if not isinstance(kf, dict):
                                    continue
                                tm = kf.get("timeMs")
                                if not isinstance(tm, int):
                                    continue
                                info = keyframes_artifacts.keyframes_by_time.get(int(tm))
                                if not isinstance(info, dict):
                                    continue
                                asset_id = info.get("assetId")
                                if isinstance(asset_id, str) and asset_id:
                                    kf["assetId"] = asset_id
                                    kf["contentUrl"] = f"/api/v1/assets/{asset_id}/content"

                            # Keep legacy `keyframe` aligned with first keyframes[] item if present.
                            if isinstance(h.get("keyframes"), list) and h.get("keyframes"):
                                first = h.get("keyframes")[0]
                                if isinstance(first, dict):
                                    h["keyframe"] = dict(first)

                    # ---- Optional: keyframe verify / fallback ----
                    verify_mode = get_verify_mode()
                    if verify_mode != "off":
                        if _abort_if_canceled(session=session, job=job, project_id=job.project_id, stage=job.stage):
                            return
                        job.stage = "keyframe_verify"
                        job.progress = max(job.progress or 0.0, 0.975)
                        job.updated_at_ms = _now_ms()
                        session.add(job)
                        session.commit()

                        _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message=f"keyframe_verify started mode={verify_mode}")
                        if verify_mode == "multimodal" and not (os.environ.get("KEYFRAME_VERIFY_MODE") or "").strip():
                            _log(
                                job_id=job.job_id,
                                project_id=job.project_id,
                                stage=job.stage,
                                level="info",
                                message="keyframe_verify default multimodal enabled; set KEYFRAME_VERIFY_MODE=off to disable or ocr for text-only models",
                            )
                        GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="status=running")
                        GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.975")

                        verify_duration_ms = project.duration_ms if isinstance(getattr(project, "duration_ms", None), int) and project.duration_ms else None
                        if verify_duration_ms is None:
                            verify_duration_ms = estimate_duration_ms(transcript=job.transcript or {}, transcript_meta=job.transcript_meta)
                        budget = get_verify_budget(duration_ms=verify_duration_ms)
                        verify_pass_state = VerifyPassState(requested_mode=verify_mode)
                        start_ts = time.perf_counter()
                        retry_times: list[int] = []
                        scheduled_highlight_ids: list[str] = []
                        initial_stats = None
                        retry_stats = None
                        try:
                            retry_times, scheduled_highlight_ids, initial_stats = verify_keyframes_initial(
                                session=session,
                                project_id=job.project_id,
                                job_id=job.job_id,
                                content_blocks=content_blocks,
                                output_language=getattr(job, "output_language", None),
                                mode=verify_mode,
                                budget=budget,
                                pass_state=verify_pass_state,
                            )

                            if retry_times:
                                more = extract_keyframes_at_times(
                                    session=session,
                                    project=project,
                                    job_id=job.job_id,
                                    times_ms=retry_times,
                                    allow_skip_if_placeholder=True,
                                    transcript_meta=job.transcript_meta,
                                )

                                keyframes_artifacts.asset_refs.extend(list(more.asset_refs or []))
                                keyframes_artifacts.keyframes_by_time.update(dict(more.keyframes_by_time or {}))

                                for b in content_blocks:
                                    if not isinstance(b, dict):
                                        continue
                                    hls = b.get("highlights")
                                    if not isinstance(hls, list):
                                        continue
                                    for h in hls:
                                        if not isinstance(h, dict):
                                            continue
                                        kfs = h.get("keyframes")
                                        if not isinstance(kfs, list):
                                            continue
                                        for kf in kfs:
                                            if not isinstance(kf, dict):
                                                continue
                                            tm = kf.get("timeMs")
                                            if not isinstance(tm, int):
                                                continue
                                            info = keyframes_artifacts.keyframes_by_time.get(int(tm))
                                            if not isinstance(info, dict):
                                                continue
                                            asset_id = info.get("assetId")
                                            if isinstance(asset_id, str) and asset_id:
                                                kf["assetId"] = asset_id
                                                kf["contentUrl"] = f"/api/v1/assets/{asset_id}/content"
                                        if isinstance(h.get("keyframes"), list) and h.get("keyframes"):
                                            first = h.get("keyframes")[0]
                                            if isinstance(first, dict):
                                                h["keyframe"] = dict(first)

                                eligible_ids = drop_retried_highlights_missing_asset(
                                    content_blocks=content_blocks,
                                    scheduled_highlight_ids=scheduled_highlight_ids,
                                    project_id=job.project_id,
                                    job_id=job.job_id,
                                    mode=verify_mode,
                                )
                                retry_stats = verify_keyframes_after_retry(
                                    session=session,
                                    project_id=job.project_id,
                                    job_id=job.job_id,
                                    content_blocks=content_blocks,
                                    output_language=getattr(job, "output_language", None),
                                    mode=verify_mode,
                                    retried_highlight_ids=eligible_ids,
                                    budget=budget,
                                    verify_used_job=initial_stats.verify_used_job if initial_stats else 0,
                                    pass_state=verify_pass_state,
                                )
                        finally:
                            append_pipeline_timing(
                                project_id=job.project_id,
                                task_id=job.job_id,
                                step="keyframe_verify",
                                duration_ms=int(max(0.0, (time.perf_counter() - start_ts) * 1000.0)),
                                status="ok",
                            )

                        _step_check_timeout(session=session, job=job, stage="extract_keyframes")
                        _step_check_stop(session=session, job=job, stage="extract_keyframes")
                        verified_count = initial_stats.verified_count if initial_stats else 0
                        dropped_count = (initial_stats.dropped_count if initial_stats else 0) + (
                            retry_stats.retried_dropped_count if retry_stats else 0
                        )
                        retried_kept = retry_stats.retried_kept_count if retry_stats else 0
                        retried_dropped = retry_stats.retried_dropped_count if retry_stats else 0

                        job.progress = max(job.progress or 0.0, 0.98)
                        job.updated_at_ms = _now_ms()
                        session.add(job)
                        session.commit()

                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="info",
                            message=(
                                f"keyframe_verify finished verified={verified_count} dropped={dropped_count} "
                                f"retry_scheduled={len(retry_times)} retried_kept={retried_kept} retried_dropped={retried_dropped} "
                                f"vision_unavailable={verify_pass_state.vision_unavailable}"
                            ),
                        )
                        GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="keyframe_verify=done")
                        GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.98")

                    # Persist the backfilled plan (keyframes now carry assetId /
                    # contentUrl). Without this, job.external_plan keeps the raw
                    # LLM plan whose keyframes have no assetId; any later rerun
                    # that skips extract_keyframes (transcribe / assemble_result
                    # rerun) would write assetId=None into Result and make
                    # /results/latest fail ResultDTO validation (500), causing
                    # the results page to flicker between views.
                    try:
                        _plan_for_cache = dict(plan)
                        _plan_for_cache["contentBlocks"] = content_blocks
                        job.external_plan = _plan_for_cache
                        job.updated_at_ms = _now_ms()
                        session.add(job)
                        session.commit()
                    except Exception as _kf_persist_exc:
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage=job.stage,
                            level="warning",
                            message=f"keyframe asset backfill persist failed: {_kf_persist_exc}",
                        )

                    _step_succeed(session=session, job=job, stage="extract_keyframes")
                else:
                    _log(job_id=job.job_id, project_id=job.project_id, stage="keyframes", level="info", message="extract_keyframes skipped (already succeeded)")
                    # Best-effort: backfill missing keyframe assetIds from assets
                    # already persisted for this project (legacy jobs whose plan
                    # cache predates the backfill persist), and drop keyframes
                    # that still have no asset so ResultDTO cannot 500.
                    _kf_dropped = _backfill_keyframe_assets_from_db(
                        session=session,
                        project_id=project.project_id,
                        content_blocks=content_blocks,
                    )
                    if _kf_dropped:
                        _log(
                            job_id=job.job_id,
                            project_id=job.project_id,
                            stage="keyframes",
                            level="warning",
                            message=f"extract_keyframes skipped; dropped {_kf_dropped} keyframes without assetId",
                        )
                    keyframes_artifacts = type("_KeyframeArtifacts", (), {
                        "asset_refs": _collect_plan_asset_refs({"contentBlocks": content_blocks}),
                        "keyframes_by_time": {},
                    })()

                # ---- Assemble Result ----

                if _step_should_run(job, "assemble_result"):
                    _step_begin(session=session, job=job, stage="assemble_result", timeout_s=_step_timeout_for(session=session, stage="assemble_result"))
                    if _abort_if_canceled(session=session, job=job, project_id=job.project_id, stage=job.stage):
                        return
                    job.stage = "assemble_result"
                    job.progress = max(job.progress or 0.0, 0.99)
                    job.updated_at_ms = _now_ms()
                    session.add(job)
                    session.commit()

                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="assemble_result started")
                    GLOBAL_JOB_EVENT_BUS.emit_state(job_id=job.job_id, project_id=job.project_id, stage=job.stage, message="status=running")
                    GLOBAL_JOB_EVENT_BUS.emit_progress(job_id=job.job_id, project_id=job.project_id, stage=job.stage, progress=job.progress, message="progress=0.99")

                    # Provide a playable source video asset to the frontend.
                    # This is derived from project.source_path (downloaded via yt-dlp for URL sources).
                    asset_refs = list(keyframes_artifacts.asset_refs or [])
                    video_asset_id = _ensure_source_video_asset(session=session, project=project)
                    if video_asset_id:
                        asset_refs.insert(0, {"assetId": video_asset_id, "kind": "video"})

                    # Finalize: update the existing snapshot Result (if present), else create a new one.
                    if result_id:
                        row = session.get(Result, result_id)
                        if row is None:
                            result_id = None

                    if result_id:
                        row = session.get(Result, result_id)
                        if row is None:
                            raise AssembleResultError("result_not_found", "Result does not exist")

                        now_ms = _now_ms()
                        row.content_blocks = content_blocks
                        row.mindmap = mindmap
                        row.asset_refs = asset_refs or []
                        row.updated_at_ms = now_ms
                        # Record the analysis style used so exports can annotate it.
                        try:
                            _style_now = get_app_setting(session, "analysis_style")
                            _custom_now = get_app_setting(session, "analysis_custom_prompt")
                            _note_json = dict(row.note_json or {})
                            _note_json["analysisStyle"] = _style_now or ""
                            _note_json["analysisCustomPrompt"] = _custom_now or ""
                            row.note_json = _note_json
                        except Exception:
                            pass
                        flag_modified(row, "content_blocks")
                        flag_modified(row, "mindmap")
                        flag_modified(row, "asset_refs")
                        flag_modified(row, "note_json")
                        project.latest_result_id = result_id
                        project.updated_at_ms = now_ms
                        session.add(project)
                        session.commit()
                    else:
                            with time_pipeline_step(project_id=job.project_id, task_id=job.job_id, step="assemble_result.final"):
                                assemble_result(
                                    session,
                                    project_id=project.project_id,
                                    content_blocks=content_blocks,
                                    mindmap=mindmap,
                                    asset_refs=asset_refs,
                                    schema_version=plan.get("schemaVersion") if isinstance(plan.get("schemaVersion"), str) else "2026-02-06",
                                    pipeline_version=os.environ.get("PIPELINE_VERSION") or "0",
                                    analysis_style=normalize_style(get_app_setting(session, "analysis_style")),
                                    analysis_custom_prompt=get_app_setting(session, "analysis_custom_prompt"),
                                )

                    _step_check_timeout(session=session, job=job, stage="assemble_result")
                    _step_check_stop(session=session, job=job, stage="assemble_result")
                    _log(job_id=job.job_id, project_id=job.project_id, stage=job.stage, level="info", message="assemble_result finished")
                    _step_succeed(session=session, job=job, stage="assemble_result")
                else:
                    _log(job_id=job.job_id, project_id=job.project_id, stage="assemble_result", level="info", message="assemble_result skipped (already succeeded)")

            except StepTimeoutError as e:
                error = {
                    "code": ErrorCode.JOB_STAGE_FAILED,
                    "message": f"step timeout after {int(e.timeout_s)}s",
                    "details": {"reason": "timeout", "stage": e.stage},
                }
                _step_fail(session=session, job=job, stage=e.stage, error=error, timeout=True)
                mark_job_failed(session, job_id=job.job_id, now_ms=_now_ms(), error=error)
                session.commit()

                GLOBAL_JOB_EVENT_BUS.emit_state(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    message="status=failed",
                )

                _log(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    level="error",
                    message=f"job failed due to step timeout stage={e.stage} timeout_s={int(e.timeout_s)}",
                )
                return

            except StepStoppedError as e:
                # User requested stopping this running step. Clear the pending
                # stop flag, mark the step failed (reason=stopped_by_user) and
                # fail the job so the step card shows a red X with a Retry
                # button. Downstream artifacts already produced are kept; a
                # rerun of this step (and downstream) regenerates them.
                error = {
                    "code": ErrorCode.JOB_STAGE_FAILED,
                    "message": "step stopped by user",
                    "details": {"reason": "stopped_by_user", "stage": e.stage},
                }
                steps = dict(job.steps) if isinstance(job.steps, dict) else {}
                rec = steps.get(e.stage)
                if isinstance(rec, dict):
                    rec.pop("stopRequested", None)
                job.steps = steps
                flag_modified(job, "steps")
                session.add(job)
                session.commit()

                _step_fail(session=session, job=job, stage=e.stage, error=error)
                mark_job_failed(session, job_id=job.job_id, now_ms=_now_ms(), error=error)
                session.commit()

                GLOBAL_JOB_EVENT_BUS.emit_state(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    message="status=failed",
                )

                _log(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    level="info",
                    message=f"job failed because step was stopped by user stage={e.stage}",
                )
                return

            except ValueError as e:
                error = (
                    map_transcribe_error(e)
                    if job.stage == "speech_to_text"
                    else map_keyframes_error(e)
                    if job.stage == "keyframes"
                    else {
                        "code": ErrorCode.JOB_STAGE_FAILED,
                        "message": str(e),
                        "details": {"reason": "invalid_input"},
                    }
                )
                _step_fail(session=session, job=job, stage=_public_stage_for(job.stage), error=error)
                mark_job_failed(session, job_id=job.job_id, now_ms=_now_ms(), error=error)
                session.commit()

                GLOBAL_JOB_EVENT_BUS.emit_state(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    message="status=failed",
                )

                _log(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    level="error",
                    message=(
                        f"job failed code={error.get('code')} message={error.get('message')} "
                        f"details={_compact_json(error.get('details'))}"
                    ),
                )
                return
            except Exception as e:
                if job.stage == "speech_to_text":
                    error = map_transcribe_error(e)
                elif job.stage == "keyframes":
                    error = map_keyframes_error(e)
                elif job.stage == "assemble_result" and isinstance(e, AssembleResultError):
                    error = {"code": ErrorCode.JOB_STAGE_FAILED, "message": str(e), "details": {"reason": e.kind}}
                elif job.stage in {"plan", "highlights", "mindmap", "chunk_summaries", "keyframe_verify"} and isinstance(e, AnalyzeError):
                    error = e.to_error()
                else:
                    error = {"code": ErrorCode.JOB_STAGE_FAILED, "message": str(e), "details": {"reason": "unexpected"}}
                _step_fail(session=session, job=job, stage=_public_stage_for(job.stage), error=error)
                mark_job_failed(session, job_id=job.job_id, now_ms=_now_ms(), error=error)
                session.commit()

                GLOBAL_JOB_EVENT_BUS.emit_state(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    message="status=failed",
                )

                _log(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    stage=job.stage,
                    level="error",
                    message=(
                        f"job failed code={error.get('code')} message={error.get('message')} "
                        f"details={_compact_json(error.get('details'))}"
                    ),
                )
                return

        # Mark succeeded after pipeline steps.
        SessionLocal = get_sessionmaker()
        with SessionLocal() as session:
            j = session.get(Job, job_id)
            if j is None:
                return
            # Do NOT overwrite user-initiated cancellation.
            if j.status == "canceled":
                j.lease_expires_at_ms = None
                j.claimed_by = None
                j.claim_token = None
                j.updated_at_ms = _now_ms()
                _normalize_running_steps_for_terminal_status(
                    job=j,
                    final_status="failed",
                    now_ms=_now_ms(),
                )
                session.add(j)
                session.commit()
                return

            mark_job_succeeded(session, job_id=job_id, now_ms=_now_ms())
            session.commit()

            # Auto-export transcript + AI summary to the Obsidian vault.
            # Best-effort: an export failure must never fail the job.
            try:
                project_row = session.get(Project, project_id)
                if project_row is not None and getattr(project_row, "latest_result_id", None):
                    from core.external.obsidian_exporter import auto_export_analysis_to_obsidian

                    exported = auto_export_analysis_to_obsidian(
                        session,
                        project=project_row,
                        job=j,
                    )
                    if exported:
                        _log(
                            job_id=job_id,
                            project_id=project_id,
                            stage="assemble_result",
                            level="info",
                            message=f"obsidian auto-export ok files={exported}",
                        )
            except Exception as e:  # pragma: no cover - best-effort
                _log(
                    job_id=job_id,
                    project_id=project_id,
                    stage="assemble_result",
                    level="warning",
                    message=f"obsidian auto-export failed: {e}",
                )

        GLOBAL_JOB_EVENT_BUS.emit_state(
            job_id=job_id,
            project_id=project_id,
            stage="assemble_result",
            message="status=succeeded",
        )

        GLOBAL_JOB_EVENT_BUS.emit_progress(
            job_id=job_id,
            project_id=project_id,
            stage="assemble_result",
            progress=1.0,
            message="progress=1.0",
        )

        _log(job_id=job_id, project_id=project_id, stage="assemble_result", level="info", message="job succeeded")


class WorkerService:
    def __init__(self, *, config: WorkerConfig, processor: JobProcessor | None = None):
        self._config = config
        self._worker_id = f"worker-{uuid.uuid4()}"
        self._processor: JobProcessor = processor or PipelineJobProcessor()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if not self._config.enabled:
            logger.warning("Worker disabled (WORKER_ENABLE=0) - jobs will remain queued")
            return

        logger.info(
            "Worker starting: worker_id=%s max_concurrent_jobs=%s poll_interval_ms=%s lease_ms=%s",
            self._worker_id,
            self._config.max_concurrent_jobs,
            self._config.poll_interval_ms,
            self._config.lease_ms,
        )

        # Restart recovery: requeue running jobs (best-effort).
        SessionLocal = get_sessionmaker()
        with SessionLocal() as session:
            requeue_running_jobs(session, now_ms=_now_ms(), reason="startup")
            session.commit()

        self._task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_forever(self) -> None:
        while not self._stop_event.is_set():
            claimed = worker_tick(
                worker_id=self._worker_id,
                max_concurrent_jobs=self._config.max_concurrent_jobs,
                lease_ms=self._config.lease_ms,
            )

            # Fire-and-forget processors; DB status is already running.
            for job_id, project_id in claimed:
                asyncio.create_task(self._run_one(job_id=job_id, project_id=project_id))

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._config.poll_interval_ms / 1000)
            except TimeoutError:
                continue

    async def _run_one(self, *, job_id: str, project_id: str) -> None:
        try:
            await self._processor.process(job_id=job_id, project_id=project_id)
        except Exception as e:  # pragma: no cover
            SessionLocal = get_sessionmaker()
            with SessionLocal() as session:
                mark_job_failed(
                    session,
                    job_id=job_id,
                    now_ms=_now_ms(),
                    error={"code": "JOB_STAGE_FAILED", "message": str(e)},
                )
                session.commit()

            GLOBAL_JOB_EVENT_BUS.emit_state(
                job_id=job_id,
                project_id=project_id,
                stage="ingest",
                message="status=failed",
            )
