"""
Logging configuration module.
Handles logging to both console and rotating file.
"""
import logging
import logging.handlers
import os
import glob
import re
import ast
import threading
from time import strftime
import time

# Get timezone offset from env, default to 0
# Calculation: User Timezone - Server Timezone
# Example: User GMT+8, Server GMT-4 => Offset = 8 - (-4) = 12
try:
    TIMEZONE_OFFSET = float(os.getenv("TIMEZONE_OFFSET", "0"))
except ValueError:
    TIMEZONE_OFFSET = 0

def custom_time_converter(timestamp):
    """Convert timestamp to struct_time with timezone offset applied."""
    return time.localtime(timestamp + TIMEZONE_OFFSET * 3600)

logging.Formatter.converter = staticmethod(custom_time_converter)

def _get_data_dir():
    """Get the persistent data directory (shared with config)."""
    from .config import get_data_dir
    return get_data_dir()

# Create logs directory path inside data directory
LOGS_DIR = os.path.join(_get_data_dir(), "logs")
# Log filename based on date (daily log file)
LOG_FILENAME = os.path.join(LOGS_DIR, strftime("bochk_monitor_%Y_%m_%d.log"))

CYCLE_PATTERN = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*Monitor cycle: (\d+) available dates: (\[[^\]]*\])(?: branches: (.*))?$"
)
ERROR_PATTERN = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*Monitoring error: (.*)"
)
JSON_PATTERN = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*INFO: (\{.*\})"
)


# TimedRotatingFileHandler renames the active file to
# bochk_monitor_<startup date>.log.<rotation date>, so rotated backups never
# match the plain *.log glob the history reader used to rely on.
ROTATED_SUFFIX_PATTERN = re.compile(r"\.log\.(\d{4}-\d{2}-\d{2})$")

# The active file keeps the date the process started, so it must be read last;
# rotated backups are ordered by the day stored in their filename suffix.
_ACTIVE_FILE_SORT_KEY = "9999-99-99"


def _log_file_sort_key(path):
    """Sort rotated backups chronologically and keep the active file last."""
    match = ROTATED_SUFFIX_PATTERN.search(path)
    if match:
        return match.group(1)
    return _ACTIVE_FILE_SORT_KEY


def _collect_log_files():
    """Return every log file, including rotated backups, in write order."""
    pattern = os.path.join(LOGS_DIR, "bochk_monitor_*.log*")
    return sorted(glob.glob(pattern), key=_log_file_sort_key)


def _log_signature(log_files):
    """Build a cache key from the log directory and each file size/mtime."""
    signature = [LOGS_DIR]
    for path in log_files:
        try:
            stat = os.stat(path)
            signature.append((path, stat.st_mtime_ns, stat.st_size))
        except OSError:
            signature.append((path, None, None))
    return tuple(signature)


def parse_cycle_log_line(line):
    """Parse one Monitor cycle log line into a history dict, or None."""
    cycle_match = CYCLE_PATTERN.search(line)
    if not cycle_match:
        return None
    available_list_str = cycle_match.group(3)
    available_list = [
        item.strip().strip("'").strip('"')
        for item in available_list_str.strip("[]").split(",")
        if item.strip()
    ]
    remarks_raw = (cycle_match.group(4) or "").strip()
    if remarks_raw in ("", "-"):
        remarks = None
        available_branches = []
    else:
        remarks = remarks_raw
        available_branches = [
            part.strip() for part in remarks_raw.split(",") if part.strip()
        ]
    return {
        "checked_at": cycle_match.group(1),
        "available_num": int(cycle_match.group(2)),
        "available_list": available_list,
        "available_branches": available_branches,
        "remarks": remarks,
        "eai_code": "SUCCESS",
        "error": None,
    }


def read_history_from_logs():
    """Read and parse all log files, including rotated backups.

    Rotated backups are immutable, so their parsed rows are cached by
    path/mtime/size and reused across requests. Only the active file is
    re-read every time, which keeps a page load cheap on a full volume.

    Returns rows ordered oldest first. Rows are sorted by their own timestamp
    because the active file keeps the date the process started, which does not
    match the dates of the lines it contains.
    """
    entries_by_ts = {}
    log_files = _collect_log_files()

    for log_file in log_files:
        for entry in _entries_for_log_file(log_file):
            # Files are read in write order, so a later file wins when the same
            # second appears in more than one file.
            entries_by_ts[entry["checked_at"]] = entry

    _prune_file_entry_cache(log_files)
    return sorted(entries_by_ts.values(), key=lambda entry: entry["checked_at"])


_FILE_ENTRY_CACHE = {}
_FILE_ENTRY_CACHE_LOCK = threading.Lock()


def _prune_file_entry_cache(log_files):
    """Drop cached rows for log files that are no longer on disk."""
    live_paths = set(log_files)
    with _FILE_ENTRY_CACHE_LOCK:
        for key in [key for key in _FILE_ENTRY_CACHE if key[0] not in live_paths]:
            del _FILE_ENTRY_CACHE[key]


def _entries_for_log_file(log_file):
    """Return parsed history entries for one log file in file order."""
    rotated = ROTATED_SUFFIX_PATTERN.search(log_file) is not None
    cache_key = None
    if rotated:
        try:
            stat = os.stat(log_file)
        except OSError:
            return []
        cache_key = (log_file, stat.st_mtime_ns, stat.st_size)
        with _FILE_ENTRY_CACHE_LOCK:
            cached = _FILE_ENTRY_CACHE.get(cache_key)
        if cached is not None:
            return cached

    entries = []
    try:
        with open(log_file, "r", encoding="utf-8") as handle:
            for line in handle:
                parsed = parse_cycle_log_line(line)
                if parsed:
                    entries.append(parsed)
                    continue

                error_match = ERROR_PATTERN.search(line)
                if error_match:
                    entries.append(
                        {
                            "checked_at": error_match.group(1),
                            "available_num": None,
                            "available_list": [],
                            "available_branches": [],
                            "remarks": None,
                            "eai_code": None,
                            "error": error_match.group(2),
                        }
                    )
                    continue

                json_match = JSON_PATTERN.search(line)
                if json_match:
                    try:
                        data = ast.literal_eval(json_match.group(2))
                        if isinstance(data, dict) and "dateQuota" in data:
                            date_quota = data.get("dateQuota", {})
                            available_list = [
                                date_key
                                for date_key, status in date_quota.items()
                                if status != "F"
                            ]
                            entries.append(
                                {
                                    "checked_at": json_match.group(1),
                                    "available_num": len(available_list),
                                    "available_list": available_list,
                                    "available_branches": [],
                                    "remarks": None,
                                    "eai_code": data.get("eaiCode", "SUCCESS"),
                                    "error": None,
                                }
                            )
                    except Exception:
                        pass
    except OSError:
        return []

    if cache_key is not None:
        with _FILE_ENTRY_CACHE_LOCK:
            _FILE_ENTRY_CACHE[cache_key] = entries
    return entries


_HISTORY_CACHE = {"signature": None, "history": [], "built_at": 0.0}
_HISTORY_CACHE_LOCK = threading.Lock()

# The active log file grows every monitor cycle, so a short TTL is used instead
# of re-reading it on every request.
HISTORY_CACHE_TTL_SECONDS = 30


def read_history_from_logs_cached():
    """Cached wrapper for read_history_from_logs.

    Rotated backups are cached per file, and the merged result is reused for a
    few seconds so page loads stay fast while new rows still show up shortly
    after they are written.
    """
    log_files = _collect_log_files()
    signature = _log_signature(log_files)
    now = time.time()
    with _HISTORY_CACHE_LOCK:
        fresh = now - _HISTORY_CACHE["built_at"] < HISTORY_CACHE_TTL_SECONDS
        if _HISTORY_CACHE["signature"] == signature and fresh:
            return list(_HISTORY_CACHE["history"])
    history = read_history_from_logs()
    with _HISTORY_CACHE_LOCK:
        _HISTORY_CACHE["signature"] = signature
        _HISTORY_CACHE["history"] = history
        _HISTORY_CACHE["built_at"] = time.time()
    return list(history)


def _setup_logger():
    """Configure logger with console and file handlers."""
    # Ensure logs directory exists
    if not os.path.exists(LOGS_DIR):
        os.makedirs(LOGS_DIR, exist_ok=True)
    
    logger = logging.getLogger(__name__)
    logger.setLevel(logging.INFO)
    
    # Avoid duplicate handlers
    if logger.handlers:
        return logger
    
    # Log format
    formatter = logging.Formatter('%(asctime)s %(levelname)s: %(message)s')
    
    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)
    
    # File handler (Time-based rotation, daily)
    # when='midnight' means rotate at midnight
    # interval=1 means every 1 day
    # backupCount=30 keeps last 30 days of logs
    file_handler = logging.handlers.TimedRotatingFileHandler(
        LOG_FILENAME, when='midnight', interval=1, backupCount=30, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    
    return logger


# Initialize logger on module import
logger = _setup_logger()
