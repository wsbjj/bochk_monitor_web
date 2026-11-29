"""Entry point for Flask web application.

This script starts the BOCHK monitoring web interface with the monitor
running in a background thread. Used by Procfile for web dyno.

Environment variables:
    PORT: Port to listen on (default: 5000)
    HOST: Host to bind to (default: 0.0.0.0)
    FLASK_SECRET_KEY: Flask session secret key
"""

import os
import threading
import time

from src.app import app, monitor_state
from src.config import get_data_dir
from src.logger import logger, read_history_from_logs_cached

_MONITOR_LOCK_HANDLE = None


def _monitor_enabled():
    """Allow disabling the background poller, e.g. for a web-only replica."""
    return os.getenv("DISABLE_MONITOR", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    )


def _acquire_monitor_lock():
    """Claim the poller role for this process via an advisory file lock.

    Every gunicorn worker imports this module, so the lock keeps a single
    process polling even if the worker count changes.
    """
    global _MONITOR_LOCK_HANDLE
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX fallback
        return True

    path = os.path.join(get_data_dir(), ".monitor.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handle = open(path, "w", encoding="utf-8")
    except OSError:
        return True
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _MONITOR_LOCK_HANDLE = handle
    return True


def _warm_history_cache():
    """Parse logs in the background so the first history view is fast."""
    try:
        read_history_from_logs_cached()
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.warning("History cache warm-up failed: %s", exc)


# Under gunicorn the module is imported by workers, so the monitor must start
# here rather than in the __main__ block below.
if _monitor_enabled() and _acquire_monitor_lock():
    monitor_state.start()


def _retry_monitor_lock(attempts=24, delay=5.0):
    """Keep trying to claim the poller role while a previous process exits.

    During a rolling deploy the outgoing process may still hold the lock for a
    few seconds; without retries the new process would never start polling.
    """
    for _ in range(attempts):
        time.sleep(delay)
        if _acquire_monitor_lock():
            monitor_state.start()
            return


if _monitor_enabled() and not monitor_state.running:
    threading.Thread(target=_retry_monitor_lock, daemon=True).start()

threading.Thread(target=_warm_history_cache, daemon=True).start()

if __name__ == "__main__":
    # Get port from environment or use default
    port = int(os.getenv("PORT", 5000))
    host = os.getenv("HOST", "0.0.0.0")

    # In production gunicorn serves the app; this block is for local runs.
    app.run(host=host, port=port, debug=False, use_reloader=False)
