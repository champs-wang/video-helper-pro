from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.contracts.error_codes import ErrorCode
from core.contracts.error_envelope import build_error_envelope
from core.db.models.job import Job
from core.db.repositories.projects import get_project_by_id
from core.db.repositories.results import get_result_by_id
from core.db.session import get_data_dir, get_db_session
from core.schemas.results import ResultDTO


router = APIRouter(tags=["results"])


def _sanitize_content_blocks(content_blocks: list[dict]) -> list[dict]:
	"""Defensive cleanup before ResultDTO validation.

	Legacy results may contain keyframe entries with assetId=None (e.g. the
	extract_keyframes stage produced placeholders that never got backfilled).
	ResultDTO requires assetId: str, so such entries crash the endpoint with
	500 and make the results page flicker between views. Drop them here so
	the latest result stays readable regardless of historical data.
	"""
	if not isinstance(content_blocks, list):
		return content_blocks
	sanitized = []
	for block in content_blocks:
		if not isinstance(block, dict):
			sanitized.append(block)
			continue
		block = dict(block)
		highlights = block.get("highlights")
		if isinstance(highlights, list):
			cleaned_highlights = []
			for h in highlights:
				h = dict(h)
				kfs = h.get("keyframes")
				if isinstance(kfs, list):
					keep = [kf for kf in kfs if isinstance(kf, dict) and kf.get("assetId")]
					h["keyframes"] = keep if keep else None
				cleaned_highlights.append(h)
			block["highlights"] = cleaned_highlights
		sanitized.append(block)
	return sanitized


@router.get("/projects/{projectId}/results/latest", response_model=ResultDTO)
def get_latest_result(projectId: str, request: Request, session: Session = Depends(get_db_session)):
	project = get_project_by_id(session, projectId)
	if project is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.PROJECT_NOT_FOUND,
				message="Project does not exist",
				details={"projectId": projectId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	if not project.latest_result_id:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.RESULT_NOT_FOUND,
				message="Result does not exist",
				details={"projectId": projectId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	result = get_result_by_id(session, project.latest_result_id)
	if result is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.RESULT_NOT_FOUND,
				message="Result does not exist",
				details={"projectId": projectId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	return ResultDTO(
		resultId=result.result_id,
		projectId=result.project_id,
		schemaVersion=result.schema_version,
		pipelineVersion=result.pipeline_version,
		createdAtMs=result.created_at_ms,
		contentBlocks=_sanitize_content_blocks(result.content_blocks),
		mindmap=result.mindmap,
		assetRefs=result.asset_refs,
	)


# ── Transcription ────────────────────────────────────────────────────────────

class TranscriptionSegmentDTO(BaseModel):
	segmentId: str
	blockIdx: int
	highlightIdx: int
	text: str
	startMs: int
	endMs: int


class TranscriptionDTO(BaseModel):
	projectId: str
	segments: list[TranscriptionSegmentDTO]


@router.get("/projects/{projectId}/results/latest/transcription", response_model=TranscriptionDTO)
def get_transcription(projectId: str, request: Request, session: Session = Depends(get_db_session)):
	project = get_project_by_id(session, projectId)
	if project is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.PROJECT_NOT_FOUND,
				message="Project does not exist",
				details={"projectId": projectId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	segments: list[TranscriptionSegmentDTO] = []

	# Prefer raw per-sentence transcript from the latest job (stored in DB or
	# recoverable from artifacts/transcript.json), falling back to highlights.
	# This works even when the analysis pipeline failed after transcription
	# (e.g. plan upstream 404), so users can still scrub the video by timestamp.
	job = session.execute(
		select(Job)
		.where(Job.project_id == projectId)
		.order_by(Job.created_at_ms.desc())
		.limit(1)
	).scalar_one_or_none()
	transcript = job.transcript if job is not None else None
	if not isinstance(transcript, dict) and job is not None and job.transcript_ref:
		# Fallback: read raw per-sentence transcript from artifacts/transcript.json.
		try:
			data_dir = get_data_dir().resolve()
			ref = Path(job.transcript_ref)
			ref_path = (data_dir / ref).resolve() if not ref.is_absolute() else ref
			if ref_path.is_relative_to(data_dir) and ref_path.is_file():
				raw = ref_path.read_text(encoding="utf-8")
				parsed = json.loads(raw)
				if isinstance(parsed, dict):
					transcript = parsed
		except Exception:
			transcript = None
	if isinstance(transcript, dict):
		raw_segments = transcript.get("segments")
		if isinstance(raw_segments, list):
			for idx, seg in enumerate(raw_segments):
				if not isinstance(seg, dict):
					continue
				segments.append(TranscriptionSegmentDTO(
					segmentId=seg.get("id") or f"seg_{idx}",
					blockIdx=0,
					highlightIdx=idx,
					text=seg.get("text", ""),
					startMs=int(seg.get("startMs", seg.get("start", 0)) or 0),
					endMs=int(seg.get("endMs", seg.get("end", 0)) or 0),
				))

	if segments:
		return TranscriptionDTO(projectId=projectId, segments=segments)

	# No raw transcript yet: fall back to highlight snippets from the latest
	# result if one exists (analysis pipeline may still be running).
	result = get_result_by_id(session, project.latest_result_id) if project.latest_result_id else None
	if result is not None:
		for block_idx, block in enumerate(result.content_blocks or []):
			block_id = block.get("blockId", "")
			for hl_idx, hl in enumerate(block.get("highlights", [])):
				segments.append(TranscriptionSegmentDTO(
					segmentId=hl.get("highlightId", f"{block_id}_hl{hl_idx}"),
					blockIdx=block_idx,
					highlightIdx=hl.get("idx", hl_idx),
					text=hl.get("text", ""),
					startMs=hl.get("startMs", 0),
					endMs=hl.get("endMs", 0),
				))

	return TranscriptionDTO(projectId=projectId, segments=segments)


class ExportObsidianRequestDTO(BaseModel):
	projectId: str
	resultId: str | None = None
	projectTitle: str | None = None
	sourceUrl: str | None = None


class ExportObsidianResponseDTO(BaseModel):
	ok: bool
	path: str | None = None
	message: str | None = None


@router.post("/results/export-obsidian", response_model=ExportObsidianResponseDTO)
def export_obsidian(
	body: ExportObsidianRequestDTO,
	request: Request,
	session: Session = Depends(get_db_session),
):
	from core.external.obsidian_exporter import export_to_obsidian

	project = get_project_by_id(session, body.projectId)
	if project is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.PROJECT_NOT_FOUND,
				message="Project does not exist",
				details={"projectId": body.projectId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	result_id = body.resultId or project.latest_result_id
	if not result_id:
		return ExportObsidianResponseDTO(ok=False, message="No result available for this project.")

	dest = export_to_obsidian(
		session,
		result_id=result_id,
		project_title=body.projectTitle or project.title or body.projectId,
		source_url=body.sourceUrl or project.source_url or "",
	)

	if dest is None:
		return ExportObsidianResponseDTO(
			ok=False,
			message="Export failed. Check vault path is configured and directory exists.",
		)

	return ExportObsidianResponseDTO(ok=True, path=dest)
