"""BypassAkamai dashboard entrypoint.

Running this file starts the Flask development server in debug mode.
Template changes appear on browser refresh; Python file changes require a
manual restart (the auto-reloader is disabled to avoid false-positive
infinite-restart loops caused by sub-second st_mtime granularity on
Windows NTFS — see comment near ``app.run()`` for details).

Port selection starts at 5050 then falls back to 5001 then 8000.
Stale processes left over from a previous session are killed via
``taskkill /F`` (not ``os.kill``, which raises PermissionError on Windows).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 1. Werkzeug reloader scope fix
# ---------------------------------------------------------------------------
# Werkzeug's watchdog event handler uses ``pathlib.PurePath.match`` for
# ignore_pattern filtering, which is component-based (it walks from the END
# of the path and only treats ``*`` as a single-component wildcard, not a
# ``**`` globstar). That means patterns like ``*/.minimax/*`` only match when
# ``.minimax`` is the *second* path component — for our deep paths
# (e.g. ``.../BypassAkamai/.minimax/skills/minimax-docx/scripts/build_patch_plan.py``)
# the pattern silently fails to exclude and the reloader fires on every touch.
#
# We replace the watchdog handler's path filter with a proper full-path
# ``fnmatch`` check so the listed subdirectories are actually skipped.
_EXCLUDE_DIR_NAMES = {
    ".git",
    ".minimax",
    ".agents",
    ".sixth",
    ".zhanlu",
    "__pycache__",
    "data",
    "downloaded_files",
    "property_scrapers",
    "tests",
}
_EXCLUDE_FILE_SUFFIXES = (".jsonl", ".csv", ".png", ".bak-")
_EXCLUDE_FILE_EXACT = {
    ROOT / "property_com_au_sold_index_selenium.py",
    ROOT / "property_com_au_sale_history_selenium.py",
    ROOT / "real_estate_property_addresses_selenium.py",
    ROOT / "qdrant_to_raw_html_selenium.py",
    ROOT / "dedupe_property_sold_records.py",
    ROOT / "property_com_au_sold_html_selenium.py",
}


def _should_skip_path(src: str) -> bool:
    """Return True if ``src`` is inside an excluded subtree / matches an
    excluded file pattern. Operates on the full filesystem path."""
    if not src:
        return False
    try:
        p = Path(os.fsdecode(src))
    except (TypeError, ValueError):
        return False
    # Any path component being a known excluded dir name short-circuits.
    if any(part in _EXCLUDE_DIR_NAMES for part in p.parts):
        return True
    if p.suffix.lower() in {".jsonl", ".csv", ".png"} or ".bak-" in p.name:
        return True
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    if resolved in _EXCLUDE_FILE_EXACT:
        return True
    return False


def _install_reloader_filter() -> None:
    """Monkey-patch Werkzeug's WatchdogReloaderLoop so file events for
    excluded subdirectories do not trigger a restart."""
    try:
        import werkzeug._reloader as _wr
    except ImportError:  # pragma: no cover - very old Werkzeug
        return
    try:
        from watchdog.events import PatternMatchingEventHandler
    except ImportError:  # watchdog missing -> stat reloader is used; nothing to do
        return

    original_init = _wr.WatchdogReloaderLoop.__init__

    def patched_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        base_handler = self.event_handler
        # Inherit the existing patterns / flags, but override dispatch so we
        # filter against the full src_path before Werkzeug's component-based
        # matcher decides.
        class FilteredEventHandler(PatternMatchingEventHandler):
            def __init__(self, base):
                super().__init__(
                    patterns=list(base.patterns),
                    ignore_patterns=list(base.ignore_patterns),
                    ignore_directories=base.ignore_directories,
                    case_sensitive=base.case_sensitive,
                )

            def on_any_event(self, event):
                src = getattr(event, "src_path", "")
                if _should_skip_path(src):
                    return
                # base_handler is a *bound* EventHandler instance — its
                # on_any_event already carries the instance as self, so we
                # only pass the event argument here.
                return base_handler.on_any_event(event)

        self.event_handler = FilteredEventHandler(base_handler)

    _wr.WatchdogReloaderLoop.__init__ = patched_init


_install_reloader_filter()


# ---------------------------------------------------------------------------
# 2. Stale-port preflight
# ---------------------------------------------------------------------------
def _free_stale_port(port: int) -> None:
    """If another process is bound to ``port`` on loopback, terminate it.

    Uses ``taskkill /F`` on Windows (the correct native mechanism to
    force-terminate across process-boundary trees) rather than
    ``os.kill(..., 9)`` which raises PermissionError for processes
    spawned by a different parent process / shell.
    """
    if sys.platform != "win32":
        return
    try:
        import subprocess

        # Capture ALL TCP connection states on the port, not just LISTEN.
        # An orphaned reloader child can hold the port in CLOSE_WAIT /
        # ESTABLISHED while its parent is long gone.
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                (
                    f"Get-NetTCPConnection -LocalPort {port} "
                    "-ErrorAction SilentlyContinue | "
                    "Select-Object -ExpandProperty OwningProcess"
                ),
            ],
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return
    seen = set()
    for pid in out.split():
        pid = pid.strip()
        if not pid.isdigit() or pid in seen:
            continue
        seen.add(pid)
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", pid],
                capture_output=True,
                text=True,
                timeout=5,
            )
            print(f"[run_dashboard] killed stale listener on :{port} (pid {pid})")
        except (subprocess.SubprocessError, OSError):
            continue


_free_stale_port(5050)
_free_stale_port(5001)
_free_stale_port(8000)


# ---------------------------------------------------------------------------
# 3. App
# ---------------------------------------------------------------------------
from web_dashboard import create_app  # noqa: E402  (after sys.path tweaks above)

app = create_app()


if __name__ == "__main__":
    # ------------------------------------------------------------------
    # Port selection with automatic fallback
    # ------------------------------------------------------------------
    # Orphaned reloader children from a previous session can leave the
    # port occupied even after _free_stale_port runs.  We try a short
    # list of ports so the dashboard is always reachable.
    _FALLBACK_PORTS = (5050, 5001, 8000)

    _selected_port = _FALLBACK_PORTS[0]
    for _fallback_port in _FALLBACK_PORTS:
        # Quick probe: can we bind to the port?
        import socket as _socket

        _probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        _probe.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        try:
            _probe.bind(("127.0.0.1", _fallback_port))
            _probe.close()
            _selected_port = _fallback_port
            break
        except OSError:
            _probe.close()
            if _fallback_port != _FALLBACK_PORTS[-1]:
                print(
                    f"[run_dashboard] port {_fallback_port} unavailable, "
                    f"trying {_FALLBACK_PORTS[_FALLBACK_PORTS.index(_fallback_port) + 1]}"
                )
                continue
            print(
                f"[run_dashboard] all ports exhausted "
                f"{_FALLBACK_PORTS} — giving up"
            )
            sys.exit(1)

    if _selected_port != _FALLBACK_PORTS[0]:
        print(f"[run_dashboard] listening on :{_selected_port}")

    # debug=True enables:
    #   - the interactive debugger (Werkzeug debugger on HTTP errors)
    #   - template auto-reload (HTML/CSS changes appear on browser refresh)
    # use_reloader is OFF because the stat-based reloader on Windows
    # has sub-second st_mtime precision issues that cause false-positive
    # change detection and infinite restart loops for sibling .py files
    # (dedupe_property_sold_records.py, scraper scripts, etc.).
    # The watchdog-based reloader is also unreliable here because the
    # project-root-level .py files cannot all be excluded from the watch
    # list without either enumerating every root script (brittle) or
    # patching Werkzeug's internals (already done & not enough).
    #
    # If you need Python file hot-reloading during development, run:
    #   pip install watchdog  &&  python run_dashboard.py
    # and set use_reloader=True + reloader_type="watchdog" above.
    app.run(
        debug=True,
        use_reloader=False,
        threaded=True,
        port=_selected_port,
    )