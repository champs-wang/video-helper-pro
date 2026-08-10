from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.db.models.project import Project
from core.db.session import get_data_dir
from core.storage.safe_paths import PathTraversalBlockedError, resolve_under_data_dir


@dataclass(frozen=True)
class MediaSourcePlan:
	"""Plan how to obtain a media file for a project.

	- For uploads, the media is already present at project.source_path.
	- For URL sources, the media may need to be downloaded (yt-dlp) to a stable
	  location under DATA_DIR/<projectId>/downloads/.
	"""

	kind: str  # "upload" | "url"
	source_type: str
	project_id: str
	source_url: str | None
	media_rel_path: str | None
	media_abs_path: Path | None
	requires_download: bool
	download_dir_abs: Path | None


_URL_SOURCE_TYPES: set[str] = {"youtube", "bilibili", "url"}


def plan_media_source(project: Project, download_base_dir: str | None = None) -> MediaSourcePlan:
	"""Return a plan for locating/downloading the project's media file.

	If download_base_dir is set, URL downloads go directly into that
	directory (no 'downloads' subdirectory), instead of DATA_DIR/<project_id>.

	Raises ValueError / PathTraversalBlockedError when the project source fields
	are inconsistent.
	"""

	source_type = (project.source_type or "").strip().lower()
	project_id = project.project_id

	if source_type == "upload":
		rel = project.source_path
		if not isinstance(rel, str) or not rel:
			raise ValueError("upload project requires source_path")
		abs_path = resolve_under_data_dir(rel)
		return MediaSourcePlan(
			kind="upload",
			source_type=source_type,
			project_id=project_id,
			source_url=None,
			media_rel_path=rel,
			media_abs_path=abs_path,
			requires_download=False,
			download_dir_abs=None,
		)

	if source_type in _URL_SOURCE_TYPES:
		url = project.source_url
		if not isinstance(url, str) or not url:
			raise ValueError("url project requires source_url")

		# Always re-download for URL projects.
		# project.source_path is a project-level field that may point to a
		# stale video from a previous job or a different source URL.  For
		# correctness, every job run must download its own media.
		rel: str | None = None
		abs_path: Path | None = None
		requires_download = True

		if download_base_dir:
			download_dir = Path(download_base_dir).resolve()
			base = Path(download_base_dir).resolve()
		else:
			download_dir = (get_data_dir() / project_id / "downloads").resolve()
			base = get_data_dir().resolve()
		# Ensure download_dir remains under its base directory.
		if not download_dir.is_relative_to(base):
			raise PathTraversalBlockedError("download_dir escapes base directory")

		return MediaSourcePlan(
			kind="url",
			source_type=source_type,
			project_id=project_id,
			source_url=url,
			media_rel_path=rel,
			media_abs_path=abs_path,
			requires_download=requires_download,
			download_dir_abs=download_dir,
		)

	raise ValueError("unsupported project.source_type")
