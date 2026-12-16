import plugin.plugin as p

DAY = 24 * 3600
NOW = 1_800_000_000.0


class FakeSearch:
    """Stands in for TMDB /3/search/movie. Records each request."""

    def __init__(self, results=None, error=None):
        self.results = results or []
        self.error = error
        self.calls = []

    def __call__(self, title, year):
        self.calls.append((title, year))
        if self.error:
            raise p.TmdbSearchError(self.error)
        return self.results


# --- normalization and year ---------------------------------------------

def test_normalize_title_rules():
    assert p.normalize_title("Fast & Furious") == p.normalize_title("Fast and Furious")
    assert p.normalize_title("Le Fabuleux Destin d'Amélie Poulain") == "le fabuleux destin damelie poulain"
    assert p.normalize_title("Mission: Impossible (1996)") == "mission impossible"
    assert p.normalize_title("  THE   Thing ") == "the thing"


def test_year_from_field_then_name():
    assert p.extract_movie_year("Heat (1995)", 1996) == 1996
    assert p.extract_movie_year("Heat (1995)", None) == 1995
    assert p.extract_movie_year("Heat (1995)", 0) == 1995
    assert p.extract_movie_year("Heat", None) is None
    assert p.extract_movie_year("1995 Heat", "") is None


# --- every row of the log-line table ------------------------------------

def test_no_year_skips_without_search():
    s = FakeSearch()
    r = p.resolve_movie_tmdb_id("Heat", None, {}, s, NOW)
    assert r["tmdb_id"] is None and r["reason"] == "missing_year"
    assert r["message"] == "skip: no year for 'Heat', TMDB search not attempted"
    assert s.calls == []


def test_zero_results(search_fixture):
    s = FakeSearch(search_fixture("no_results"))
    r = p.resolve_movie_tmdb_id("Zzqx Nonexistent Title Qq (2011)", None, {}, s, NOW)
    assert r["reason"] == "tmdb_no_results"
    assert r["message"] == "skip: TMDB search returned 0 results for 'Zzqx Nonexistent Title Qq' (2011)"


def test_results_without_exact_match(search_fixture):
    # "Pulp (2014)" must not become another film: TMDB has no film titled exactly "Pulp" in 2014.
    s = FakeSearch(search_fixture("pulp_2014"))
    r = p.resolve_movie_tmdb_id("Pulp", 2014, {}, s, NOW)
    assert r["reason"] == "tmdb_no_exact_match"
    assert r["message"] == "skip: TMDB search returned 3 results for 'Pulp' (2014) with no exact matches"


def test_several_exact_matches_are_ambiguous(search_fixture):
    s = FakeSearch(search_fixture("hamlet_2000"))
    r = p.resolve_movie_tmdb_id("Hamlet (2000)", 2000, {}, s, NOW)
    assert r["reason"] == "tmdb_ambiguous"
    assert r["message"].startswith(
        "skip: TMDB search returned 2 results with the same title and year for 'Hamlet' (2000): ids=")
    assert len(r["message"].split("ids=")[1].split(",")) == 2


def test_request_failure(search_fixture):
    s = FakeSearch(error="HTTP 503")
    r = p.resolve_movie_tmdb_id("Heat (1995)", 1995, {}, s, NOW)
    assert r["reason"] == "tmdb_search_error"
    assert r["message"] == "skip: TMDB search failed for 'Heat' (1995): HTTP 503"


def test_single_exact_match_among_many(search_fixture):
    s = FakeSearch(search_fixture("heat_1995"))
    r = p.resolve_movie_tmdb_id("Heat (1995)", 1995, {}, s, NOW)
    assert r["reason"] is None and r["tmdb_id"] == 949
    assert r["message"] == "TMDB search matched 'Heat' (1995) to id=949"
    assert s.calls == [("Heat", 1995)]


def test_match_on_original_title_and_ampersand(search_fixture):
    r = p.resolve_movie_tmdb_id("Le Fabuleux Destin d'Amelie Poulain (2001)", 2001, {},
                                FakeSearch(search_fixture("amelie_2001")), NOW)
    assert r["tmdb_id"] == 194
    r = p.resolve_movie_tmdb_id("Fast and Furious (2009)", 2009, {},
                                FakeSearch(search_fixture("fast_and_furious_2009")), NOW)
    assert r["tmdb_id"] == 13804


def test_year_must_match(search_fixture):
    # Same title, different year: not a match.
    m = p.match_tmdb_search_results("The Thing", 1983, search_fixture("the_thing_1982"))
    assert m["outcome"] == "tmdb_no_exact_match"


# --- cache ----------------------------------------------------------------

def test_match_is_cached_by_title_and_year(search_fixture):
    cache = {}
    p.resolve_movie_tmdb_id("Heat (1995)", 1995, cache, FakeSearch(search_fixture("heat_1995")), NOW)
    assert cache == {"heat|1995": {"id": 949, "checked": NOW}}
    s = FakeSearch()
    r = p.resolve_movie_tmdb_id("HEAT", 1995, cache, s, NOW + 400 * DAY)
    assert r["tmdb_id"] == 949 and not r["searched"] and s.calls == []


def test_miss_retried_only_after_seven_days(search_fixture):
    cache = {}
    p.resolve_movie_tmdb_id("Pulp", 2014, cache, FakeSearch(search_fixture("pulp_2014")), NOW)
    assert cache["pulp|2014"]["id"] is None

    s = FakeSearch(search_fixture("pulp_2014"))
    r = p.resolve_movie_tmdb_id("Pulp", 2014, cache, s, NOW + 7 * DAY - 1)
    assert s.calls == [] and r["reason"] == "tmdb_no_exact_match"
    assert r["message"].endswith("(cached)")

    r = p.resolve_movie_tmdb_id("Pulp", 2014, cache, s, NOW + 7 * DAY)
    assert s.calls == [("Pulp", 2014)] and r["searched"]
    assert cache["pulp|2014"]["checked"] == NOW + 7 * DAY


def test_failed_request_not_cached():
    cache = {}
    p.resolve_movie_tmdb_id("Heat (1995)", 1995, cache, FakeSearch(error="Timeout"), NOW)
    assert cache == {}


# --- dry run ----------------------------------------------------------------

def test_dry_run_uses_cache_only(search_fixture):
    cache = {}
    p.resolve_movie_tmdb_id("Heat (1995)", 1995, cache, FakeSearch(search_fixture("heat_1995")), NOW)
    # search=None is how the plugin runs a dry run: no TMDB request possible.
    assert p.resolve_movie_tmdb_id("Heat (1995)", 1995, cache, None, NOW)["tmdb_id"] == 949
    r = p.resolve_movie_tmdb_id("Pulp Fiction (1994)", 1994, cache, None, NOW)
    assert r["tmdb_id"] is None and r["reason"] == "missing_tmdb_id"
    assert r["message"] == "skip: no TMDB ID for 'Pulp Fiction (1994)'"
