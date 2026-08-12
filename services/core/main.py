import os
import sys


def _load_env_file(path: str) -> None:
    """Minimal dotenv loader.

    Loads KEY=VALUE pairs into os.environ (does not override existing vars).
    """

    if not os.path.exists(path):
        return

    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if not key:
                    continue
                os.environ.setdefault(key, value)
    except OSError:
        # Non-fatal: running without .env is OK.
        return


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


if _is_frozen():
    # PyInstaller one-folder layout: application packages live under _MEIPASS.
    _runtime_root = getattr(sys, "_MEIPASS", os.path.dirname(__file__))
    if _runtime_root not in sys.path:
        sys.path.insert(0, _runtime_root)
    PROJECT_ROOT = _runtime_root
    SRC_DIR = _runtime_root
    # Desktop install layout: load .env placed next to the executable
    # (e.g. <install>/resources/backend/.env), then default DATA_DIR to a
    # data directory next to the executable, creating it on demand.
    _exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    _load_env_file(os.path.join(_exe_dir, ".env"))
    if not os.environ.get("DATA_DIR"):
        os.environ["DATA_DIR"] = os.path.join(_exe_dir, "data")
    os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
else:
    PROJECT_ROOT = os.path.dirname(__file__)
    SRC_DIR = os.path.join(PROJECT_ROOT, "src")
    if SRC_DIR not in sys.path:
        sys.path.insert(0, SRC_DIR)
    # Auto-load local env defaults for development.
    _load_env_file(os.path.join(PROJECT_ROOT, ".env"))


def _should_enable_reload() -> bool:
    """Enable reload in local development, but keep container/runtime defaults off.

    CORE_RELOAD can override the default explicitly.
    """

    raw_reload = os.environ.get("CORE_RELOAD")
    if raw_reload is not None:
        return raw_reload.strip().lower() in {"1", "true", "yes", "y", "on"}

    # Packaged desktop builds run from a PyInstaller-frozen executable. Uvicorn's
    # reload mode spawns a watcher/reloader subprocess, which is only appropriate
    # for editable source trees and can prevent the packaged backend from binding
    # its port reliably.
    if _is_frozen():
        return False

    # The packaged Docker runtime sets DATA_DIR=/app/data.
    # Treat that as a production-like environment and avoid auto-reload there.
    return os.environ.get("DATA_DIR") != "/app/data"


def main() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    reload_enabled = _should_enable_reload()
    reload_dirs = [PROJECT_ROOT] if reload_enabled else None
    reload_excludes = [".venv", "build", "data", "__pycache__"] if reload_enabled else None

    if _is_frozen():
        # Avoid uvicorn import-by-string in frozen builds (needs app_dir layout).
        from core.main import app

        uvicorn.run(
            app,
            host="0.0.0.0",
            port=port,
            reload=False,
        )
        return

    uvicorn.run(
        "core.main:app",
        host="0.0.0.0",
        port=port,
        reload=reload_enabled,
        reload_dirs=reload_dirs,
        reload_excludes=reload_excludes,
        app_dir=SRC_DIR,
    )


def _run_ytdlp_cli() -> None:
    """Route to yt-dlp CLI in frozen builds without external binary dependency."""
    args = [a for a in sys.argv[1:] if a != "--yt-dlp"]
    sys.argv = ["yt-dlp"] + args
    try:
        from yt_dlp import main as ytdlp_main  # type: ignore[import-untyped]

        ytdlp_main()
    except SystemExit as e:
        sys.exit(e.code or 0)


if __name__ == "__main__":
    if "--yt-dlp" in sys.argv:
        _run_ytdlp_cli()
    else:
        main()
