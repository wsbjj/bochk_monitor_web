"""Entry point for Flask web application.

This script starts the BOCHK monitoring web interface with the monitor
running in a background thread. Used by Procfile for web dyno.

Environment variables:
    PORT: Port to listen on (default: 5000)
    HOST: Host to bind to (default: 0.0.0.0)
    FLASK_SECRET_KEY: Flask session secret key
"""

import os
from src.app import app, monitor_state


def _monitor_enabled():
    """Allow disabling the background poller, e.g. for a web-only replica."""
    return os.getenv("DISABLE_MONITOR", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    )


def _worker_id():
    """Return the gunicorn worker index, or 0 when not running under gunicorn."""
    return os.getenv("GUNICORN_WORKER_ID", "0")


# Under gunicorn the module is imported by each worker, so the monitor must be
# started here rather than in the __main__ block below. Only worker 0 polls to
# avoid duplicate checks when the worker count grows.
if _monitor_enabled() and _worker_id() == "0":
    monitor_state.start()

if __name__ == "__main__":
    # Get port from environment or use default
    port = int(os.getenv("PORT", 5000))
    host = os.getenv("HOST", "0.0.0.0")

    # In production gunicorn serves the app; this block is for local runs.
    app.run(host=host, port=port, debug=False, use_reloader=False)
