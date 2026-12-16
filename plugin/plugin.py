import os
import json
import re
import time
import threading
import unicodedata
from datetime import datetime
from typing import Dict, Any, List, Tuple, Set, Optional, Callable
import requests
import shutil


# Global scheduler state
_bg_thread = None
_stop_event = threading.Event()

# Global debug logger (thread-safe)
_debug_logger = None
_debug_lock = threading.Lock()


# Constants
DEFAULT_TIMEOUT = 20
SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\t\r\n\']+')
DEFAULT_MAX_NAME_LENGTH = 180
TMDB_RATE_LIMIT_DELAY = 0.26
DRY_RUN_LIMIT = 1000


class DualLogger:
    """Logger wrapper that writes to both Django logger and debug file"""
    def __init__(self, django_logger, debug_logger=None):
        self.django_logger = django_logger
        self.debug_logger = debug_logger
    
    def info(self, msg, *args):
        self.django_logger.info(msg, *args)
        if self.debug_logger:
            self.debug_logger.log(f"INFO: {msg % args if args else msg}")
    
    def warning(self, msg, *args):
        self.django_logger.warning(msg, *args)
        if self.debug_logger:
            self.debug_logger.log(f"WARNING: {msg % args if args else msg}")
    
    def error(self, msg, *args):
        self.django_logger.error(msg, *args)
        if self.debug_logger:
            self.debug_logger.log(f"ERROR: {msg % args if args else msg}")
    
    def exception(self, msg, *args):
        self.django_logger.exception(msg, *args)
        if self.debug_logger:
            self.debug_logger.log(f"EXCEPTION: {msg % args if args else msg}")


def safe_name(s: str, maxlen: int = DEFAULT_MAX_NAME_LENGTH) -> str:
    """Sanitize a string for use as a filename."""
    s = (s or "").strip()
    s = SAFE_NAME_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s)
    s = s[:maxlen].rstrip(" .")
    s = s.lstrip(".")
    return s.strip() or "unknown"


def ensure_dir(path: str) -> None:
    """Create directory if it doesn't exist."""
    os.makedirs(path, exist_ok=True)


def read_text(path: str) -> str:
    """Read text file, return empty string on error."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def write_text_if_changed(path: str, content: str, dry_run: bool) -> Tuple[bool, str]:
    """Write text to file only if content differs."""
    existing = read_text(path)
    if existing == content:
        return (False, "unchanged")
    if dry_run:
        return (False, "dry_run")
    tmp = f"{path}.tmp-{int(time.time() * 1000)}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)
    return (True, "written")


def load_manifest(root: str) -> Dict[str, Any]:
    """Load manifest file or return default."""
    manifest_path = os.path.join(root, ".vod_strm_manifest.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"files": {}, "tmdb_cache": {}, "version": 1}


def save_manifest(root: str, manifest: Dict[str, Any]) -> None:
    """Save manifest file atomically."""
    manifest_path = os.path.join(root, ".vod_strm_manifest.json")
    tmp = f"{manifest_path}.tmp-{int(time.time() * 1000)}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    os.replace(tmp, manifest_path)


def normalize_host(host: str) -> str:
    """Normalize host by removing scheme and trailing slashes."""
    host = (host or "").strip()
    host = re.sub(r"^\s*https?://", "", host, flags=re.I)
    return host.strip().strip("/")


# ---------------------------------------------------------------------------
# TMDB search for movies without a TMDB ID (issue #3).
# Plain-data functions: no Django, no network. TMDB access is passed in.
# ---------------------------------------------------------------------------

TMDB_SEARCH_MISS_RETRY_SECONDS = 7 * 24 * 3600
YEAR_SUFFIX_RE = re.compile(r"\s*\((\d{4})\)\s*$")


class TmdbSearchError(Exception):
    """A TMDB search request failed. The message never contains the request URL."""


def strip_year_suffix(name: str) -> str:
    """Remove a trailing '(YYYY)' from a name."""
    return YEAR_SUFFIX_RE.sub("", name or "").strip()


def extract_movie_year(name: Optional[str], year: Any) -> Optional[int]:
    """Year from Dispatcharr's year field, else a trailing (YYYY) in the name."""
    try:
        if year and int(year) > 0:
            return int(year)
    except (TypeError, ValueError):
        pass
    m = YEAR_SUFFIX_RE.search(name or "")
    return int(m.group(1)) if m else None


def normalize_title(title: Optional[str]) -> str:
    """Lower case, accents and punctuation removed, '&' equals 'and', trailing (YYYY) stripped."""
    s = strip_year_suffix(title or "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^\w\s]|_", "", s)
    return re.sub(r"\s+", " ", s).strip()


def tmdb_search_cache_key(title: str, year: int) -> str:
    return f"{normalize_title(title)}|{year}"


def _result_year(result: Dict[str, Any]) -> Optional[int]:
    date = result.get("release_date") or ""
    return int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None


def match_tmdb_search_results(title: str, year: int, results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Apply the match rule to one page of /3/search/movie results.

    Accepts a result only when exactly one result has the same normalized title
    (title or original_title) and the same year.
    """
    wanted = normalize_title(title)
    ids: List[int] = []
    for r in results:
        if _result_year(r) != year:
            continue
        if wanted in (normalize_title(r.get("title")), normalize_title(r.get("original_title"))):
            if r.get("id") not in ids:
                ids.append(r.get("id"))
    if not results:
        return {"outcome": "tmdb_no_results", "count": 0, "ids": []}
    if not ids:
        return {"outcome": "tmdb_no_exact_match", "count": len(results), "ids": []}
    if len(ids) > 1:
        return {"outcome": "tmdb_ambiguous", "count": len(ids), "ids": ids}
    return {"outcome": "matched", "count": len(results), "ids": ids}


def tmdb_search_message(outcome: str, title: str, year: Optional[int], name: str = "",
                        count: int = 0, ids: Optional[List[int]] = None, error: str = "") -> str:
    """Log line for each search outcome (design comment on issue #3)."""
    ids = ids or []
    if outcome == "missing_year":
        return f"skip: no year for '{name}', TMDB search not attempted"
    if outcome == "tmdb_no_results":
        return f"skip: TMDB search returned 0 results for '{title}' ({year})"
    if outcome == "tmdb_no_exact_match":
        return f"skip: TMDB search returned {count} results for '{title}' ({year}) with no exact matches"
    if outcome == "tmdb_ambiguous":
        return (f"skip: TMDB search returned {count} results with the same title and year for "
                f"'{title}' ({year}): ids={','.join(str(i) for i in ids)}")
    if outcome == "tmdb_search_error":
        return f"skip: TMDB search failed for '{title}' ({year}): {error}"
    if outcome == "matched":
        return f"TMDB search matched '{title}' ({year}) to id={ids[0]}"
    return f"skip: {outcome}"


def resolve_movie_tmdb_id(name: str, year_field: Any, cache: Dict[str, Any],
                          search: Optional[Callable[[str, int], List[Dict[str, Any]]]],
                          now: float) -> Dict[str, Any]:
    """Find a TMDB ID for a movie that Dispatcharr has none for.

    `search` is None when no TMDB request may be made (dry run): only cached
    matches are used then. Returns a dict with keys:
      tmdb_id    matched ID or None
      reason     skip_reasons counter name, None on a match
      message    log line
      searched   True when a TMDB request was made
    Misses are cached and searched again after 7 days. Failed requests are not cached.
    """
    year = extract_movie_year(name, year_field)
    if year is None:
        return {"tmdb_id": None, "reason": "missing_year", "searched": False,
                "message": tmdb_search_message("missing_year", "", None, name=name)}
    title = strip_year_suffix(name)
    key = tmdb_search_cache_key(title, year)
    entry = cache.get(key)
    if entry:
        if entry.get("id"):
            return {"tmdb_id": entry["id"], "reason": None, "searched": False,
                    "message": f"TMDB search cached match '{title}' ({year}) id={entry['id']}"}
        if now - float(entry.get("checked", 0)) < TMDB_SEARCH_MISS_RETRY_SECONDS:
            msg = tmdb_search_message(entry.get("outcome", ""), title, year,
                                      count=entry.get("count", 0), ids=entry.get("ids"))
            return {"tmdb_id": None, "reason": entry.get("outcome"), "searched": False,
                    "message": f"{msg} (cached)"}
    if search is None:
        return {"tmdb_id": None, "reason": "missing_tmdb_id", "searched": False,
                "message": f"skip: no TMDB ID for '{name}'"}
    try:
        results = search(title, year)
    except TmdbSearchError as e:
        return {"tmdb_id": None, "reason": "tmdb_search_error", "searched": True,
                "message": tmdb_search_message("tmdb_search_error", title, year, error=str(e))}
    m = match_tmdb_search_results(title, year, results)
    msg = tmdb_search_message(m["outcome"], title, year, count=m["count"], ids=m["ids"])
    if m["outcome"] == "matched":
        cache[key] = {"id": m["ids"][0], "checked": now}
        return {"tmdb_id": m["ids"][0], "reason": None, "searched": True, "message": msg}
    cache[key] = {"id": None, "outcome": m["outcome"], "count": m["count"], "ids": m["ids"], "checked": now}
    return {"tmdb_id": None, "reason": m["outcome"], "searched": True, "message": msg}


# ---------------------------------------------------------------------------
# Episode fetch for series (issue #2).
# Plain-data functions: no Django, no network. Clock, sleep, provider client
# and apply function are passed in.
# ---------------------------------------------------------------------------

SERIES_LOCK_PATH = "/data/strmvod_write_series.lock"
EPISODE_FETCH_ERROR_STOP = 5
TMDB_STATUS_RECHECK_SECONDS = 30 * 24 * 3600
RUNNING_TMDB_STATUSES = ("Returning Series", "In Production")


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def episode_pairs(episodes: Any) -> Set[Tuple[int, int]]:
    """Distinct (season, episode number) pairs in a get_series_info 'episodes' value."""
    pairs: Set[Tuple[int, int]] = set()
    if not isinstance(episodes, dict):
        return pairs
    for season, items in episodes.items():
        if not isinstance(items, list):
            continue
        for ep in items:
            if isinstance(ep, dict):
                pairs.add((_as_int(season), _as_int(ep.get("episode_num", 0))))
    return pairs


def classify_series_info(series_info: Any, stored_pairs: int) -> str:
    """'empty', 'shrunk' or 'apply' for a provider response, given the pairs stored for that account."""
    episodes = series_info.get("episodes") if isinstance(series_info, dict) else None
    count = len(episode_pairs(episodes))
    if count == 0:
        return "empty"
    if count < stored_pairs:
        return "shrunk"
    return "apply"


def describe_fetch_error(exc: BaseException) -> str:
    """Exception class and HTTP status only. The text of provider client errors embeds credentials."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__}" + (f" (HTTP {status})" if status else "")


def tmdb_status_needs_check(entry: Optional[Dict[str, Any]], now: float) -> bool:
    if not entry or not entry.get("tmdb_status_checked"):
        return True
    return now - float(entry["tmdb_status_checked"]) >= TMDB_STATUS_RECHECK_SECONDS


def build_fetch_queue(candidates: List[Dict[str, Any]], state: Dict[str, Any], now: float,
                      interval_s: float, cap: int,
                      status_of: Callable[[Dict[str, Any]], Optional[str]]) -> List[Dict[str, Any]]:
    """Series to fetch this run, in order, at most `cap`.

    candidates: one dict per series for the relation Dispatcharr's provider-info
    endpoint would pick, with keys key, tmdb_id, fetched, last_episode_refresh (epoch or None).
    1. Never-fetched series with a TMDB ID and no attempt within the interval.
    2. Fetched series whose TMDB status is running or unknown, with last refresh and
       last attempt both older than the interval, oldest refresh first. A series whose
       last outcome was not 'ok' is retried after the interval whatever its status.
    """
    def attempted_recently(c):
        entry = state.get(c["key"]) or {}
        return now - float(entry.get("last_attempt", 0)) < interval_s

    queue = [c for c in candidates if c["tmdb_id"] and not c["fetched"] and not attempted_recently(c)][:cap]
    refresh = [c for c in candidates
               if c["tmdb_id"] and c["fetched"] and not attempted_recently(c)
               and (c["last_episode_refresh"] is None or now - c["last_episode_refresh"] >= interval_s)]
    refresh.sort(key=lambda c: c["last_episode_refresh"] or 0)
    for c in refresh:
        if len(queue) >= cap:
            break
        if (state.get(c["key"]) or {}).get("last_outcome", "ok") != "ok":
            queue.append(c)
            continue
        status = status_of(c)
        if not status or status in RUNNING_TMDB_STATUSES:
            queue.append(c)
    return queue


def run_fetch_phase(queue: List[Dict[str, Any]], fetch: Callable[[Dict[str, Any]], Any],
                    stored_pairs: Callable[[Dict[str, Any]], int],
                    apply: Callable[[Dict[str, Any], Dict[str, Any]], bool],
                    sleep: Callable[[float], None], delay_s: float, now: Callable[[], float],
                    state: Dict[str, Any], log: Callable[[str], None]) -> Dict[str, Any]:
    """Fetch, check and apply episodes for each queued series.

    apply() returns True when Dispatcharr confirmed the refresh, False when it was rolled back.
    Five 'error' outcomes in a row end the phase. Never passes an empty result to apply().
    """
    counts = {"ok": 0, "empty": 0, "shrunk": 0, "error": 0}
    consecutive_errors = 0
    stop = None
    attempted = 0
    for i, c in enumerate(queue):
        if i:
            sleep(delay_s)
        attempted += 1
        try:
            info = fetch(c)
            kind = classify_series_info(info, stored_pairs(c))
            if kind == "apply":
                outcome = "ok" if apply(c, info["episodes"]) else "error"
                if outcome == "error":
                    log(f"[SERIES {c['series_id']}] episode fetch failed: apply not confirmed, rolled back")
            else:
                outcome = kind
                log(f"[SERIES {c['series_id']}] episode fetch {kind}: not applied")
        except Exception as e:
            outcome = "error"
            log(f"[SERIES {c['series_id']}] episode fetch failed: {describe_fetch_error(e)}")
        entry = state.setdefault(c["key"], {})
        entry["last_attempt"] = now()
        entry["last_outcome"] = outcome
        counts[outcome] += 1
        if outcome == "ok":
            consecutive_errors = 0
            log(f"[SERIES {c['series_id']}] episode fetch ok")
        elif outcome == "error":
            consecutive_errors += 1
            if consecutive_errors >= EPISODE_FETCH_ERROR_STOP:
                stop = f"{EPISODE_FETCH_ERROR_STOP} errors in a row"
                break
    return {"attempted": attempted, **counts, "stop": stop}


def try_lock(path: str):
    """Non-blocking exclusive file lock. Returns an open file to pass to release_lock, or None."""
    import fcntl
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def release_lock(f) -> None:
    import fcntl
    try:
        fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()


def existing_strm_files(series_dir: str) -> Set[str]:
    """.strm files already under a series folder (kept by cleanup while the series has no stored episodes)."""
    found: Set[str] = set()
    for dirpath, _dirs, files in os.walk(series_dir):
        for f in files:
            if f.lower().endswith(".strm"):
                found.add(os.path.normpath(os.path.join(dirpath, f)))
    return found


class Plugin:
    """VOD .STRM Writer Plugin for Dispatcharr proxy."""

    name = "VOD .STRM Writer (Proxy)"
    version = "0.5.3"
    description = "Writes .strm and .nfo files for Movies & Series using Dispatcharr proxy."

    fields = [
        {"id": "dispatcharr_host", "label": "Dispatcharr Host (host:port)", "type": "string", "default": "tv.local:9191", "help_text": "NO scheme. Example: tv.local:9191"},
        {"id": "tmdb_api_key", "label": "TMDB API Key (optional)", "type": "string", "default": "", "help_text": "Get free API key from themoviedb.org. If empty, uses original names."},
        {"id": "write_nfo_files", "label": "Write NFO Files", "type": "boolean", "default": False, "help_text": "Write .nfo metadata files for Jellyfin/Emby/Plex. Requires TMDB API key."},
        {"id": "movies_root", "label": "Movies Root", "type": "string", "default": "/vod/movies"},
        {"id": "series_root", "label": "Series Root", "type": "string", "default": "/vod/series"},
        {"id": "probe_urls", "label": "Probe URLs (HEAD)", "type": "boolean", "default": False},
        {"id": "cleanup_removed", "label": "Remove Stale .strm", "type": "boolean", "default": False},
        {"id": "dry_run", "label": "Dry Run", "type": "boolean", "default": False, "help_text": "Simulates the run without writing or deleting files. Limits processing to 1000 items. Note: Scheduled runs always run for real."},
        {"id": "verbose", "label": "Verbose Per-Item Logs", "type": "boolean", "default": True},
        {"id": "debug_log", "label": "Debug Logging", "type": "boolean", "default": False, "help_text": "Write detailed debug logs to /data/vod_strm_debug.log (file is overwritten each run)"},
        {"id": "scheduled_times_movies", "label": "Movie Schedule (24-hour format)", "type": "string", "default": "", "placeholder": "0300,1500", "help_text": "Comma-separated times to run movies daily (HHMM format). Example: 0300,1500. Leave blank to disable. Uses system timezone."},
        {"id": "episode_fetch_delay_ms", "label": "Delay Between Episode Fetches (ms)", "type": "number", "default": 500, "help_text": "Pause between provider requests when fetching series episodes."},
        {"id": "episode_fetch_max_per_run", "label": "Maximum Series Fetched Per Run", "type": "number", "default": 500, "help_text": "Cap on provider requests for episodes per Write Series run."},
        {"id": "episode_refresh_interval_days", "label": "Refresh Interval for Running Series (days)", "type": "number", "default": 7, "help_text": "Series that TMDB lists as still running are refetched after this many days. Failed fetches are retried after the same interval."},
        {"id": "scheduled_times_series", "label": "Series Schedule (24-hour format)", "type": "string", "default": "", "placeholder": "0400,1600", "help_text": "Comma-separated times to run series daily (HHMM format). Example: 0400,1600. Leave blank to disable. Uses system timezone."},
    ]

    actions = [
        {"id": "write_movies", "label": "Write Movie .STRM Files"},
        {"id": "write_series", "label": "Write Series .STRM Files"},
    ]

    def __init__(self):
        self.last_tmdb_request = 0
        self.settings_file = "/data/vod_strm_settings.json"
        self.debug_log_file = "/data/vod_strm_debug.log"
        self.debug_logger = None
        self._load_settings()

    def _setup_debug_logger(self, enabled):
        """Setup or teardown debug file logger"""
        global _debug_logger
        
        if not enabled:
            with _debug_lock:
                _debug_logger = None
            self.debug_logger = None
            return

        with open(self.debug_log_file, 'w') as f:
            f.write(f"=== VOD STRM Debug Log - {datetime.now().isoformat()} ===\n\n")

        class DebugLogger:
            def __init__(self, filepath):
                self.filepath = filepath

            def log(self, msg):
                try:
                    with _debug_lock:
                        with open(self.filepath, 'a') as f:
                            f.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                except Exception:
                    pass

        with _debug_lock:
            _debug_logger = DebugLogger(self.debug_log_file)
        self.debug_logger = _debug_logger

    def _load_settings(self):
        """Load saved settings from disk and start scheduler"""
        try:
            if os.path.exists(self.settings_file):
                with open(self.settings_file, 'r') as f:
                    self.saved_settings = json.load(f)
                    self._start_background_scheduler(self.saved_settings)
            else:
                self.saved_settings = {}
        except Exception:
            self.saved_settings = {}

    def _save_settings(self, settings):
        """Save settings to disk"""
        try:
            with open(self.settings_file, 'w') as f:
                json.dump(settings, f, indent=2)
            self.saved_settings = settings
        except Exception:
            pass

    def _parse_scheduled_times(self, scheduled_times_str):
        """Parse scheduled times string into list of datetime.time objects"""
        if not scheduled_times_str or not scheduled_times_str.strip():
            return []
        times = []
        for time_str in scheduled_times_str.split(','):
            time_str = time_str.strip()
            if len(time_str) == 4 and time_str.isdigit():
                hour = int(time_str[:2])
                minute = int(time_str[2:])
                if 0 <= hour <= 23 and 0 <= minute <= 59:
                    times.append(datetime.strptime(time_str, "%H%M").time())
        return times

    def _start_background_scheduler(self, settings):
        """Start background thread for scheduled runs"""
        global _bg_thread

        movies_times_str = settings.get("scheduled_times_movies", "").strip()
        series_times_str = settings.get("scheduled_times_series", "").strip()

        if not movies_times_str and not series_times_str:
            return

        movies_times = self._parse_scheduled_times(movies_times_str)
        series_times = self._parse_scheduled_times(series_times_str)

        if not movies_times and not series_times:
            return

        if _bg_thread and _bg_thread.is_alive():
            _stop_event.set()
            _bg_thread.join(timeout=5)
            _stop_event.clear()

        def scheduler_loop():
            import logging
            from django.utils import timezone as django_tz
            logger = logging.getLogger("vod_strm_scheduler")
            last_run_date = {"movies": None, "series": None}

            while not _stop_event.is_set():
                try:
                    now = django_tz.now()
                    current_date = now.date()

                    for scheduled_time in movies_times:
                        scheduled_dt = django_tz.make_aware(datetime.combine(current_date, scheduled_time))
                        time_diff = (scheduled_dt - now).total_seconds()

                        if -30 <= time_diff <= 30 and last_run_date["movies"] != current_date:
                            logger.info(f"Scheduled movie scan triggered at {now.strftime('%Y-%m-%d %H:%M %Z')}")
                            if _debug_logger:
                                _debug_logger.log(f"=== SCHEDULED MOVIE SCAN TRIGGERED at {now.strftime('%Y-%m-%d %H:%M %Z')} ===")
                            try:
                                scheduled_settings = settings.copy()
                                scheduled_settings["dry_run"] = False
                                result = self._write_movies(scheduled_settings, logger)
                                logger.info(f"Scheduled movie scan completed: {result.get('message', 'Done')}")
                            except Exception as e:
                                logger.error(f"Error in scheduled movie scan: {e}")
                            last_run_date["movies"] = current_date
                            break

                    for scheduled_time in series_times:
                        scheduled_dt = django_tz.make_aware(datetime.combine(current_date, scheduled_time))
                        time_diff = (scheduled_dt - now).total_seconds()

                        if -30 <= time_diff <= 30 and last_run_date["series"] != current_date:
                            logger.info(f"Scheduled series scan triggered at {now.strftime('%Y-%m-%d %H:%M %Z')}")
                            if _debug_logger:
                                _debug_logger.log(f"=== SCHEDULED SERIES SCAN TRIGGERED at {now.strftime('%Y-%m-%d %H:%M %Z')} ===")
                            try:
                                scheduled_settings = settings.copy()
                                scheduled_settings["dry_run"] = False
                                result = self._write_series_locked(scheduled_settings, logger)
                                logger.info(f"Scheduled series scan completed: {result.get('message', 'Done')}")
                            except Exception as e:
                                logger.error(f"Error in scheduled series scan: {e}")
                            last_run_date["series"] = current_date
                            break

                    _stop_event.wait(30)
                except Exception as e:
                    logger.error(f"Error in scheduler loop: {e}")
                    _stop_event.wait(60)

        _bg_thread = threading.Thread(target=scheduler_loop, name="vod-strm-scheduler", daemon=True)
        _bg_thread.start()

    def _stop_background_scheduler(self):
        """Stop background scheduler thread"""
        global _bg_thread
        if _bg_thread and _bg_thread.is_alive():
            _stop_event.set()
            _bg_thread.join(timeout=5)
            _stop_event.clear()

    def _escape_xml(self, text: str) -> str:
        """Escape special XML characters."""
        if not text:
            return ""
        text = str(text)
        text = text.replace("&", "&amp;")
        text = text.replace("<", "&lt;")
        text = text.replace(">", "&gt;")
        text = text.replace('"', "&quot;")
        text = text.replace("'", "&apos;")
        return text

    def _tmdb_lookup_movie(self, tmdb_id: int, api_key: str, logger: Any) -> Optional[Dict[str, Any]]:
        """Lookup movie details from TMDB."""
        try:
            elapsed = time.time() - self.last_tmdb_request
            if elapsed < TMDB_RATE_LIMIT_DELAY:
                time.sleep(TMDB_RATE_LIMIT_DELAY - elapsed)
            url = f"https://api.themoviedb.org/3/movie/{tmdb_id}?api_key={api_key}"
            response = requests.get(url, timeout=DEFAULT_TIMEOUT)
            self.last_tmdb_request = time.time()
            if response.status_code == 200:
                return response.json()
            else:
                logger.warning("TMDB movie lookup failed for ID %s: %s", tmdb_id, response.status_code)
                return None
        except Exception as e:
            logger.warning("TMDB movie lookup error for ID %s: %s", tmdb_id, e)
            return None

    def _tmdb_search_movie(self, title: str, year: int, api_key: str) -> List[Dict[str, Any]]:
        """Search TMDB by title and year. Raises TmdbSearchError without the URL (it holds the key)."""
        elapsed = time.time() - self.last_tmdb_request
        if elapsed < TMDB_RATE_LIMIT_DELAY:
            time.sleep(TMDB_RATE_LIMIT_DELAY - elapsed)
        try:
            response = requests.get(
                "https://api.themoviedb.org/3/search/movie",
                params={"api_key": api_key, "query": title, "primary_release_year": year},
                timeout=DEFAULT_TIMEOUT,
            )
        except Exception as e:
            raise TmdbSearchError(type(e).__name__) from None
        finally:
            self.last_tmdb_request = time.time()
        if response.status_code != 200:
            raise TmdbSearchError(f"HTTP {response.status_code}")
        try:
            return list(response.json().get("results") or [])
        except Exception as e:
            raise TmdbSearchError(type(e).__name__) from None

    def _tmdb_lookup_series(self, tmdb_id: int, api_key: str, logger: Any) -> Optional[Dict[str, Any]]:
        """Lookup series details from TMDB."""
        try:
            elapsed = time.time() - self.last_tmdb_request
            if elapsed < TMDB_RATE_LIMIT_DELAY:
                time.sleep(TMDB_RATE_LIMIT_DELAY - elapsed)
            url = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={api_key}"
            response = requests.get(url, timeout=DEFAULT_TIMEOUT)
            self.last_tmdb_request = time.time()
            if response.status_code == 200:
                return response.json()
            else:
                logger.warning("TMDB series lookup failed for ID %s: %s", tmdb_id, response.status_code)
                return None
        except Exception as e:
            logger.warning("TMDB series lookup error for ID %s: %s", tmdb_id, e)
            return None

    def _write_movie_nfo(self, filepath: str, tmdb_data: Dict[str, Any], dry_run: bool) -> bool:
        """Write movie NFO file."""
        if dry_run:
            return False
        try:
            nfo_path = filepath.rsplit('.', 1)[0] + '.nfo'
            title = tmdb_data.get("title", "")
            original_title = tmdb_data.get("original_title", "")
            plot = tmdb_data.get("overview", "")
            rating = tmdb_data.get("vote_average", 0)
            year = tmdb_data.get("release_date", "")[:4] if tmdb_data.get("release_date") else ""
            runtime = tmdb_data.get("runtime", 0)
            tmdb_id = tmdb_data.get("id", "")
            poster = f"https://image.tmdb.org/t/p/original{tmdb_data.get('poster_path')}" if tmdb_data.get("poster_path") else ""
            fanart = f"https://image.tmdb.org/t/p/original{tmdb_data.get('backdrop_path')}" if tmdb_data.get("backdrop_path") else ""
            genres = [g.get("name", "") for g in tmdb_data.get("genres", [])]

            nfo_content = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<movie>\n'
            nfo_content += f'  <title>{self._escape_xml(title)}</title>\n'
            if original_title and original_title != title:
                nfo_content += f'  <originaltitle>{self._escape_xml(original_title)}</originaltitle>\n'
            nfo_content += f'  <plot>{self._escape_xml(plot)}</plot>\n'
            nfo_content += f'  <rating>{rating}</rating>\n'
            nfo_content += f'  <year>{year}</year>\n'
            if runtime:
                nfo_content += f'  <runtime>{runtime}</runtime>\n'
            nfo_content += f'  <tmdbid>{tmdb_id}</tmdbid>\n'
            if poster:
                nfo_content += f'  <thumb>{poster}</thumb>\n'
            if fanart:
                nfo_content += f'  <fanart>{fanart}</fanart>\n'
            for genre in genres:
                nfo_content += f'  <genre>{self._escape_xml(genre)}</genre>\n'
            nfo_content += '</movie>\n'

            tmp = f"{nfo_path}.tmp-{int(time.time() * 1000)}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(nfo_content)
            os.replace(tmp, nfo_path)
            return True
        except Exception:
            return False

    def _write_tvshow_nfo(self, series_dir: str, tmdb_data: Dict[str, Any], dry_run: bool) -> bool:
        """Write tvshow.nfo file."""
        if dry_run:
            return False
        try:
            nfo_path = os.path.join(series_dir, "tvshow.nfo")
            title = tmdb_data.get("name", "")
            original_title = tmdb_data.get("original_name", "")
            plot = tmdb_data.get("overview", "")
            rating = tmdb_data.get("vote_average", 0)
            year = tmdb_data.get("first_air_date", "")[:4] if tmdb_data.get("first_air_date") else ""
            tmdb_id = tmdb_data.get("id", "")
            poster = f"https://image.tmdb.org/t/p/original{tmdb_data.get('poster_path')}" if tmdb_data.get("poster_path") else ""
            fanart = f"https://image.tmdb.org/t/p/original{tmdb_data.get('backdrop_path')}" if tmdb_data.get("backdrop_path") else ""
            genres = [g.get("name", "") for g in tmdb_data.get("genres", [])]

            nfo_content = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<tvshow>\n'
            nfo_content += f'  <title>{self._escape_xml(title)}</title>\n'
            if original_title and original_title != title:
                nfo_content += f'  <originaltitle>{self._escape_xml(original_title)}</originaltitle>\n'
            nfo_content += f'  <plot>{self._escape_xml(plot)}</plot>\n'
            nfo_content += f'  <rating>{rating}</rating>\n'
            nfo_content += f'  <year>{year}</year>\n'
            nfo_content += f'  <tmdbid>{tmdb_id}</tmdbid>\n'
            if poster:
                nfo_content += f'  <thumb>{poster}</thumb>\n'
            if fanart:
                nfo_content += f'  <fanart>{fanart}</fanart>\n'
            for genre in genres:
                nfo_content += f'  <genre>{self._escape_xml(genre)}</genre>\n'
            nfo_content += '</tvshow>\n'

            tmp = f"{nfo_path}.tmp-{int(time.time() * 1000)}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(nfo_content)
            os.replace(tmp, nfo_path)
            return True
        except Exception:
            return False

    def _write_episode_nfo(self, filepath: str, episode: Dict[str, Any], season_num: int, tmdb_api_key: str, series_tmdb_id: int, logger: Any, dry_run: bool) -> bool:
        """Write episode NFO file."""
        if dry_run or not tmdb_api_key:
            return False
        try:
            elapsed = time.time() - self.last_tmdb_request
            if elapsed < TMDB_RATE_LIMIT_DELAY:
                time.sleep(TMDB_RATE_LIMIT_DELAY - elapsed)
            ep_num = episode.get("episode_number", 0)
            url = f"https://api.themoviedb.org/3/tv/{series_tmdb_id}/season/{season_num}/episode/{ep_num}?api_key={tmdb_api_key}"
            response = requests.get(url, timeout=DEFAULT_TIMEOUT)
            self.last_tmdb_request = time.time()
            if response.status_code != 200:
                return False
            tmdb_ep_data = response.json()
            nfo_path = filepath.rsplit('.', 1)[0] + '.nfo'
            title = tmdb_ep_data.get("name", "")
            plot = tmdb_ep_data.get("overview", "")
            rating = tmdb_ep_data.get("vote_average", 0)
            aired = tmdb_ep_data.get("air_date", "")
            still = f"https://image.tmdb.org/t/p/original{tmdb_ep_data.get('still_path')}" if tmdb_ep_data.get("still_path") else ""

            nfo_content = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<episodedetails>\n'
            nfo_content += f'  <title>{self._escape_xml(title)}</title>\n'
            nfo_content += f'  <season>{season_num}</season>\n'
            nfo_content += f'  <episode>{ep_num}</episode>\n'
            nfo_content += f'  <plot>{self._escape_xml(plot)}</plot>\n'
            nfo_content += f'  <rating>{rating}</rating>\n'
            if aired:
                nfo_content += f'  <aired>{aired}</aired>\n'
            if still:
                nfo_content += f'  <thumb>{still}</thumb>\n'
            nfo_content += '</episodedetails>\n'

            tmp = f"{nfo_path}.tmp-{int(time.time() * 1000)}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(nfo_content)
            os.replace(tmp, nfo_path)
            return True
        except Exception:
            return False

    def _get_movie_name_and_year(self, movie: Dict[str, Any], tmdb_api_key: str, tmdb_cache: Dict[str, Any], logger: Any, verbose: bool) -> Tuple[str, Optional[int], Optional[Dict[str, Any]]]:
        """Get movie name and year using TMDB if available."""
        movie_id = movie.get("id")
        tmdb_id = movie.get("tmdb_id")
        original_name = movie.get("name")
        original_year = movie.get("year")
        cache_key = f"movie_{tmdb_id}"
        if tmdb_id and cache_key in tmdb_cache:
            cached = tmdb_cache[cache_key]
            if verbose:
                logger.info("[MOVIE %s] Using cached TMDB data", movie_id)
            return cached.get("title", original_name), cached.get("year", original_year), cached.get("full_data")
        if tmdb_api_key and tmdb_id:
            if verbose:
                logger.info("[MOVIE %s] Looking up TMDB ID %s", movie_id, tmdb_id)
            tmdb_data = self._tmdb_lookup_movie(tmdb_id, tmdb_api_key, logger)
            if tmdb_data:
                title = tmdb_data.get("title", original_name)
                release_date = tmdb_data.get("release_date", "")
                year = int(release_date[:4]) if release_date and len(release_date) >= 4 else original_year
                tmdb_cache[cache_key] = {"title": title, "year": year, "full_data": tmdb_data}
                if verbose:
                    logger.info("[MOVIE %s] TMDB lookup success: '%s' (%s)", movie_id, title, year)
                return title, year, tmdb_data
        if verbose:
            if not tmdb_api_key:
                logger.info("[MOVIE %s] Using original name (no TMDB API key)", movie_id)
            elif not tmdb_id:
                logger.info("[MOVIE %s] Using original name (no TMDB ID): '%s'", movie_id, original_name)
            else:
                logger.info("[MOVIE %s] Using original name (TMDB lookup failed): '%s'", movie_id, original_name)
        return original_name, original_year, None

    def _get_series_name_and_year(self, series: Dict[str, Any], tmdb_api_key: str, tmdb_cache: Dict[str, Any], logger: Any, verbose: bool) -> Tuple[str, Optional[int], Optional[Dict[str, Any]]]:
        """Get series name and year using TMDB if available."""
        series_id = series.get("id")
        tmdb_id = series.get("tmdb_id")
        original_name = series.get("name")
        original_year = series.get("year")
        cache_key = f"series_{tmdb_id}"
        if tmdb_id and cache_key in tmdb_cache:
            cached = tmdb_cache[cache_key]
            if verbose:
                logger.info("[SERIES %s] Using cached TMDB data", series_id)
            return cached.get("name", original_name), cached.get("year", original_year), cached.get("full_data")
        if tmdb_api_key and tmdb_id:
            if verbose:
                logger.info("[SERIES %s] Looking up TMDB ID %s", series_id, tmdb_id)
            tmdb_data = self._tmdb_lookup_series(tmdb_id, tmdb_api_key, logger)
            if tmdb_data:
                name = tmdb_data.get("name", original_name)
                first_air_date = tmdb_data.get("first_air_date", "")
                year = int(first_air_date[:4]) if first_air_date and len(first_air_date) >= 4 else original_year
                tmdb_cache[cache_key] = {"name": name, "year": year, "full_data": tmdb_data}
                if verbose:
                    logger.info("[SERIES %s] TMDB lookup success: '%s' (%s)", series_id, name, year)
                return name, year, tmdb_data
        if verbose:
            if not tmdb_api_key:
                logger.info("[SERIES %s] Using original name (no TMDB API key)", series_id)
            elif not tmdb_id:
                logger.info("[SERIES %s] Using original name (no TMDB ID): '%s'", series_id, original_name)
            else:
                logger.info("[SERIES %s] Using original name (TMDB lookup failed): '%s'", series_id, original_name)
        return original_name, original_year, None

    def _fetch_movies(self, dry_run: bool = False) -> List[Dict[str, Any]]:
        """Fetch movies from the database via ORM."""
        from apps.vod.models import Movie
        qs = Movie.objects.filter(
            m3u_relations__m3u_account__is_active=True
        ).distinct().only('id', 'uuid', 'name', 'year', 'tmdb_id')
        if dry_run:
            qs = qs[:DRY_RUN_LIMIT]
        return [
            {"id": m.id, "uuid": str(m.uuid), "name": m.name, "year": m.year, "tmdb_id": m.tmdb_id}
            for m in qs
        ]

    def _fetch_series(self, dry_run: bool = False) -> List[Dict[str, Any]]:
        """Fetch series from the database via ORM."""
        from apps.vod.models import Series
        qs = Series.objects.filter(
            m3u_relations__m3u_account__is_active=True
        ).distinct().only('id', 'uuid', 'name', 'year', 'tmdb_id')
        if dry_run:
            qs = qs[:DRY_RUN_LIMIT]
        return [
            {"id": s.id, "uuid": str(s.uuid), "name": s.name, "year": s.year, "tmdb_id": s.tmdb_id}
            for s in qs
        ]

    def _fetch_episodes(self, series_id: int) -> List[Dict[str, Any]]:
        """Fetch episodes for a series from the database via ORM."""
        from apps.vod.models import Episode
        qs = Episode.objects.filter(series_id=series_id).order_by('season_number', 'episode_number')
        return [
            {"id": e.id, "uuid": str(e.uuid), "name": e.name,
             "season_number": e.season_number, "episode_number": e.episode_number}
            for e in qs
        ]

    def _probe_url(self, url: str) -> bool:
        """Check if URL is accessible via HEAD request."""
        try:
            response = requests.head(url, timeout=DEFAULT_TIMEOUT, allow_redirects=True)
            return 200 <= response.status_code < 400
        except Exception:
            return False

    def _build_movie_url(self, host: str, uuid: str) -> str:
        """Build proxy URL for movie."""
        return f"http://{normalize_host(host)}/proxy/vod/movie/{uuid}"

    def _build_episode_url(self, host: str, uuid: str) -> str:
        """Build proxy URL for episode."""
        return f"http://{normalize_host(host)}/proxy/vod/episode/{uuid}"
    


    def _cleanup_stale_files(
        self,
        root: str,
        live_paths: Set[str],
        logger: Any,
        dry_run: bool,
        *,
        allow_root_delete: bool = False,  # explicit root protection (default: keep root)
    ) -> Tuple[int, List[str]]:
        """
        Remove .strm files not in live_paths and, in the same pass, remove any dir
        whose subtree contains no .strm files anywhere. The root dir is preserved
        unless allow_root_delete=True.
    
        Returns:
            removed_count: number of .strm files removed
            notes: log of actions and failures
        """
        removed_count = 0
        notes: List[str] = []
    
        # Normalize for reliable comparisons (normpath + normcase helps on Windows).
        norm = lambda p: os.path.normcase(os.path.normpath(p))
        root_norm = norm(root)
        live_paths_norm = {norm(p) for p in live_paths}
    
        # Track whether each processed dir's subtree has any live .strm.
        contains_strm: Dict[str, bool] = {}
    
        # Bottom-up walk so children's state is known before deciding on parent.
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            dirpath_norm = norm(dirpath)
    
            # 1) Remove stale .strm files in this dir
            strm_files = [f for f in filenames if f.lower().endswith(".strm")]
            for f in strm_files:
                file_abs = os.path.join(dirpath, f)
                file_norm = norm(file_abs)
                if file_norm not in live_paths_norm:
                    if dry_run:
                        notes.append(f"dry_remove: {file_abs}")
                    else:
                        try:
                            os.remove(file_abs)
                            removed_count += 1
                            notes.append(f"removed: {file_abs}")
                        except Exception as e:
                            notes.append(f"remove_failed: {file_abs} ({e})")
    
            # 2) Determine if this dir's subtree contains any live .strm files
            #    (stale ones were/would be removed above).
            has_live_strm_here = any(
                norm(os.path.join(dirpath, f)) in live_paths_norm
                for f in strm_files
            )
            has_strm_in_children = any(
                contains_strm.get(norm(os.path.join(dirpath, d)), False)
                for d in dirnames
            )
            subtree_has_strm = has_live_strm_here or has_strm_in_children
            contains_strm[dirpath_norm] = subtree_has_strm
    
            # 3) If no .strm anywhere in this dir's subtree, remove the dir
            is_root = (dirpath_norm == root_norm)
            if not subtree_has_strm:
                # Protect root dir unless explicitly allowed
                if is_root and not allow_root_delete:
                    if dry_run:
                        notes.append(f"skip root dir (no .strm anywhere): {dirpath}")
                    else:
                        notes.append(f"skipped root dir (no .strm anywhere): {dirpath}")
                    continue
    
                if dry_run:
                    notes.append(f"dry_remove dir (no .strm anywhere): {dirpath}")
                else:
                    try:
                        shutil.rmtree(dirpath)
                        notes.append(f"removed dir (no .strm anywhere): {dirpath}")
                    except Exception as e:
                        notes.append(f"failed to remove dir: {dirpath} ({e})")
    
        return removed_count, notes
    
    def _write_series_locked(self, settings: Dict[str, Any], logger: Any, lock=None) -> Dict[str, Any]:
        """Run _write_series under the whole-run lock. Acquires it unless the caller already holds it."""
        if lock is None:
            lock = try_lock(SERIES_LOCK_PATH)
            if lock is None:
                logger.info("write_series already running")
                return {"status": "error", "message": "already running"}
        try:
            return self._write_series(settings, logger)
        except Exception:
            logger.exception("write_series failed")
            return {"status": "error", "message": "write_series failed"}
        finally:
            release_lock(lock)

    def _series_relations(self) -> Dict[int, Dict[str, Any]]:
        """Per series, the relation Dispatcharr's provider-info endpoint picks:
        highest-priority active account, lowest relation id."""
        from apps.vod.models import M3USeriesRelation
        rels = (M3USeriesRelation.objects.filter(m3u_account__is_active=True)
                .select_related("series")
                .order_by("series_id", "-m3u_account__priority", "id"))
        out: Dict[int, Dict[str, Any]] = {}
        for r in rels:
            if r.series_id in out:
                continue
            out[r.series_id] = {
                "key": f"{r.m3u_account_id}:{r.external_series_id}",
                "series_id": r.series_id,
                "relation_id": r.id,
                "account_id": r.m3u_account_id,
                "external_series_id": r.external_series_id,
                "tmdb_id": (r.series.tmdb_id or "").strip(),
                "fetched": bool((r.custom_properties or {}).get("episodes_fetched")),
                "last_episode_refresh": r.last_episode_refresh.timestamp() if r.last_episode_refresh else None,
            }
        return out

    def _xc_client(self, account: Any) -> Any:
        """Provider client for an account. Replaced by canned responses in integration tests."""
        from core.xtream_codes import Client as XtreamCodesClient
        return XtreamCodesClient(account.server_url, account.username, account.password,
                                 account.get_user_agent().user_agent)

    def _apply_episodes(self, c: Dict[str, Any], episodes: Dict[str, Any]) -> bool:
        """Hand a provider response to Dispatcharr inside a transaction; roll back unless
        the relation's last_episode_refresh advanced."""
        from django.db import transaction
        from apps.vod.models import M3USeriesRelation
        from apps.vod import tasks as vod_tasks

        class NotConfirmed(Exception):
            pass

        try:
            with transaction.atomic():
                rel = M3USeriesRelation.objects.select_related("m3u_account", "series").get(id=c["relation_id"])
                before = rel.last_episode_refresh
                vod_tasks.refresh_series_episodes(rel.m3u_account, rel.series, rel.external_series_id,
                                                  episodes_data=episodes)
                after = M3USeriesRelation.objects.get(id=rel.id).last_episode_refresh
                if after is None or (before is not None and after <= before):
                    raise NotConfirmed()
        except NotConfirmed:
            return False
        return True

    def _stored_pairs(self, c: Dict[str, Any]) -> int:
        from apps.vod.models import Episode
        return (Episode.objects.filter(series_id=c["series_id"], m3u_relations__m3u_account_id=c["account_id"])
                .values_list("season_number", "episode_number").distinct().count())

    def _episode_fetch_phase(self, settings: Dict[str, Any], state: Dict[str, Any],
                             tmdb_api_key: str, logger: Any) -> Dict[str, Any]:
        """Fetch episodes from the provider for queued series, then apply them in Dispatcharr."""
        from apps.m3u.models import M3UAccount

        def int_setting(key, default):
            try:
                return max(0, int(settings.get(key, default)))
            except (TypeError, ValueError):
                return default

        delay_s = int_setting("episode_fetch_delay_ms", 500) / 1000.0
        cap = int_setting("episode_fetch_max_per_run", 500)
        interval_s = int_setting("episode_refresh_interval_days", 7) * 24 * 3600
        now = time.time()

        def status_of(c):
            entry = state.setdefault(c["key"], {})
            if tmdb_api_key and tmdb_status_needs_check(entry, now):
                data = self._tmdb_lookup_series(c["tmdb_id"], tmdb_api_key, logger)
                if data:
                    entry["tmdb_status"] = data.get("status")
                    entry["tmdb_status_checked"] = now
            return entry.get("tmdb_status")

        candidates = sorted(self._series_relations().values(), key=lambda c: c["series_id"])
        queue = build_fetch_queue(candidates, state, now, interval_s, cap, status_of)
        logger.info("Episode fetch: %d series queued (cap %d, delay %d ms)", len(queue), cap, int(delay_s * 1000))

        clients: Dict[int, Any] = {}

        def fetch(c):
            client = clients.get(c["account_id"])
            if client is None:
                client = self._xc_client(M3UAccount.objects.get(id=c["account_id"]))
                clients[c["account_id"]] = client
            return client.get_series_info(c["external_series_id"])

        try:
            summary = run_fetch_phase(queue, fetch, self._stored_pairs, self._apply_episodes, time.sleep,
                                      delay_s, time.time, state, logger.info)
        finally:
            for client in clients.values():
                try:
                    client.close()
                except Exception:
                    pass
        return summary

    def _write_movies(self, settings: Dict[str, Any], logger: Any) -> Dict[str, Any]:
        """Write .strm files for movies."""
        root = settings.get("movies_root", "/vod/movies")
        dry_run = bool(settings.get("dry_run", False))
        verbose = bool(settings.get("verbose", True))
        probe = bool(settings.get("probe_urls", False))
        cleanup = bool(settings.get("cleanup_removed", False))
        write_nfo = bool(settings.get("write_nfo_files", False))
        dispatch_host = normalize_host(settings.get("dispatcharr_host", "tv.local:9191"))
        tmdb_api_key = settings.get("tmdb_api_key", "").strip()
        debug_log = bool(settings.get("debug_log", False))

        self._setup_debug_logger(debug_log)

        # Wrap logger to write to both django logs and debug file
        logger = DualLogger(logger, self.debug_logger)

        logger.info("=== STARTING MOVIE PROCESSING ===")
        logger.info("Root: %s, Dry Run: %s, TMDB: %s", root, dry_run, 'enabled' if tmdb_api_key else 'disabled')

        logger.info("Starting movie .strm generation (root: %s, dry_run: %s)", root, dry_run)
        if tmdb_api_key and not dry_run:
            logger.info("TMDB lookups enabled")
            if write_nfo:
                logger.info("NFO file generation enabled")
        elif tmdb_api_key and dry_run:
            logger.info("TMDB lookups disabled for dry run")

        ensure_dir(root)
        logger.info("Fetching movies from database...")

        rows = self._fetch_movies(dry_run=dry_run)
        logger.info("Fetched %d movies from database", len(rows))
        logger.info("Total movies fetched: %d", len(rows))

        manifest = load_manifest(root)
        manifest_files = manifest.get("files", {})
        tmdb_cache = manifest.get("tmdb_cache", {})
        search_cache = manifest.get("tmdb_search_cache", {})
        tmdb_searches = 0
        search = None
        if tmdb_api_key and not dry_run:
            search = lambda title, year: self._tmdb_search_movie(title, year, tmdb_api_key)
        live_paths = set()
        created = updated = skipped = errors = 0
        reasons: Dict[str, int] = {}
        logger.info("Processing %d movies...", len(rows))

        for idx, movie in enumerate(rows):
            movie_id = movie.get("id")
            uuid = movie.get("uuid")
            if idx > 0 and idx % 50 == 0:
                logger.info("Progress: %d/%d movies processed", idx, len(rows))
            if not uuid:
                skipped += 1
                reasons["missing_uuid"] = reasons.get("missing_uuid", 0) + 1
                if verbose:
                    logger.info("[MOVIE %s] skip: missing_uuid", movie_id)
                continue

            tmdb_id = (movie.get("tmdb_id") or "").strip()
            if not tmdb_id and tmdb_api_key:
                found = resolve_movie_tmdb_id(movie.get("name") or "", movie.get("year"), search_cache, search, time.time())
                if found["searched"]:
                    tmdb_searches += 1
                if found["tmdb_id"]:
                    tmdb_id = str(found["tmdb_id"])
                    movie = dict(movie, tmdb_id=tmdb_id)
                    if verbose or found["searched"]:
                        logger.info("[MOVIE %s] %s", movie_id, found["message"])
                else:
                    skipped += 1
                    reasons[found["reason"]] = reasons.get(found["reason"], 0) + 1
                    logger.info("[MOVIE %s] %s", movie_id, found["message"])
                    continue
            if not tmdb_id:
                skipped += 1
                reasons["missing_tmdb_id"] = reasons.get("missing_tmdb_id", 0) + 1
                logger.info("[MOVIE %s] skip: no TMDB ID for '%s'", movie_id, movie.get("name"))
                continue

            tmdb_data = None
            if tmdb_api_key and not dry_run:
                name, year, tmdb_data = self._get_movie_name_and_year(movie, tmdb_api_key, tmdb_cache, logger, verbose)
            else:
                name = movie.get("name")
                year = movie.get("year")

            movie_base_name = f"{safe_name(name or f'movie-{movie_id}')}{f' ({year})' if year else ''}"
            movie_folder_name = f"{movie_base_name} [tmdbid={tmdb_id}]"
            movie_folder = os.path.join(root, movie_folder_name)
            ensure_dir(movie_folder)
            filename = f"{movie_base_name}.strm"
            filepath = os.path.join(movie_folder, filename)
            url = self._build_movie_url(dispatch_host, uuid)

            if probe and not self._probe_url(url):
                skipped += 1
                reasons["probe_failed"] = reasons.get("probe_failed", 0) + 1
                if verbose:
                    logger.info("[MOVIE %s] skip: probe_failed %s", movie_id, url)
                continue

            changed, reason = write_text_if_changed(filepath, url + "\n", dry_run)
            normalized_path = os.path.normpath(filepath)
            live_paths.add(normalized_path)

            if changed and reason == "written":
                if normalized_path in manifest_files:
                    updated += 1
                else:
                    created += 1
                manifest_files[normalized_path] = {"uuid": uuid, "type": "movie", "id": movie_id}
                if verbose:
                    logger.info("[MOVIE %s] wrote %s", movie_id, filepath)
            else:
                skipped += 1
                reasons[reason] = reasons.get(reason, 0) + 1
                if verbose and reason != 'unchanged':
                    logger.info("[MOVIE %s] skip %s (%s)", movie_id, filepath, reason)

            if write_nfo and tmdb_data:
                nfo_path = filepath.rsplit('.', 1)[0] + '.nfo'
                if not os.path.exists(nfo_path):
                    self._write_movie_nfo(filepath, tmdb_data, dry_run)

        manifest["files"] = manifest_files
        manifest["tmdb_cache"] = tmdb_cache
        manifest["tmdb_search_cache"] = search_cache
        if not dry_run:
            save_manifest(root, manifest)
        logger.info("Movie processing complete: created=%d, updated=%d, skipped=%d, errors=%d, tmdb_searches=%d", created, updated, skipped, errors, tmdb_searches)

        removed = 0
        if cleanup:
            logger.info("Running cleanup to remove stale files...")
            removed, notes = self._cleanup_stale_files(root, live_paths, logger, dry_run)
            logger.info("Cleanup complete. Removed %d stale file(s).", removed)
            if verbose and notes:
                for note in notes[:20]:
                    logger.info("[MOVIE CLEANUP] %s", note)
                if len(notes) > 20:
                    logger.info("[MOVIE CLEANUP] ...and %d more notes.", len(notes) - 20)

        return {"status": "ok", "scope": "movies", "created": created, "updated": updated, "skipped": skipped, "errors": errors, "removed": removed, "dry_run": dry_run, "count_input": len(rows), "skip_reasons": reasons}

    def _write_series(self, settings: Dict[str, Any], logger: Any) -> Dict[str, Any]:
        """Write .strm files for series episodes."""
        root = settings.get("series_root", "/vod/series")
        dry_run = bool(settings.get("dry_run", False))
        verbose = bool(settings.get("verbose", True))
        probe = bool(settings.get("probe_urls", False))
        cleanup = bool(settings.get("cleanup_removed", False))
        write_nfo = bool(settings.get("write_nfo_files", False))
        dispatch_host = normalize_host(settings.get("dispatcharr_host", "tv.local:9191"))
        tmdb_api_key = settings.get("tmdb_api_key", "").strip()
        debug_log = bool(settings.get("debug_log", False))

        self._setup_debug_logger(debug_log)

        # Wrap logger to write to both django logs and debug file
        logger = DualLogger(logger, self.debug_logger)

        logger.info("=== STARTING SERIES PROCESSING ===")
        logger.info("Root: %s, Dry Run: %s, TMDB: %s", root, dry_run, 'enabled' if tmdb_api_key else 'disabled')

        logger.info("Starting series .strm generation (root: %s, dry_run: %s)", root, dry_run)
        if tmdb_api_key and not dry_run:
            logger.info("TMDB lookups enabled")
            if write_nfo:
                logger.info("NFO file generation enabled")
        elif tmdb_api_key and dry_run:
            logger.info("TMDB lookups disabled for dry run")

        ensure_dir(root)
        logger.info("Fetching series from database...")

        manifest = load_manifest(root)
        fetch_state = manifest.get("episode_fetch", {})
        fetch_summary = None
        if dry_run:
            logger.info("Episode fetch skipped for dry run")
        else:
            fetch_summary = self._episode_fetch_phase(settings, fetch_state, tmdb_api_key, logger)
        relations = self._series_relations()

        series_rows = self._fetch_series(dry_run=dry_run)
        logger.info("Fetched %d series from database", len(series_rows))
        logger.info("Total series fetched: %d", len(series_rows))

        manifest_files = manifest.get("files", {})
        tmdb_cache = manifest.get("tmdb_cache", {})
        live_paths = set()
        created = updated = skipped = errors = 0
        reasons: Dict[str, int] = {}
        logger.info("Processing %d series...", len(series_rows))

        for idx, series in enumerate(series_rows):
            series_id = series.get("id")
            if idx > 0 and idx % 20 == 0:
                logger.info("Progress: %d/%d series processed", idx, len(series_rows))

            tmdb_id = (series.get("tmdb_id") or "").strip()
            series_tmdb_id = tmdb_id
            if not tmdb_id:
                skipped += 1
                reasons["missing_tmdb_id"] = reasons.get("missing_tmdb_id", 0) + 1
                logger.info("[SERIES %s] skip: no TMDB ID for '%s'", series_id, series.get("name"))
                continue

            tmdb_data = None
            if tmdb_api_key and not dry_run:
                series_name, series_year, tmdb_data = self._get_series_name_and_year(series, tmdb_api_key, tmdb_cache, logger, verbose)
            else:
                series_name = series.get("name")
                series_year = series.get("year")

            series_base_name = f"{safe_name(series_name or f'series-{series_id}')}{f' ({series_year})' if series_year else ''}"
            series_dir_name = f"{series_base_name} [tmdbid={tmdb_id}]"
            series_dir = os.path.join(root, series_dir_name)

            try:
                episodes_data = self._fetch_episodes(series_id)
            except Exception as e:
                errors += 1
                if verbose:
                    logger.exception("[SERIES %s] episodes fetch error: %s", series_id, e)
                continue

            if not episodes_data:
                # Keep existing files: Dispatcharr may be between deleting and rebuilding episodes.
                if os.path.isdir(series_dir):
                    live_paths.update(existing_strm_files(series_dir))
                skipped += 1
                rel = relations.get(series_id)
                fetched_empty = rel and (fetch_state.get(rel["key"]) or {}).get("last_outcome") == "empty"
                if rel and not rel["fetched"] and not fetched_empty:
                    reasons["episodes_not_fetched"] = reasons.get("episodes_not_fetched", 0) + 1
                    if verbose:
                        logger.info("[SERIES %s] skip: episodes not fetched yet (%s)", series_id, series_name)
                else:
                    reasons["no_episodes"] = reasons.get("no_episodes", 0) + 1
                    if verbose:
                        logger.info("[SERIES %s] skip: no episodes found (%s)", series_id, series_name)
                continue

            ensure_dir(series_dir)
            if write_nfo and tmdb_data:
                self._write_tvshow_nfo(series_dir, tmdb_data, dry_run)

            seasons = {}
            for episode in episodes_data:
                season_num = episode.get("season_number", 0)
                if season_num not in seasons:
                    seasons[season_num] = []
                seasons[season_num].append(episode)

            for season_num in sorted(seasons.keys()):
                season_dir = os.path.join(series_dir, f"Season {season_num:02d}")
                ensure_dir(season_dir)
                sorted_episodes = sorted(seasons[season_num], key=lambda e: e.get("episode_number", 0))

                for episode in sorted_episodes:
                    ep_uuid = episode.get("uuid")
                    ep_num = episode.get("episode_number", 0)
                    ep_title = episode.get("name") or f"E{ep_num:02d}"
                    if not ep_uuid:
                        skipped += 1
                        reasons["missing_uuid"] = reasons.get("missing_uuid", 0) + 1
                        if verbose:
                            logger.info("[SERIES %s] skip S%02dE%02d: missing_uuid (%s)", series_id, season_num, ep_num, ep_title)
                        continue

                    url = self._build_episode_url(dispatch_host, ep_uuid)
                    if probe and not self._probe_url(url):
                        skipped += 1
                        reasons["probe_failed"] = reasons.get("probe_failed", 0) + 1
                        if verbose:
                            logger.info("[SERIES %s] skip S%02dE%02d: probe_failed %s", series_id, season_num, ep_num, url)
                        continue

                    filename = f"{series_base_name} - S{season_num:02d}E{ep_num:02d}.strm"
                    filepath = os.path.join(season_dir, filename)
                    normalized_path = os.path.normpath(filepath)
                    live_paths.add(normalized_path)

                    # Remove any file for this episode that used the old title-based naming
                    # convention (e.g. "Series - S01E01 - Episode Title.strm") to avoid duplicates.
                    old_prefix = f"{series_base_name} - S{season_num:02d}E{ep_num:02d} - "
                    for fname in os.listdir(season_dir):
                        if fname.startswith(old_prefix) and fname.endswith((".strm", ".nfo")):
                            old_path = os.path.normpath(os.path.join(season_dir, fname))
                            if not dry_run:
                                try:
                                    os.remove(old_path)
                                except OSError as remove_err:
                                    logger.warning("[SERIES %s] could not remove old file %s: %s", series_id, old_path, remove_err)
                            manifest_files.pop(old_path, None)
                            if verbose:
                                logger.info("[SERIES %s] removed old title-based file: %s", series_id, fname)

                    changed, reason = write_text_if_changed(filepath, url + "\n", dry_run)

                    if changed and reason == "written":
                        if normalized_path in manifest_files:
                            updated += 1
                        else:
                            created += 1
                        manifest_files[normalized_path] = {"uuid": ep_uuid, "type": "episode", "series_id": series_id, "season": season_num, "episode": ep_num}
                        if verbose:
                            logger.info("[SERIES %s] wrote %s", series_id, filepath)
                    else:
                        skipped += 1
                        reasons[reason] = reasons.get(reason, 0) + 1
                        if verbose and reason != 'unchanged':
                            logger.info("[SERIES %s] skip %s (%s)", series_id, filepath, reason)

                    if write_nfo and series_tmdb_id:
                        nfo_path = filepath.rsplit('.', 1)[0] + '.nfo'
                        if not os.path.exists(nfo_path):
                            self._write_episode_nfo(filepath, episode, season_num, tmdb_api_key, series_tmdb_id, logger, dry_run)

        manifest["files"] = manifest_files
        manifest["tmdb_cache"] = tmdb_cache
        manifest["episode_fetch"] = fetch_state
        if not dry_run:
            save_manifest(root, manifest)
        if fetch_summary is not None:
            remaining = sum(1 for r in relations.values() if r["tmdb_id"] and not r["fetched"])
            logger.info("Episode fetch summary: attempted=%d ok=%d empty=%d shrunk=%d error=%d never_fetched_remaining=%d stop=%s",
                        fetch_summary["attempted"], fetch_summary["ok"], fetch_summary["empty"],
                        fetch_summary["shrunk"], fetch_summary["error"], remaining, fetch_summary["stop"] or "none")
        logger.info("Series processing complete: created=%d, updated=%d, skipped=%d, errors=%d", created, updated, skipped, errors)

        removed = 0
        if cleanup:
            logger.info("Running cleanup to remove stale files...")
            removed, notes = self._cleanup_stale_files(root, live_paths, logger, dry_run)
            logger.info("Cleanup complete. Removed %d stale file(s).", removed)
            if verbose and notes:
                for note in notes[:20]:
                    logger.info("[SERIES CLEANUP] %s", note)
                if len(notes) > 20:
                    logger.info("[SERIES CLEANUP] ...and %d more notes.", len(notes) - 20)

        return {"status": "ok", "scope": "series", "created": created, "updated": updated, "skipped": skipped, "errors": errors, "removed": removed, "dry_run": dry_run, "count_input": len(series_rows), "skip_reasons": reasons, "episode_fetch": fetch_summary}

    def run(self, action: str, params: dict, context: dict) -> Dict[str, Any]:
        """Main entry point for plugin actions."""
        logger = context.get("logger")
        settings = context.get("settings", {})

        logger.info("VOD STRM Plugin v%s - Action: %s", self.version, action)

        # Auto-save settings and restart scheduler whenever any action runs
        self._save_settings(settings)
        self._start_background_scheduler(settings)

        try:
            if action == "write_movies":
                return self._write_movies(settings, logger)
            if action == "write_series":
                lock = try_lock(SERIES_LOCK_PATH)
                if lock is None:
                    logger.info("write_series already running")
                    return {"status": "error", "message": "already running"}
                threading.Thread(target=self._write_series_locked, args=(settings, logger, lock),
                                 name="vod-strm-write-series", daemon=True).start()
                return {"status": "ok", "message": "started; results go to the log"}
            return {"status": "error", "message": f"Unknown action: {action}"}

        except Exception as e:
            logger.exception("An unexpected error occurred during plugin execution.")
            return {"status": "error", "message": f"An unexpected error occurred: {e}"}


# Plugin exports
plugin = Plugin()
fields = Plugin.fields

actions = Plugin.actions
