from __future__ import annotations

import mimetypes
import uuid
from collections.abc import Iterator
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.contracts.error_codes import ErrorCode
from core.contracts.error_envelope import build_error_envelope
from core.db.models.asset import Asset
from core.db.models.project import Project
from core.db.repositories.app_settings import get_app_setting
from core.db.repositories.assets import get_asset_by_id
from core.db.session import get_db_session
from core.schemas.assets import AssetDTO
from core.storage.safe_paths import PathTraversalBlockedError, resolve_under_data_dir


def _safe_name(name: str) -> str:
    """Sanitize a string for use as a directory name.

    Must produce the same output as transcribe_real._safe_dir_name so
    the vault search path matches the download directory.
    """
    safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in name).strip()
    return safe[:80].rstrip(" .") or "untitled"


def _resolve_vault_file(session: Session, project_id: str, filename: str) -> Path | None:
    """Try to find a video asset file in the Obsidian vault.

    Returns the absolute path if found, None otherwise.
    """
    vault_path = get_app_setting(session, "obsidian_vault_path")
    if not vault_path:
        return None

    project = session.get(Project, project_id)
    if project is None or not project.title:
        return None

    safe_dir = _safe_name(project.title)
    search_root = Path(vault_path) / safe_dir / "videos"
    if not search_root.is_dir():
        return None

    # rglob: the file may be under any job_id subdirectory.
    for candidate in search_root.rglob(filename):
        if candidate.is_file():
            return candidate
    return None


router = APIRouter(tags=["assets"])


def _parse_single_range_header(value: str, *, size: int) -> tuple[int, int] | None:
	"""Parse a single HTTP Range header (bytes=start-end).

	Returns (start, end) inclusive, or None if invalid/unsupported.
	"""

	value = (value or "").strip().lower()
	if not value.startswith("bytes="):
		return None

	# We only support a single range.
	if "," in value:
		return None

	spec = value[len("bytes=") :].strip()
	if not spec or "-" not in spec:
		return None

	start_s, end_s = spec.split("-", 1)
	start_s = start_s.strip()
	end_s = end_s.strip()

	# bytes=-N (suffix range)
	if start_s == "":
		try:
			suffix = int(end_s)
		except Exception:
			return None
		if suffix <= 0:
			return None
		if suffix >= size:
			return (0, max(0, size - 1))
		return (size - suffix, size - 1)

	try:
		start = int(start_s)
	except Exception:
		return None

	if start < 0 or start >= size:
		return None

	# bytes=start- (open ended)
	if end_s == "":
		return (start, size - 1)

	try:
		end = int(end_s)
	except Exception:
		return None

	if end < start:
		return None
	end = min(end, size - 1)
	return (start, end)


def _iter_file_range(*, abs_path, start: int, end: int, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
	remaining = end - start + 1
	with abs_path.open("rb") as f:
		f.seek(start)
		while remaining > 0:
			chunk = f.read(min(chunk_size, remaining))
			if not chunk:
				return
			remaining -= len(chunk)
			yield chunk


def _to_asset_dto(asset: Asset) -> AssetDTO:
	return AssetDTO(
		assetId=asset.asset_id,
		projectId=asset.project_id,
		kind=asset.kind,
		origin=asset.origin,
		mimeType=asset.mime_type,
		sizeBytes=None,
		width=asset.width,
		height=asset.height,
		chapterId=asset.chapter_id,
		timeMs=asset.time_ms,
		createdAtMs=asset.created_at_ms,
		contentUrl=f"/api/v1/assets/{asset.asset_id}/content",
	)


def _ensure_project_video_asset(session: Session, project: Project) -> Asset | None:
	"""Best-effort: register the project's source media as a video Asset.

	Analysis may fail after transcription (e.g. plan upstream 404), so the
	frontend still needs a playable video to scrub by timestamp. This mirrors
	worker_loop._ensure_source_video_asset but is callable from the API layer.
	"""

	rel = project.source_path
	if not isinstance(rel, str) or not rel:
		return None

	existing = (
		session.execute(
			select(Asset).where(
				Asset.project_id == project.project_id,
				Asset.kind == "video",
				Asset.file_path == rel,
			)
		)
		.scalar_one_or_none()
	)
	if existing is not None:
		return existing

	mime, _ = mimetypes.guess_type(rel)
	if not mime:
		mime = "video/mp4"

	now_ms = int(__import__("time").time() * 1000)
	asset = Asset(
		asset_id=str(uuid.uuid4()),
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
	session.add(asset)
	session.commit()
	return asset


@router.get("/projects/{projectId}/video-asset", response_model=AssetDTO)
def get_project_video_asset(projectId: str, request: Request, session: Session = Depends(get_db_session)):
	"""Return the project's source video asset, lazily registering it if needed.

	Works even when the analysis pipeline failed after transcription, so users
	can still play the video and jump to timestamps from the transcript.
	"""

	project = session.get(Project, projectId)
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

	asset = _ensure_project_video_asset(session, project)
	if asset is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.ASSET_NOT_FOUND,
				message="No source video available for this project",
				details={"projectId": projectId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	dto = _to_asset_dto(asset)
	try:
		abs_path = resolve_under_data_dir(asset.file_path) if asset.file_path else None
		if abs_path is not None and abs_path.is_file():
			dto.sizeBytes = abs_path.stat().st_size
	except PathTraversalBlockedError:
		dto.sizeBytes = None

	# Fallback: video may live in Obsidian vault (URL -> vault download).
	if dto.sizeBytes is None and asset.file_path:
		vault_file = _resolve_vault_file(session, projectId, asset.file_path)
		if vault_file is not None and vault_file.is_file():
			dto.sizeBytes = vault_file.stat().st_size

	return dto


@router.get("/assets/{assetId}", response_model=AssetDTO)
def get_asset(assetId: str, request: Request, session: Session = Depends(get_db_session)):
	asset = get_asset_by_id(session, assetId)
	if asset is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.ASSET_NOT_FOUND,
				message="Asset does not exist",
				details={"assetId": assetId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	size_bytes: int | None = None
	if asset.file_path:
		try:
			abs_path = resolve_under_data_dir(asset.file_path)
			if abs_path.exists() and abs_path.is_file():
				size_bytes = abs_path.stat().st_size
		except PathTraversalBlockedError:
			size_bytes = None

		# Fallback: video may be in Obsidian vault (URL -> vault download).
		if size_bytes is None:
			vault_file = _resolve_vault_file(session, asset.project_id, asset.file_path)
			if vault_file is not None and vault_file.is_file():
				size_bytes = vault_file.stat().st_size

	return AssetDTO(
		assetId=asset.asset_id,
		projectId=asset.project_id,
		kind=asset.kind,
		origin=asset.origin,
		mimeType=asset.mime_type,
		sizeBytes=size_bytes,
		width=asset.width,
		height=asset.height,
		chapterId=asset.chapter_id,
		timeMs=asset.time_ms,
		createdAtMs=asset.created_at_ms,
		contentUrl=f"/api/v1/assets/{asset.asset_id}/content",
	)


@router.get("/assets/{assetId}/content")
def get_asset_content(assetId: str, request: Request, session: Session = Depends(get_db_session)):
	asset = get_asset_by_id(session, assetId)
	if asset is None:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.ASSET_NOT_FOUND,
				message="Asset does not exist",
				details={"assetId": assetId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	if not asset.file_path:
		return JSONResponse(
			status_code=404,
			content=build_error_envelope(
				code=ErrorCode.ASSET_NOT_FOUND,
				message="Asset content unavailable",
				details={"assetId": assetId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	try:
		abs_path = resolve_under_data_dir(asset.file_path)
	except PathTraversalBlockedError:
		return JSONResponse(
			status_code=400,
			content=build_error_envelope(
				code=ErrorCode.PATH_TRAVERSAL_BLOCKED,
				message="Unsafe asset path",
				details={"assetId": assetId},
				request_id=getattr(request.state, "request_id", None),
			),
		)

	if not abs_path.exists() or not abs_path.is_file():
		# Fallback: video may be in Obsidian vault (URL source downloads).
		vault_path = _resolve_vault_file(session, asset.project_id, asset.file_path)
		if vault_path is not None and vault_path.is_file():
			abs_path = vault_path
		else:
			return JSONResponse(
				status_code=404,
				content=build_error_envelope(
					code=ErrorCode.ASSET_NOT_FOUND,
					message="Asset content unavailable",
					details={"assetId": assetId},
					request_id=getattr(request.state, "request_id", None),
				),
			)

	size = abs_path.stat().st_size
	mime = asset.mime_type or "application/octet-stream"

	range_header = request.headers.get("range")
	byte_range = _parse_single_range_header(range_header or "", size=size) if range_header else None

	headers = {"Accept-Ranges": "bytes"}
	if byte_range is None:
		return StreamingResponse(
			_iter_file_range(abs_path=abs_path, start=0, end=max(0, size - 1)),
			media_type=mime,
			headers=headers,
		)

	start, end = byte_range
	headers.update(
		{
			"Content-Range": f"bytes {start}-{end}/{size}",
			"Content-Length": str(end - start + 1),
		}
	)
	return StreamingResponse(
		_iter_file_range(abs_path=abs_path, start=start, end=end),
		status_code=206,
		media_type=mime,
		headers=headers,
	)
