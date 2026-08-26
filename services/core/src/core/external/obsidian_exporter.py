"""Export analysis results to Obsidian vault as markdown files."""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from core.asr.runtime import asr_runtime_for_jobs
from core.app.pipeline.llm_plan import backfill_highlight_timestamps
from core.db.models.asset import Asset
from core.db.models.job import Job
from core.db.models.project import Project
from core.db.repositories.app_settings import get_app_setting
from core.db.repositories.results import get_result_by_id
from core.db.models.result import Result
from core.storage.safe_paths import PathTraversalBlockedError, resolve_under_data_dir
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def _md_link(title: str, url: str) -> str:
    return f"[{title}]({url})"


def safe_title(title: str) -> str:
    """Sanitize a project title for use as an Obsidian file/dir name.

    Single source of truth for the safe_title convention: keep unicode
    alnum + "._- ", replace everything else with "_", trim, cap at 80 chars.
    transcribe_real._safe_dir_name must stay in sync with this logic so
    videos and markdown files land under the same project directory.
    """
    safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in title).strip()
    safe = safe[:80].rstrip(" .") or "untitled"
    return safe


def _format_timestamp(ms: float | int) -> str:
    total_seconds = int(ms / 1000)
    m, s = divmod(total_seconds, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# Video suffixes a downloaded source file may have (yt-dlp picks mp4/webm/mkv
# depending on the source; the file itself is named with a millisecond-precision
# timestamp like 20260804143052123.mp4, not source.mp4).
_VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".ts"}


def _resolve_local_video(
    session: Session,
    *,
    result,
    project=None,
    job=None,
    safe_name: str | None = None,
) -> Path | None:
    """Resolve the absolute path of the project's local source video.

    The video is normally registered as a kind="video" Asset referenced by
    result.asset_refs. Depending on how the project was ingested, the
    asset's file_path may be:
      - relative to DATA_DIR (uploads / DATA_DIR downloads), or
      - relative to the vault's videos dir, e.g. "source.mp4".

    Candidate bases are tried in order; the first existing file wins.
    Returns None when no local video can be located (graceful fallback).
    """
    if safe_name is None:
        title = getattr(project, "title", None) or ""
        safe_name = safe_title(title) if title else None

    # Collect candidate relative paths (asset refs first, then source_path).
    rel_candidates: list[str] = []
    asset_refs = _as_json_list(getattr(result, "asset_refs", None))
    for ref in asset_refs:
        if not isinstance(ref, dict):
            continue
        if ref.get("kind") != "video":
            continue
        asset_id = ref.get("assetId")
        if not asset_id:
            continue
        asset = session.get(Asset, asset_id)
        if asset is not None and asset.file_path:
            rel_candidates.append(asset.file_path)

    source_path = getattr(project, "source_path", None)
    if source_path:
        rel_candidates.append(source_path)

    seen: set[str] = set()
    unique = [p for p in rel_candidates if not (p in seen or seen.add(p))]
    if not unique:
        return None

    obsidian_vault_path = get_app_setting(session, "obsidian_vault_path")

    for rel in unique:
        rel_p = Path(rel)
        # DATA_DIR candidate (relative only).
        if not rel_p.is_absolute():
            try:
                cand = resolve_under_data_dir(rel_p)
            except PathTraversalBlockedError:
                cand = None
            if cand is not None and cand.is_file():
                return cand
        # Vault videos candidate (video is downloaded straight into the vault
        # so Obsidian can resolve it; out-of-vault storage is not used).
        # Downloads land directly under vault/<safe>/videos/ (no job_id
        # subdirectory since the UUID-dir removal); historical jobs may still
        # have videos/<job_id>/, so try the videos dir first, then the job_id
        # subdirectory.
        base = Path(obsidian_vault_path) / safe_name / "videos" if obsidian_vault_path and safe_name else None
        if base is not None:
            job_id = getattr(job, "job_id", None)
            cand_bases = [base]
            if job_id:
                cand_bases.append(base / job_id)
            for cand_base in cand_bases:
                try:
                    cand = (cand_base / rel_p).resolve()
                except OSError:
                    cand = None
                if cand is not None and cand.is_file():
                    return cand

    # Fallback: scan for a downloaded video under the vault videos dir.
    # Matches both the historical source.* naming and the current
    # millisecond-timestamp naming (e.g. 20260804143052123.mp4).
    if safe_name:
        base = Path(obsidian_vault_path) / safe_name / "videos" if obsidian_vault_path and safe_name else None
        if base is not None and base.is_dir():
            job_id = getattr(job, "job_id", None)
            roots = [base]
            if job_id:
                roots.append(base / job_id)
            for root in roots:
                if not root.is_dir():
                    continue
                for p in sorted(root.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
                    if p.is_file() and p.suffix.lower() in _VIDEO_EXTS and not p.name.endswith(".part"):
                        return p.resolve()
    return None


def _obsidian_vault_root(vault_dir: Path) -> Path:
    """Find the real Obsidian vault root by walking up to the .obsidian marker.

    obsidian_vault_path may point at the vault root itself or at a nested
    subfolder (e.g. "我的知识库/视频笔记"). Obsidian resolves wikilinks
    relative to the actual vault root, so links must be built against that
    root, not the configured export folder.
    """
    cur = Path(vault_dir).resolve()
    for _ in range(10):
        if (cur / ".obsidian").is_dir():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return Path(vault_dir).resolve()


def _ensure_video_in_vault(video_abs: Path | None, vault_dir: Path, safe_title: str) -> Path | None:
    """Return the video path as a vault-local file, copying it if needed.

    Obsidian only resolves wikilinks for files inside the vault, so when the
    source video lives outside the vault we copy it into the project's
    videos/ subdirectory first. Returns None when no video is available; on
    copy failure falls back to the original path so export still proceeds.
    """
    if video_abs is None:
        return None
    try:
        video_abs.resolve().relative_to(_obsidian_vault_root(vault_dir))
        return video_abs
    except ValueError:
        pass
    try:
        video_dir = vault_dir / safe_title / "videos"
        video_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        stamp = now.strftime("%Y%m%d%H%M%S") + f"{now.microsecond // 1000:03d}"
        target_video = video_dir / f"{stamp}{video_abs.suffix}"
        shutil.copy2(video_abs, target_video)
        return target_video
    except OSError:
        logger.warning("Could not copy video into vault: %s", video_abs)
        return video_abs


def _obsidian_video_target(video_abs: Path | None, vault_dir: Path | None) -> str | None:
    """Return an Obsidian wikilink target for the video file.

    Prefers a bare filename (e.g. ``source.mp4``) when the video lives
    inside the vault and its filename is unique across the whole vault:
    the short link avoids repeated long paths polluting search results.
    Falls back to a vault-relative path when the name is ambiguous, and
    to an absolute path when the video is outside the vault (Obsidian
    opens absolute-path wikilinks with the system default app). Returns
    None when no video path is available.
    """
    if video_abs is None:
        return None
    video = Path(video_abs).resolve()
    if vault_dir is not None:
        try:
            root = _obsidian_vault_root(vault_dir)
            rel = video.relative_to(root)
            if len(list(root.rglob(video.name))) == 1:
                return video.name
            return "/".join(rel.parts)
        except ValueError:
            pass
    return str(video).replace("\\", "/")


def _timestamp_cell(
    target: str | None,
    start_ms: float | int,
    end_ms: float | int | None = None,
) -> str:
    """Render a timestamp; Obsidian media link when a video target exists.

    Obsidian media timestamp syntax: [[视频.mp4#t=秒数|时间]] (plain wikilink,
    so reading view shows only the timestamp text; clicking opens the video
    at that position). When target is None (video missing / not configured)
    the timestamp degrades to the original plain-text form.
    """
    start_s = int(max(0, start_ms or 0) / 1000)
    display = _format_timestamp(start_ms)
    if end_ms:
        display = f"{_format_timestamp(start_ms)} - {_format_timestamp(end_ms)}"
    if target:
        # 普通 wikilink（非嵌入）：阅读视图中只显示时间戳文本，点击后才打开/播放视频。
        return f"[[{target}#t={start_s}|{display}]]"
    return f"`{display}`"


def _load_job_transcript(session: Session, project_id: str) -> dict | None:
    """Return the most recent transcript for a project (best-effort).

    Old results predate timestamp backfilling, so exporting those notes
    needs the transcript to repair startMs/endMs on the fly.
    """
    try:
        jobs = (
            session.query(Job)
            .filter(Job.project_id == project_id)
            .order_by(Job.updated_at_ms.desc())
            .all()
        )
    except Exception:
        return None
    for job in jobs:
        transcript = getattr(job, "transcript", None)
        if isinstance(transcript, dict) and transcript.get("segments"):
            return transcript
    return None


def _style_fallback(note_json: dict, session: Session) -> dict:
    """Merge current analysis style into note_json when the result lacks it.

    Results generated before the analysis-style feature (or without a stored
    style) still deserve a style line in the exported MD; use the current
    app-level setting as a best-effort fallback.
    """
    if not isinstance(note_json, dict):
        note_json = {}
    if not note_json.get("analysisStyle"):
        try:
            style = get_app_setting(session, "analysis_style")
        except Exception:
            style = None
        if style:
            note_json["analysisStyle"] = style
    if not note_json.get("analysisCustomPrompt"):
        try:
            custom = get_app_setting(session, "analysis_custom_prompt")
        except Exception:
            custom = None
        if custom:
            note_json["analysisCustomPrompt"] = custom
    return note_json


def export_to_obsidian(
    session: Session,
    result_id: str,
    project_title: str = "",
    source_url: str = "",
) -> str | None:
    """Export result note + mindmap to an Obsidian vault markdown file.

    Returns the absolute path of the created file, or None if vault path
    is not configured or result not found.
    """
    vault_path = get_app_setting(session, "obsidian_vault_path")
    if not vault_path:
        logger.warning("Obsidian vault path not configured, cannot export.")
        return None

    result = get_result_by_id(session, result_id)
    if result is None:
        logger.warning("Result %s not found.", result_id)
        return None

    vault_dir = Path(vault_path)
    if not vault_dir.is_dir():
        logger.warning("Obsidian vault directory does not exist: %s", vault_dir)
        return None

    # Parse note + mindmap JSON
    note_json: dict = _as_json_obj(result.note_json)
    note_json = _style_fallback(note_json, session)
    mindmap_json: dict = _as_json_obj(result.mindmap)

    # Build markdown content
    lines: list[str] = []

    title = project_title or result.project_id

    if source_url:
        lines.append(f"> Source: {source_url}")
        lines.append("")

    lines.extend(_analysis_style_line(note_json))

    # Resolve the local source video (if any) so the note can embed Obsidian
    # media links with jump-to-time timestamps; degrades gracefully when the
    # video file is missing.
    sane_title = safe_title(title)
    video_abs = _resolve_local_video(
        session,
        result=result,
        safe_name=sane_title,
    )
    # Obsidian only resolves wikilinks for files inside the vault, so when the
    # source video lives outside the vault we copy it into the project's
    # videos/ subdirectory first. The vault-relative path keeps the link
    # working after the vault moves or is opened on another device.
    video_abs = _ensure_video_in_vault(video_abs, vault_dir, sane_title)
    video_target = _obsidian_video_target(video_abs, vault_dir)
    if video_abs is not None and video_target is None:
        video_target = _obsidian_video_target(video_abs, None)
    if video_target:
        lines.append(f"> 🎬 本地视频：[[{video_target}]]")
        lines.append("")

    # Note
    note_text = note_json.get("text") or note_json.get("content") or ""
    if note_text:
        lines.append("## 笔记")
        lines.append("")
        lines.append(note_text.strip())
        lines.append("")

    # Highlights / keyframes with timestamps from content_blocks
    content_blocks = _as_json_list(result.content_blocks)
    transcript = _load_job_transcript(session, result.project_id)
    if transcript is not None:
        content_blocks = backfill_highlight_timestamps(content_blocks, transcript)

    highlights_section = _build_highlights_section(content_blocks, video_target=video_target)
    if highlights_section:
        lines.append("## 高亮片段")
        lines.append("")
        lines.extend(highlights_section)
        lines.append("")

    # Metadata footer
    lines.append("---")
    lines.append(f"*Exported by video-helper-pro at {_now_iso()}*")

    # Write file under project subdirectory
    sane = sane_title
    filename = f"{sane}.md"
    project_dir = vault_dir / sane
    project_dir.mkdir(parents=True, exist_ok=True)
    dest = project_dir / filename

    dest.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Exported to %s", dest)

    # Also write the mindmap as an Obsidian Canvas file (best-effort, does
    # not affect the markdown export above).
    canvas_content = _build_mindmap_canvas(mindmap_json)
    if canvas_content:
        canvas_file = project_dir / f"{sane}.canvas"
        canvas_file.write_text(canvas_content, encoding="utf-8")
        logger.info("Exported canvas to %s", canvas_file)

    return str(dest)


def _build_highlights_section(content_blocks: list, video_target: str | None = None) -> list[str]:
    """Build a highlights section from content_blocks with timestamps.

    When video_target is provided, timestamps become Obsidian media links
    ([[视频#t=秒数]]) that jump to the corresponding video position.
    """
    lines: list[str] = []
    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type", "")
        items = block.get("items") or block.get("highlights") or []
        if not items:
            continue

        if block_type == "keyframes":
            lines.append("### 关键帧")
            lines.append("")
            for item in items:
                text = item.get("caption") or item.get("text", "")
                start = item.get("ts") or item.get("startMs", 0)
                ts_cell = _timestamp_cell(video_target, start)
                lines.append(f"- {ts_cell} {text}")
            continue

        # Highlights. Blocks produced by the pipeline usually have no "type"
        # field, so treat any block carrying highlights/items as a highlight
        # section (unless explicitly typed as keyframes above).
        block_title = block.get("title") or ""
        if block_title:
            lines.append(f"### {block_title}")
            lines.append("")
        for item in items:
            text = item.get("text", "")
            start = item.get("startMs")
            if text:
                if start is not None:
                    ts_cell = _timestamp_cell(video_target, start)
                    lines.append(f"- {ts_cell} {text}")
                else:
                    lines.append(f"- {text}")
    return lines


def _now_iso() -> str:
    from datetime import datetime, timedelta, timezone

    # Beijing time (UTC+8): exported notes must show local time, not UTC.
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _as_json_obj(value) -> dict:
    """Coerce a JSON column value (dict or JSON string) to a dict."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value or "{}")
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _as_json_list(value) -> list:
    """Coerce a JSON column value (list or JSON string) to a list."""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value or "[]")
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
    return []


def _auto_export_enabled() -> bool:
    """Auto-export switch. Default enabled; disable with OBSIDIAN_AUTO_EXPORT=0/off/false."""
    raw = (os.environ.get("OBSIDIAN_AUTO_EXPORT") or "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "off", "no", "disabled"}


def write_stage_artifacts(
    session: Session,
    *,
    project,
    job,
    stage: str,
) -> list[str] | None:
    """Incrementally write stage artifacts as soon as each pipeline stage
    completes, so operators can see how far a job got before failing.

    Writes under <vault>/<safe_title>/ (same location/names as the final
    auto-export, so the final export overwrites these with result-final
    versions after assemble_result):
      - stage="transcribe" -> <safe_title>-transcript.md
      - stage="plan"       -> <safe_title>-summary.md + <safe_title>.canvas

    Best-effort and idempotent (overwrite in place). Returns the list of
    created file paths, or None when skipped (disabled / no vault).
    """
    if not _auto_export_enabled():
        return None

    vault_path = get_app_setting(session, "obsidian_vault_path")
    if not vault_path:
        return None

    vault_dir = Path(vault_path)
    if not vault_dir.is_dir():
        return None

    project_id = getattr(project, "project_id", None)
    title = project.title or project_id or "untitled"
    sane = safe_title(title)
    project_dir = vault_dir / sane
    project_dir.mkdir(parents=True, exist_ok=True)

    source_url = getattr(project, "source_url", None) or ""
    created: list[str] = []

    if stage == "transcribe":
        # Resolve the local source video so the incremental transcript gets
        # the same clickable Obsidian media links as the final auto-export.
        # A result may not exist yet (single-step rerun), so fall back to
        # project.source_path; _resolve_local_video handles both.
        result = None
        latest_result_id = getattr(project, "latest_result_id", None)
        if latest_result_id:
            try:
                result = get_result_by_id(session, latest_result_id)
            except Exception:
                result = None
        video_abs = _resolve_local_video(
            session,
            result=result,
            project=project,
            job=job,
            safe_name=sane,
        )
        video_abs = _ensure_video_in_vault(video_abs, vault_dir, sane)
        video_target = _obsidian_video_target(video_abs, vault_dir)
        if video_abs is not None and video_target is None:
            video_target = _obsidian_video_target(video_abs, None)

        transcript_file = project_dir / f"{sane}-transcript.md"
        transcript_file.write_text(
            _build_transcript_markdown(
                job=job,
                title=title,
                source_url=source_url,
                video_target=video_target,
                session=session,
            ),
            encoding="utf-8",
        )
        created.append(str(transcript_file))
        return created

    if stage == "plan":
        plan = getattr(job, "external_plan", None)
        if not isinstance(plan, dict):
            logger.warning("stage plan artifact skipped: job.external_plan missing")
            return None
        content_blocks = plan.get("contentBlocks") if isinstance(plan.get("contentBlocks"), list) else []
        mindmap = plan.get("mindmap") if isinstance(plan.get("mindmap"), dict) else {}

        # The intermediate plan export runs before assemble_result persists the
        # result row; carry the current analysis style into the markdown so the
        # summary file always shows the style line.
        note_json = _style_fallback({}, session)

        summary_file = project_dir / f"{sane}-summary.md"
        summary_file.write_text(
            _build_summary_markdown(
                result=SimpleNamespace(
                    note_json=note_json,
                    mindmap=mindmap,
                    content_blocks=content_blocks,
                ),
                title=title,
                source_url=source_url,
                video_target=None,
                job=job,
                session=session,
            ),
            encoding="utf-8",
        )
        created.append(str(summary_file))

        canvas_content = _build_mindmap_canvas(mindmap, content_blocks=content_blocks, video_target=None)
        if canvas_content:
            canvas_file = project_dir / f"{sane}.canvas"
            canvas_file.write_text(canvas_content, encoding="utf-8")
            created.append(str(canvas_file))
        return created

    return None


def auto_export_analysis_to_obsidian(
    session: Session,
    *,
    project,
    job,
) -> list[str] | None:
    """Auto-export transcript + AI summary after a successful analysis job.

    Writes two markdown files under <vault>/<safe_title>/:
      - <safe_title>-transcript.md : full transcript with timestamps
      - <safe_title>-summary.md    : AI summary (content_blocks/highlights + mindmap)

    Best-effort: failures are logged and swallowed so the job outcome is
    never affected. Returns the list of created file paths, or None when
    the export was skipped (disabled / vault not configured / no result).
    """
    if not _auto_export_enabled():
        logger.info("Obsidian auto-export disabled (OBSIDIAN_AUTO_EXPORT not enabled).")
        return None

    vault_path = get_app_setting(session, "obsidian_vault_path")
    if not vault_path:
        logger.warning("Obsidian vault path not configured, skip auto export.")
        return None

    vault_dir = Path(vault_path)
    if not vault_dir.is_dir():
        logger.warning("Obsidian vault directory does not exist: %s", vault_dir)
        return None

    project_id = getattr(project, "project_id", None)
    result_id = getattr(project, "latest_result_id", None)
    if not result_id:
        logger.warning("Project %s has no latest result, skip auto export.", project_id)
        return None

    result = get_result_by_id(session, result_id)
    if result is None:
        logger.warning("Result %s not found, skip auto export.", result_id)
        return None

    title = project.title or project_id or "untitled"
    sane = safe_title(title)
    project_dir = vault_dir / sane
    project_dir.mkdir(parents=True, exist_ok=True)

    source_url = getattr(project, "source_url", None) or ""

    # Resolve the local source video (if any) so markdown can embed Obsidian
    # media links with jump-to-time timestamps. Obsidian only resolves
    # wikilinks inside the vault, so an out-of-vault video is copied into the
    # project's videos/ subdirectory first. Gracefully degrades to plain text
    # timestamps when the video file is missing.
    video_abs = _resolve_local_video(
        session,
        result=result,
        project=project,
        job=job,
        safe_name=sane,
    )
    video_abs = _ensure_video_in_vault(video_abs, vault_dir, sane)
    video_target = _obsidian_video_target(video_abs, vault_dir)
    if video_abs is not None and video_target is None:
        video_target = _obsidian_video_target(video_abs, None)

    created: list[str] = []

    transcript_file = project_dir / f"{sane}-transcript.md"
    transcript_file.write_text(
        _build_transcript_markdown(
            job=job,
            title=title,
            source_url=source_url,
            video_target=video_target,
            session=session,
        ),
        encoding="utf-8",
    )
    created.append(str(transcript_file))

    summary_file = project_dir / f"{sane}-summary.md"
    summary_file.write_text(
        _build_summary_markdown(
            result=result,
            title=title,
            source_url=source_url,
            video_target=video_target,
            job=job,
            session=session,
        ),
        encoding="utf-8",
    )
    created.append(str(summary_file))

    # Mindmap as an Obsidian Canvas file (JSON Canvas Spec 1.0), same
    # project subdirectory, named <safe_title>.canvas. Nodes with a block
    # start time get a trailing video timestamp link when a local video
    # target is available.
    canvas_content = _build_mindmap_canvas(
        _as_json_obj(result.mindmap),
        content_blocks=_as_json_list(getattr(result, "content_blocks", None)),
        video_target=video_target,
    )
    if canvas_content:
        canvas_file = project_dir / f"{sane}.canvas"
        canvas_file.write_text(canvas_content, encoding="utf-8")
        created.append(str(canvas_file))

    logger.info("Auto-exported analysis to Obsidian: %s", created)
    return created


_PROVIDER_LABELS = {
    "volcengine": "火山引擎",
    "openai": "OpenAI",
    "dashscope": "阿里云百炼",
    "faster-whisper": "本地",
    "ollama": "Ollama",
    "local": "本地",
}


def _split_provider_model(raw: str) -> tuple[str, str]:
    """Split a 'provider / model' (or 'provider/model') string.

    Returns (provider, model); (\"\", raw) when no separator is present.
    """
    trimmed = (raw or "").strip()
    if not trimmed:
        return "", ""
    for sep in (" / ", "/"):
        if sep in trimmed:
            pid, _, model = trimmed.partition(sep)
            return pid.strip(), model.strip()
    return "", trimmed


def _format_model_label(raw: str) -> str:
    """Human-readable label for a pipeline step model string.

    'faster-whisper-base'            -> 'faster-whisper-base（本地）'
    'volcengine / volc.bigasr.auc'   -> 'volc.bigasr.auc（火山引擎）'
    'ollama / qwen2.5-7b'            -> 'qwen2.5-7b（Ollama）'
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("faster-whisper"):
        return f"{raw}（本地）"
    pid, model = _split_provider_model(raw)
    if model:
        label = _PROVIDER_LABELS.get(pid, pid)
        return f"{model}（{label}）"
    return raw


def _job_step_model(job, stage: str) -> str:
    """Return the model label recorded for a job pipeline step ('' if absent)."""
    steps = getattr(job, "steps", None)
    if not isinstance(steps, dict):
        return ""
    step = steps.get(stage)
    if not isinstance(step, dict):
        return ""
    return (step.get("model") or "").strip()


def _format_transcript_model(*, provider: str, step_model: str | None = None, session: Session | None = None) -> str:
    """Human-readable transcript model label.

    Prefers the concrete model recorded on the job's transcribe step (e.g.
    'faster-whisper-base' or 'volcengine / volc.bigasr.auc'). Falls back to the
    transcript provider field: cloud transcripts store 'provider/model_id',
    local transcripts store bare 'faster-whisper' without the model size, which
    we supplement from the current ASR runtime config.
    """
    if step_model:
        return _format_model_label(step_model)
    trimmed = (provider or "").strip()
    if not trimmed:
        return ""
    if trimmed.startswith("faster-whisper"):
        if trimmed != "faster-whisper":
            return f"{trimmed}（本地）"
        size = "base"
        if session is not None:
            try:
                runtime = asr_runtime_for_jobs(session)
                size = (getattr(runtime, "local_model_size", "") or "base").strip() or "base"
            except Exception:
                size = "base"
        return f"faster-whisper-{size}（本地）"
    if "/" in trimmed:
        pid, _, model = trimmed.partition("/")
        pid = pid.strip()
        model = model.strip()
        if model:
            label = _PROVIDER_LABELS.get(pid, pid)
            return f"{model}（{label}）"
    return trimmed


def _build_transcript_markdown(
    *,
    job,
    title: str,
    source_url: str,
    video_target: str | None = None,
    session: Session | None = None,
) -> str:
    """Markdown for the full transcript (segments with timestamps).

    When video_target is provided, segment timestamps become Obsidian media
    links ([[视频.mp4#t=秒数]]) so clicking a timestamp jumps to that moment
    in the local video.
    """
    lines: list[str] = []

    if source_url:
        lines.append(f"> Source: {source_url}")
        lines.append("")

    if video_target:
        lines.append(f"> 🎬 本地视频：[[{video_target}]]")
        lines.append("")

    transcript = getattr(job, "transcript", None) or {}
    if not isinstance(transcript, dict):
        transcript = {}

    provider = transcript.get("provider") or ""
    language = transcript.get("language") or ""
    if provider or language:
        meta = []
        if provider:
            step_model = _job_step_model(job, "transcribe")
            meta.append(f"转录模型: {_format_transcript_model(provider=provider, step_model=step_model, session=session)}")
        if language:
            meta.append(f"Language: {language}")
        lines.append(f"> {', '.join(meta)}")
        lines.append("")

    segments = transcript.get("segments")
    segments = segments if isinstance(segments, list) else []
    if not segments:
        lines.append("_(无转录文本)_")
        lines.append("")
    else:
        lines.append("## 转录")
        lines.append("")
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            start = seg.get("startMs", seg.get("start", 0)) or 0
            end = seg.get("endMs", seg.get("end", 0)) or 0
            ts_cell = _timestamp_cell(video_target, start, end)
            lines.append(f"- {ts_cell} {text}")
        lines.append("")

    lines.append("---")
    lines.append(f"*Auto-exported by video-helper-pro at {_now_iso()}*")
    return "\n".join(lines)


_ANALYSIS_STYLE_LABELS = {
    "balanced": "均衡",
    "academic": "学术风",
    "casual": "口语风",
    "key_points": "重点提取",
    "custom": "自定义",
}


def _analysis_style_line(note_json: dict) -> list[str]:
    """Markdown lines annotating the AI analysis style used by the pipeline.

    Returns an empty list when the result carries no style record (e.g. old
    results created before the style feature), so exports degrade gracefully.
    """
    style = str((note_json or {}).get("analysisStyle") or "").strip()
    if not style:
        return []
    label = _ANALYSIS_STYLE_LABELS.get(style, style)
    line = f"> 分析风格: {label}"
    if style == "custom":
        custom = (note_json or {}).get("analysisCustomPrompt")
        if isinstance(custom, str) and custom.strip():
            line += f"（{custom.strip()}）"
    return [line, ""]


def _build_summary_markdown(
    *,
    result,
    title: str,
    source_url: str,
    video_target: str | None = None,
    job=None,
    session: Session | None = None,
) -> str:
    """Markdown for the AI summary (note + mindmap + highlights).

    When video_target is provided, highlight timestamps become Obsidian
    media links ([[视频.mp4#t=秒数]]). When job is provided, the model used
    by the analyze step is recorded at the top of the note.
    """
    lines: list[str] = []
    if source_url:
        lines.append(f"> Source: {source_url}")
        lines.append("")

    if video_target:
        lines.append(f"> 🎬 本地视频：[[{video_target}]]")
        lines.append("")

    analyze_model = _job_step_model(job, "analyze") if job is not None else ""
    if analyze_model:
        lines.append(f"> 总结模型: {_format_model_label(analyze_model)}")
        lines.append("")

    note_json = _as_json_obj(result.note_json)
    if session is not None:
        note_json = _style_fallback(note_json, session)
    lines.extend(_analysis_style_line(note_json))
    mindmap_json = _as_json_obj(result.mindmap)
    content_blocks = _as_json_list(result.content_blocks)
    if job is not None:
        transcript = getattr(job, "transcript", None)
        if isinstance(transcript, dict):
            content_blocks = backfill_highlight_timestamps(content_blocks, transcript)

    note_text = note_json.get("text") or note_json.get("content") or ""
    if note_text:
        lines.append("## 笔记")
        lines.append("")
        lines.append(note_text.strip())
        lines.append("")

    highlights_section = _build_highlights_section(content_blocks, video_target=video_target)
    if highlights_section:
        lines.append("## 高亮片段")
        lines.append("")
        lines.extend(highlights_section)
        lines.append("")

    lines.append("---")
    lines.append(f"*Auto-exported by video-helper-pro at {_now_iso()}*")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Obsidian Canvas (JSON Canvas Spec 1.0) export
# ---------------------------------------------------------------------------
# The pipeline mindmap is a flat graph: nodes[{id,type,label,level,position}],
# edges[{id,source,target,label}]. We re-layout it as a top-down tree and emit
# a .canvas file. JSON Canvas Spec 1.0 constrains node keys to
# id/type/x/y/width/height/color/text and edge keys to
# id/fromNode/fromSide/fromEnd/toNode/toSide/toEnd/color/label - we never
# emit custom keys, but we may add helper nodes/edges where needed.

_CANVAS_COLORS = ("1", "2", "3", "4", "5", "6")
_CANVAS_NODE_HEIGHT = 60
_CANVAS_V_GAP = 64       # vertical gap between sibling subtrees
_CANVAS_H_GAP = 180      # horizontal gap between tree levels
_CANVAS_NODE_MIN_WIDTH = 140
_CANVAS_NODE_MAX_WIDTH = 320


def _estimate_canvas_node_size(label: str) -> tuple[int, int]:
    """Estimate a canvas text node size (px) from its label.

    CJK glyphs are roughly twice as wide as latin ones; canvas text nodes
    wrap, so we cap the width and grow the height for long labels.
    Multi-line labels (e.g. label + timestamp link) count each line.
    """
    label = (label or "").strip()
    if not label:
        return _CANVAS_NODE_MIN_WIDTH, _CANVAS_NODE_HEIGHT

    lines_text = label.split("\n")
    max_line_width = 0
    for ln in lines_text:
        lw = 0
        for ch in ln:
            lw += 16 if ord(ch) > 0x2E80 else 8
        max_line_width = max(max_line_width, lw)
    width = max(_CANVAS_NODE_MIN_WIDTH, min(_CANVAS_NODE_MAX_WIDTH, max_line_width + 48))
    per_line_px = max(1, width - 24)
    total_lines = 0
    for ln in lines_text:
        lw = 0
        for ch in ln:
            lw += 16 if ord(ch) > 0x2E80 else 8
        total_lines += max(1, (lw + per_line_px - 1) // per_line_px)
    height = _CANVAS_NODE_HEIGHT + (total_lines - 1) * 18
    return width, height


def _build_mindmap_canvas(mindmap, content_blocks=None, video_target=None) -> str | None:
    """Convert the pipeline mindmap dict to a JSON Canvas Spec 1.0 string.

    Returns the JSON text for a .canvas file, or None when there is nothing
    to export. Layout: left-to-right tree, root on the left, child levels
    advance horizontally; each level's x is derived from the widest node of
    the previous level plus a gap, and siblings are stacked vertically with
    explicit gaps based on real rendered node sizes (labels + timestamp
    links), so nodes never overlap and edges stay readable.

    When video_target is provided, nodes get a trailing Obsidian media
    timestamp link ([[video#t=秒|⏱ mm:ss]]) so canvas nodes carry the same
    jump-to-time affordance as the markdown transcript/summary. The stamp
    prefers the node's data.targetHighlightId highlight start time (finest
    granularity), falling back to data.targetBlockId block start time.
    """
    if not isinstance(mindmap, dict):
        return None
    raw_nodes = mindmap.get("nodes") or []
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return None
    raw_edges = mindmap.get("edges") or []
    if not isinstance(raw_edges, list):
        raw_edges = []

    # ---- normalize + dedupe node ids -------------------------------------
    node_defs: list[dict] = []
    used_ids: set[str] = set()
    for i, n in enumerate(raw_nodes):
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or f"n{i}")
        base = nid
        k = 2
        while nid in used_ids:
            nid = f"{base}-{k}"
            k += 1
        used_ids.add(nid)
        label = n.get("label")
        label = str(label) if label is not None else ""
        level = n.get("level")
        try:
            level = int(level) if level is not None else 0
        except (TypeError, ValueError):
            level = 0
        data = n.get("data")
        target_block_id = None
        target_highlight_id = None
        if isinstance(data, dict):
            tb = data.get("targetBlockId")
            target_block_id = str(tb) if tb else None
            th = data.get("targetHighlightId")
            target_highlight_id = str(th) if th else None
        node_defs.append(
            {
                "id": nid,
                "label": label,
                "level": max(0, level),
                "target_block_id": target_block_id,
                "target_highlight_id": target_highlight_id,
            }
        )

    if not node_defs:
        return None

    # ---- normalize edges (only ones referencing known nodes) --------------
    edge_defs: list[dict] = []
    used_edge_ids: set[str] = set()
    for i, e in enumerate(raw_edges):
        if not isinstance(e, dict):
            continue
        src = str(e.get("source") or "")
        tgt = str(e.get("target") or "")
        if src not in used_ids or tgt not in used_ids or src == tgt:
            continue
        eid = str(e.get("id") or f"e{i}")
        base = eid
        k = 2
        while eid in used_edge_ids:
            eid = f"{base}-{k}"
            k += 1
        used_edge_ids.add(eid)
        label = e.get("label")
        edge_defs.append(
            {"id": eid, "from": src, "to": tgt, "label": str(label) if label else ""}
        )

    # ---- build tree from edges --------------------------------------------
    children: dict[str, list[str]] = {}
    indegree: dict[str, int] = {nd["id"]: 0 for nd in node_defs}
    has_in: set[str] = set()
    has_out: set[str] = set()
    for ed in edge_defs:
        children.setdefault(ed["from"], []).append(ed["to"])
        indegree[ed["to"]] = indegree.get(ed["to"], 0) + 1
        has_in.add(ed["to"])
        has_out.add(ed["from"])

    roots = [nd["id"] for nd in node_defs if nd["id"] not in has_in]
    if not roots:  # defensive: fully cyclic graph, fall back to lowest level
        roots = [min(node_defs, key=lambda x: (x["level"], x["id"]))["id"]]

    # Orphans (no edges at all) are attached to the first same-level parent,
    # otherwise they become extra roots, so no node is left unplaced.
    level_of = {nd["id"]: nd["level"] for nd in node_defs}
    for nd in sorted(node_defs, key=lambda x: x["level"]):
        nid = nd["id"]
        if nid in has_in or nid in has_out:
            continue
        parents = [pid for pid in used_ids if level_of.get(pid) == nd["level"] - 1]
        if parents:
            children.setdefault(parents[0], []).append(nid)
            has_in.add(nid)
        else:
            roots.append(nid)

    # ---- resolve timestamps + node sizes (needed for size-aware layout) ---
    block_time: dict[str, int] = {}
    highlight_time: dict[str, int] = {}
    if isinstance(content_blocks, list):
        for b in content_blocks:
            if not isinstance(b, dict):
                continue
            bid = b.get("blockId")
            sm = b.get("startMs")
            if isinstance(bid, str) and isinstance(sm, (int, float)):
                block_time[bid] = int(sm)
            for h in b.get("highlights") or []:
                if not isinstance(h, dict):
                    continue
                hid = h.get("highlightId")
                hms = h.get("startMs")
                if isinstance(hid, str) and isinstance(hms, (int, float)):
                    highlight_time[hid] = int(hms)

    node_text: dict[str, str] = {}
    node_size: dict[str, tuple[int, int]] = {}
    for nd in node_defs:
        text = nd["label"] or nd["id"]
        # Prefer highlight-level time (finer granularity), fall back to the
        # block-level start time, so sibling detail nodes get distinct stamps.
        ts = None
        if nd["target_highlight_id"]:
            ts = highlight_time.get(nd["target_highlight_id"])
        if ts is None and nd["target_block_id"]:
            ts = block_time.get(nd["target_block_id"])
        if video_target and ts is not None:
            text = (
                f"{text}\n"
                f"[[{video_target}#t={int(max(0, ts) / 1000)}|⏱ {_format_timestamp(ts)}]]"
            )
        node_text[nd["id"]] = text
        node_size[nd["id"]] = _estimate_canvas_node_size(text)

    # ---- tidy left-to-right layout (size-aware) ---------------------------
    # Vertical space of a subtree is the real summed node height plus explicit
    # gaps between siblings; the parent is centered on its subtree block.
    # Horizontal x advances per depth by the widest node of the previous
    # level plus a gap, so nodes never overlap regardless of label length.
    def _subtree_height(nid: str) -> int:
        kids = children.get(nid, [])
        if not kids:
            return node_size[nid][1]
        kids_h = sum(_subtree_height(k) for k in kids) + _CANVAS_V_GAP * (len(kids) - 1)
        return max(node_size[nid][1], kids_h)

    subtree_h = {nid: _subtree_height(nid) for nid in used_ids}

    depth_of: dict[str, int] = {}
    queue: list[tuple[str, int]] = [(r, 0) for r in roots]
    while queue:
        nid, d = queue.pop(0)
        if nid in depth_of:
            continue
        depth_of[nid] = d
        for kid in children.get(nid, []):
            queue.append((kid, d + 1))

    level_widths: dict[int, int] = {}
    for nd in node_defs:
        d = depth_of.get(nd["id"], 0)
        level_widths[d] = max(level_widths.get(d, 0), node_size[nd["id"]][0])

    level_x: dict[int, int] = {}
    acc_x = 0
    for d in sorted(level_widths):
        level_x[d] = acc_x
        acc_x += level_widths[d] + _CANVAS_H_GAP

    positions: dict[str, tuple[int, int]] = {}

    def _place(nid: str, depth: int, block_top: float) -> None:
        h = subtree_h[nid]
        _, node_h = node_size[nid]
        node_y = block_top + (h - node_h) / 2.0
        positions[nid] = (level_x.get(depth, 0), int(round(node_y)))
        child_top = block_top
        for kid in children.get(nid, []):
            _place(kid, depth + 1, child_top)
            child_top += subtree_h[kid] + _CANVAS_V_GAP

    block_top = 0.0
    for root in roots:
        _place(root, 0, block_top)
        block_top += subtree_h[root] + _CANVAS_V_GAP

    # ---- emit JSON Canvas Spec 1.0 ----------------------------------------
    canvas_nodes: list[dict] = []
    for nd in node_defs:  # keep original order for stable output
        x, y = positions[nd["id"]]
        text = node_text[nd["id"]]
        w, h = node_size[nd["id"]]
        color = _CANVAS_COLORS[nd["level"] % len(_CANVAS_COLORS)]
        canvas_nodes.append(
            {
                "id": nd["id"],
                "type": "text",
                "x": x,
                "y": y,
                "width": w,
                "height": h,
                "color": color,
                "text": text,
            }
        )

    canvas_edges: list[dict] = []
    for ed in edge_defs:
        # Node text already carries the same title (plus a timestamp link), so
        # emitting an edge label would duplicate it on the connector line.
        canvas_edges.append(
            {
                "id": ed["id"],
                "fromNode": ed["from"],
                "fromSide": "right",
                "toNode": ed["to"],
                "toSide": "left",
                "color": "#ff0000",
            }
        )

    return json.dumps(
        {"nodes": canvas_nodes, "edges": canvas_edges}, ensure_ascii=False, indent=2
    )
