"""_write_movies with the ORM read and TMDB replaced by fakes."""
import logging
import os

import pytest

import plugin.plugin as p


class FakeResponse:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


@pytest.fixture
def harness(tmp_path, monkeypatch, search_fixture):
    requests_made = []
    search_results = {"Heat": search_fixture("heat_1995"), "Pulp": search_fixture("pulp_2014")}
    details = {"949": {"id": 949, "title": "Heat", "release_date": "1995-12-15"},
               "680": {"id": 680, "title": "Pulp Fiction", "release_date": "1994-09-10"}}

    def fake_get(url, params=None, timeout=None):
        requests_made.append(url)
        if url.endswith("/3/search/movie"):
            return FakeResponse(200, {"results": search_results.get(params["query"], [])})
        tmdb_id = url.split("/3/movie/")[1].split("?")[0]
        return FakeResponse(200, details[tmdb_id])

    monkeypatch.setattr(p.requests, "get", fake_get)
    monkeypatch.setattr(p, "TMDB_RATE_LIMIT_DELAY", 0)
    rows = [
        {"id": 1, "uuid": "u1", "name": "Pulp Fiction", "year": 1994, "tmdb_id": "680"},
        {"id": 2, "uuid": "u2", "name": "Heat (1995)", "year": None, "tmdb_id": None},
        {"id": 3, "uuid": "u3", "name": "Pulp (2014)", "year": 2014, "tmdb_id": ""},
        {"id": 4, "uuid": "u4", "name": "No Year Film", "year": None, "tmdb_id": None},
    ]
    plugin = p.Plugin.__new__(p.Plugin)
    plugin.last_tmdb_request = 0
    plugin.debug_logger = None
    plugin._setup_debug_logger = lambda enabled: None
    plugin._fetch_movies = lambda dry_run=False: [dict(r) for r in rows]
    settings = {"movies_root": str(tmp_path / "movies"), "tmdb_api_key": "k",
                "dispatcharr_host": "tv.local:9191", "verbose": True}

    def run(**overrides):
        requests_made.clear()
        return plugin._write_movies(dict(settings, **overrides), logging.getLogger("test"))

    return run, requests_made, tmp_path / "movies"


def test_first_run_searches_only_movies_without_id(harness):
    run, requests_made, root = harness
    result = run()
    searches = [u for u in requests_made if u.endswith("/search/movie")]
    assert len(searches) == 2  # Heat and Pulp; Pulp Fiction has an ID, No Year Film has no year
    assert result["created"] == 2
    assert result["skip_reasons"] == {"tmdb_no_exact_match": 1, "missing_year": 1}
    folders = sorted(os.listdir(root))
    folders.remove(".vod_strm_manifest.json")
    assert folders == ["Heat (1995) [tmdbid=949]", "Pulp Fiction (1994) [tmdbid=680]"]


def test_second_run_makes_no_searches(harness):
    run, requests_made, _ = harness
    run()
    result = run()
    assert [u for u in requests_made if u.endswith("/search/movie")] == []
    assert result["skip_reasons"]["tmdb_no_exact_match"] == 1


def test_dry_run_makes_no_tmdb_requests(harness):
    run, requests_made, _ = harness
    result = run(dry_run=True)
    assert requests_made == []
    assert result["skip_reasons"]["missing_tmdb_id"] == 2


def test_no_api_key_behaves_as_before(harness):
    run, requests_made, _ = harness
    result = run(tmdb_api_key="")
    assert requests_made == []
    assert result["created"] == 1
    assert result["skip_reasons"] == {"missing_tmdb_id": 3}


def test_search_error_text_has_no_key(monkeypatch):
    def boom(url, params=None, timeout=None):
        raise ConnectionError(f"failed {url}?api_key={params['api_key']}")
    monkeypatch.setattr(p.requests, "get", boom)
    plugin = p.Plugin.__new__(p.Plugin)
    plugin.last_tmdb_request = 0
    with pytest.raises(p.TmdbSearchError) as e:
        plugin._tmdb_search_movie("Heat", 1995, "secret-key")
    assert "secret-key" not in str(e.value) and str(e.value) == "ConnectionError"
