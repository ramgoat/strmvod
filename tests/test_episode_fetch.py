import os

import pytest

import plugin.plugin as p

DAY = 24 * 3600
WEEK = 7 * DAY
NOW = 1_800_000_000.0


def cand(sid, tmdb="1", fetched=False, last_refresh=None):
    return {"key": f"2:{sid}", "series_id": sid, "relation_id": sid, "account_id": 2,
            "external_series_id": str(sid), "tmdb_id": tmdb, "fetched": fetched,
            "last_episode_refresh": last_refresh}


def info(*pairs):
    episodes = {}
    for season, ep in pairs:
        episodes.setdefault(str(season), []).append({"id": f"{season}-{ep}", "episode_num": ep, "title": "x"})
    return {"info": {}, "episodes": episodes}


# --- queue ------------------------------------------------------------------

def test_queue_backfill_before_refresh_and_cap():
    cands = [cand(1, fetched=True, last_refresh=NOW - 30 * DAY),
             cand(2), cand(3, tmdb=""), cand(4),
             cand(5, fetched=True, last_refresh=NOW - 60 * DAY)]
    q = p.build_fetch_queue(cands, {}, NOW, WEEK, 3, lambda c: "Returning Series")
    assert [c["series_id"] for c in q] == [2, 4, 5]  # no TMDB ID: never fetched; oldest refresh first
    q = p.build_fetch_queue(cands, {}, NOW, WEEK, 10, lambda c: "Returning Series")
    assert [c["series_id"] for c in q] == [2, 4, 5, 1]


def test_queue_refresh_rule():
    statuses = {1: "Ended", 2: "Returning Series", 3: "In Production", 4: None, 5: "Canceled"}
    cands = [cand(i, fetched=True, last_refresh=NOW - 8 * DAY) for i in statuses]
    cands.append(cand(6, fetched=True, last_refresh=NOW - 6 * DAY))  # refreshed within the interval
    q = p.build_fetch_queue(cands, {}, NOW, WEEK, 10, lambda c: statuses.get(c["series_id"], "Returning Series"))
    assert [c["series_id"] for c in q] == [2, 3, 4]


def test_queue_retry_only_after_interval():
    state = {"2:1": {"last_attempt": NOW - WEEK + 1, "last_outcome": "empty"},
             "2:2": {"last_attempt": NOW - WEEK, "last_outcome": "error"},
             "2:3": {"last_attempt": NOW - DAY, "last_outcome": "shrunk"}}
    cands = [cand(1), cand(2), cand(3, fetched=True, last_refresh=NOW - 30 * DAY)]
    q = p.build_fetch_queue(cands, state, NOW, WEEK, 10, lambda c: None)
    assert [c["series_id"] for c in q] == [2]


def test_failed_refresh_retried_whatever_the_status():
    state = {"2:1": {"last_attempt": NOW - WEEK, "last_outcome": "error", "tmdb_status": "Ended"},
             "2:2": {"last_attempt": NOW - WEEK, "last_outcome": "ok", "tmdb_status": "Ended"}}
    cands = [cand(1, fetched=True, last_refresh=NOW - 30 * DAY), cand(2, fetched=True, last_refresh=NOW - 30 * DAY)]
    q = p.build_fetch_queue(cands, state, NOW, WEEK, 10, lambda c: "Ended")
    assert [c["series_id"] for c in q] == [1]


def test_status_recheck_after_30_days():
    assert p.tmdb_status_needs_check(None, NOW)
    assert not p.tmdb_status_needs_check({"tmdb_status_checked": NOW - 29 * DAY}, NOW)
    assert p.tmdb_status_needs_check({"tmdb_status_checked": NOW - 30 * DAY}, NOW)


# --- outcomes ---------------------------------------------------------------

def test_classify():
    assert p.classify_series_info(info(), 0) == "empty"
    assert p.classify_series_info({"episodes": []}, 0) == "empty"
    assert p.classify_series_info(None, 0) == "empty"
    assert p.classify_series_info(info((1, 1), (1, 2)), 3) == "shrunk"
    assert p.classify_series_info(info((1, 1), (1, 2), (1, 2)), 2) == "apply"  # duplicate streams count once
    assert p.classify_series_info(info((1, 1)), 0) == "apply"


class Harness:
    def __init__(self, responses, stored=0, apply_result=True):
        self.responses = responses  # series_id -> response or exception
        self.stored = stored
        self.apply_result = apply_result
        self.applied = []
        self.sleeps = []
        self.logs = []
        self.clock = NOW

    def fetch(self, c):
        r = self.responses[c["series_id"]]
        if isinstance(r, Exception):
            raise r
        return r

    def apply(self, c, episodes):
        assert episodes, "never pass an empty result"
        self.applied.append(c["series_id"])
        return self.apply_result

    def now(self):
        return self.clock

    def run(self, queue, state):
        return p.run_fetch_phase(queue, self.fetch, lambda c: self.stored, self.apply,
                                 self.sleeps.append, 0.5, self.now, state, self.logs.append)


def test_each_outcome_and_state():
    h = Harness({1: info((1, 1)), 2: info(), 3: info((1, 1)), 4: RuntimeError("x")}, stored=0)
    h.stored = 0
    state = {}
    queue = [cand(1), cand(2), cand(4)]
    s = h.run(queue, state)
    assert (s["ok"], s["empty"], s["error"], s["attempted"]) == (1, 1, 1, 3)
    assert h.applied == [1]
    assert state["2:2"] == {"last_attempt": NOW, "last_outcome": "empty"}
    assert state["2:4"]["last_outcome"] == "error"

    h = Harness({3: info((1, 1))}, stored=2)
    s = h.run([cand(3)], state)
    assert s["shrunk"] == 1 and h.applied == []


def test_apply_not_confirmed_is_error():
    h = Harness({1: info((1, 1))}, apply_result=False)
    state = {}
    s = h.run([cand(1)], state)
    assert s["error"] == 1 and state["2:1"]["last_outcome"] == "error"


def test_delay_between_requests_only():
    h = Harness({i: info((1, 1)) for i in range(1, 4)})
    h.run([cand(i) for i in range(1, 4)], {})
    assert h.sleeps == [0.5, 0.5]


def test_five_errors_in_a_row_stop_the_phase():
    responses = {i: RuntimeError("boom") for i in range(1, 9)}
    responses[3] = info()  # empty: does not count, does not reset
    h = Harness(responses)
    s = h.run([cand(i) for i in range(1, 9)], {})
    assert s["attempted"] == 6 and s["error"] == 5 and s["stop"] == "5 errors in a row"


def test_ok_resets_error_counter():
    responses = {i: RuntimeError("boom") for i in range(1, 10)}
    responses[5] = info((1, 1))
    h = Harness(responses)
    s = h.run([cand(i) for i in range(1, 10)], {})
    assert s["attempted"] == 9 and s["stop"] is None


def test_no_exception_text_in_log_lines():
    class HTTPErr(Exception):
        def __init__(self, msg):
            super().__init__(msg)
            self.response = type("R", (), {"status_code": 403})()

    secret = "http://provider.example/player_api.php?username=u&password=hunter2"
    h = Harness({1: HTTPErr(secret), 2: ValueError(secret)})
    h.run([cand(1), cand(2)], {})
    joined = "\n".join(h.logs)
    assert "hunter2" not in joined and "provider.example" not in joined
    assert "episode fetch failed: HTTPErr (HTTP 403)" in joined
    assert "episode fetch failed: ValueError" in joined


# --- lock -------------------------------------------------------------------

def test_second_lock_fails_until_released(tmp_path):
    path = str(tmp_path / "lock")
    first = p.try_lock(path)
    assert first is not None
    assert p.try_lock(path) is None
    p.release_lock(first)
    again = p.try_lock(path)
    assert again is not None
    p.release_lock(again)


def test_second_manual_run_reports_already_running(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "SERIES_LOCK_PATH", str(tmp_path / "lock"))
    plugin = p.Plugin.__new__(p.Plugin)
    plugin._save_settings = lambda s: None
    plugin._start_background_scheduler = lambda s: None
    import threading
    release = threading.Event()
    started = threading.Event()

    def slow(settings, logger):
        started.set()
        release.wait(5)
        return {"status": "ok"}

    plugin._write_series = slow
    import logging
    ctx = {"logger": logging.getLogger("t"), "settings": {}}
    assert plugin.run("write_series", {}, ctx)["message"].startswith("started")
    started.wait(5)
    assert plugin.run("write_series", {}, ctx) == {"status": "error", "message": "already running"}
    # A scheduled run also stops at the lock.
    assert plugin._write_series_locked({}, logging.getLogger("t"))["message"] == "already running"
    release.set()


# --- cleanup rule -----------------------------------------------------------

def test_cleanup_keeps_files_of_series_with_zero_stored_episodes(tmp_path):
    root = tmp_path / "series"
    kept = root / "Show (2001) [tmdbid=1]" / "Season 01"
    gone = root / "Removed Show (1999) [tmdbid=2]" / "Season 01"
    for d in (kept, gone):
        d.mkdir(parents=True)
        (d / "ep.strm").write_text("x\n")
    live = p.existing_strm_files(str(root / "Show (2001) [tmdbid=1]"))
    plugin = p.Plugin.__new__(p.Plugin)
    removed, _ = plugin._cleanup_stale_files(str(root), live, None, False)
    assert removed == 1
    assert (kept / "ep.strm").exists() and not gone.exists()
