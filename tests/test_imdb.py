"""Tests for modules/imdb.py -- focused on parental_guide edge cases."""

import gzip
import shutil
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from requests.exceptions import JSONDecodeError

from modules.imdb import IMDb, graphql_url
from modules.util import Failed
from tests.conftest import FakeLogger


def make_imdb(graph_response):
    """Return a minimal IMDb instance with _graph_request mocked to return graph_response."""
    imdb = IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")
    imdb._graph_request = MagicMock(return_value=graph_response)
    return imdb


# ---------------------------------------------------------------------------
# IMDb GraphQL request handling
# ---------------------------------------------------------------------------


class TestGraphRequest:

    def test_sends_imdb_web_client_header(self):
        requests = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {"data": {"result": "ok"}}
        requests.post.return_value = response
        imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")
        payload = {"query": "{ result }"}

        assert imdb._graph_request(payload) == {"data": {"result": "ok"}}
        requests.post.assert_called_once_with(
            graphql_url,
            headers={
                "content-type": "application/json",
                "x-imdb-client-name": "imdb-web-next",
            },
            json=payload,
        )

    def test_http_error_raises_contextual_imdb_error(self):
        requests = MagicMock()
        response = MagicMock(status_code=403)
        requests.post.return_value = response
        imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")

        with pytest.raises(Failed, match="IMDb Error: GraphQL request failed with HTTP 403"):
            imdb._graph_request({"query": "{ result }"})

        response.json.assert_not_called()

    def test_non_json_response_raises_contextual_imdb_error(self):
        requests = MagicMock()
        response = MagicMock(status_code=200)
        response.json.side_effect = JSONDecodeError("Expecting value", "<html>", 0)
        requests.post.return_value = response
        imdb = IMDb(requests=requests, cache=None, default_dir="/tmp")

        with pytest.raises(Failed, match="IMDb Error: GraphQL request returned a non-JSON response"):
            imdb._graph_request({"query": "{ result }"})


# ---------------------------------------------------------------------------
# Regression: demonstrate the bugs that existed before the fix
# ---------------------------------------------------------------------------


def test_parental_guide_none_response_pre_fix_raises_attribute_error():
    """Phase 1 regression: .get() on None raised AttributeError before the fix.

    The original broken line was:
        (self._graph_request(...).get("data") or {})...
    which explodes when _graph_request returns None.
    """
    result = None
    with pytest.raises(AttributeError):
        (result.get("data") or {}).get("title", {})


def test_parental_guide_null_title_pre_fix_raises_attribute_error():
    """Phase 2 regression: .get("title", {}) returns None when title key exists
    but its value is null -- causing AttributeError on the next .get() call.

    IMDb returns {"data": {"title": null}} for IDs that do not exist in their DB
    (e.g. an item whose only Plex GUIDs are tmdb:// or tvdb://).
    """
    response = {"data": {"title": None}}
    with pytest.raises(AttributeError):
        (response.get("data") or {}).get("title", {}).get("parentsGuide", {})


# ---------------------------------------------------------------------------
# Fix: _graph_request returns None (network/auth failure or empty response)
# ---------------------------------------------------------------------------


def test_parental_guide_none_response_raises_failed():
    """When _graph_request returns None, parental_guide raises Failed (not AttributeError)
    so operations.py can catch it and skip the item gracefully."""
    imdb = make_imdb(graph_response=None)
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt9999999")


def test_parental_guide_none_response_does_not_raise_attribute_error():
    """The fix must not let AttributeError escape when _graph_request returns None."""
    imdb = make_imdb(graph_response=None)
    with pytest.raises(Exception) as exc_info:
        imdb.parental_guide("tt9999999")
    assert not isinstance(exc_info.value, AttributeError), "AttributeError escaped -- the None guard is missing"


# ---------------------------------------------------------------------------
# Fix: IMDb returns {"data": {"title": null}} for unknown IDs
# ---------------------------------------------------------------------------


def test_parental_guide_null_title_raises_failed():
    """When IMDb returns null for the title (ID not in their DB), parental_guide
    raises Failed so operations.py skips the item gracefully."""
    imdb = make_imdb(graph_response={"data": {"title": None}})
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt9999999")


def test_parental_guide_null_title_does_not_raise_attribute_error():
    """The fix must not let AttributeError escape for a null title response."""
    imdb = make_imdb(graph_response={"data": {"title": None}})
    with pytest.raises(Exception) as exc_info:
        imdb.parental_guide("tt9999999")
    assert not isinstance(exc_info.value, AttributeError), "AttributeError escaped -- the null title guard is missing"


# ---------------------------------------------------------------------------
# Fix: IMDb returns {"data": {"title": {"parentsGuide": null}}}
# ---------------------------------------------------------------------------


def test_parental_guide_null_parents_guide_raises_failed():
    """When the title exists but parentsGuide is null, parental_guide raises Failed."""
    imdb = make_imdb(graph_response={"data": {"title": {"parentsGuide": None}}})
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt9999999")


def test_parental_guide_null_parents_guide_does_not_raise_attribute_error():
    """The fix must not let AttributeError escape for a null parentsGuide response."""
    imdb = make_imdb(graph_response={"data": {"title": {"parentsGuide": None}}})
    with pytest.raises(Exception) as exc_info:
        imdb.parental_guide("tt9999999")
    assert not isinstance(exc_info.value, AttributeError), "AttributeError escaped -- the null parentsGuide guard is missing"


# ---------------------------------------------------------------------------
# Happy path: valid response with parental guide data
# ---------------------------------------------------------------------------


def test_parental_guide_valid_response():
    """A well-formed GraphQL response returns the expected parental dict."""
    graph_response = {
        "data": {
            "title": {
                "parentsGuide": {
                    "categories": [
                        {"category": {"text": "Violence & Gore"}, "severity": {"text": "Moderate"}},
                        {"category": {"text": "Profanity"}, "severity": {"text": "Mild"}},
                    ]
                }
            }
        }
    }
    imdb = make_imdb(graph_response=graph_response)
    result = imdb.parental_guide("tt1234567")
    assert result.get("Violence") == "Moderate"
    assert result.get("Profanity") == "Mild"


# ---------------------------------------------------------------------------
# Edge case: empty categories list
# ---------------------------------------------------------------------------


def test_parental_guide_empty_categories_raises_failed():
    """An empty categories list (title exists but no guide data) raises Failed."""
    graph_response = {"data": {"title": {"parentsGuide": {"categories": []}}}}
    imdb = make_imdb(graph_response=graph_response)
    with pytest.raises(Failed, match="No Parental Guide Found"):
        imdb.parental_guide("tt0000000")


# ---------------------------------------------------------------------------
# validate_imdb: imdb_watchlist user ID format support (#3091)
#
# IMDb stopped showing ur######## IDs in their UI. Users now see p.xxxxxxx
# in watchlist URLs. These tests cover both formats as bare IDs and full URLs.
# ---------------------------------------------------------------------------


class TestValidateImdbWatchlist:

    def _imdb(self):
        return make_imdb(graph_response={})

    # --- ur######## (classic numeric format) ---

    def test_ur_bare_id_accepted(self):
        """Classic ur######## bare ID is still valid."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "ur64054558")
        assert result[0]["user_id"] == "ur64054558"

    def test_ur_full_url_extracted(self):
        """Full watchlist URL containing a ur######## ID is parsed correctly."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "https://www.imdb.com/user/ur64054558/watchlist")
        assert result[0]["user_id"] == "ur64054558"

    # --- p.xxxxxxx (new format) ---

    def test_p_hashed_bare_id_accepted(self):
        """Hashed p.xxxxxxx ID (most accounts) is accepted."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "p.fl6ssgsolkgcctcuxapgh6chsa")
        assert result[0]["user_id"] == "p.fl6ssgsolkgcctcuxapgh6chsa"

    def test_p_readable_bare_id_accepted(self):
        """Human-readable p.<name> ID (older accounts) is accepted."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "p.colneedham")
        assert result[0]["user_id"] == "p.colneedham"

    def test_p_hashed_full_url_extracted(self):
        """Full watchlist URL with hashed p.xxxxxxx ID is parsed correctly."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "https://www.imdb.com/user/p.fl6ssgsolkgcctcuxapgh6chsa/watchlist")
        assert result[0]["user_id"] == "p.fl6ssgsolkgcctcuxapgh6chsa"

    def test_p_readable_full_url_extracted(self):
        """Full watchlist URL with readable p.<name> ID is parsed correctly."""
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", "https://www.imdb.com/user/p.colneedham/watchlist")
        assert result[0]["user_id"] == "p.colneedham"

    # --- invalid input ---

    def test_invalid_format_raises_failed(self):
        """Unrecognised format raises Failed mentioning both valid formats."""
        with pytest.raises(Failed, match="ur########"):
            self._imdb().validate_imdb("Test", "imdb_watchlist", "abc12345")

    def test_ur_non_numeric_suffix_raises_failed(self):
        """ur prefix without a numeric suffix is rejected."""
        with pytest.raises(Failed, match="ur########"):
            self._imdb().validate_imdb("Test", "imdb_watchlist", "urnothex")

    # --- non-string inputs (regression: str-coercion on .strip()) ---

    def test_numeric_user_id_in_dict_doesnt_crash_with_attribute_error(self):
        """YAML can deserialize a bare numeric id as int. The validator used to crash with
        `AttributeError: 'int' object has no attribute 'strip'` before main_data was
        wrapped in `str(...)`. The numeric id is invalid (no ur/p. prefix) so a clean
        Failed is the expected outcome — the point is that we don't `AttributeError`.
        """
        with pytest.raises(Failed, match="ur########"):
            self._imdb().validate_imdb("Test", "imdb_watchlist", [{"user_id": 64054558}])

    def test_numeric_id_wrapped_in_ur_string_via_stringification(self):
        """When the user provides a dict with a string ur######## id, the str() coercion
        is a no-op and the value passes through unchanged.
        """
        result = self._imdb().validate_imdb("Test", "imdb_watchlist", [{"user_id": "ur64054558"}])
        assert result[0]["user_id"] == "ur64054558"


class TestIdsFromChart:

    @pytest.fixture(autouse=True)
    def _mock_logger(self, monkeypatch):
        monkeypatch.setattr("modules.imdb.logger", MagicMock())

    def _imdb(self):
        return IMDb(requests=MagicMock(), cache=None, default_dir="/tmp")

    def test_graphql_success_does_not_use_html_fallback(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(return_value=["tt0111161", "tt0068646"])
        imdb._request = MagicMock()

        assert imdb._ids_from_chart("top_movies", "en") == ["tt0111161", "tt0068646"]
        imdb._request.assert_not_called()

    def test_html_fallback_returns_ids_after_graphql_failure(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(side_effect=Failed("GraphQL unavailable"))
        imdb._request = MagicMock(return_value=['{"id":"tt0111161"},{"id":"tt0068646"}'])

        assert imdb._ids_from_chart("top_movies", "en") == ["tt0111161", "tt0068646"]

    def test_empty_html_fallback_preserves_graphql_failure(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(side_effect=Failed("GraphQL unavailable"))
        imdb._request = MagicMock(return_value=[])

        with pytest.raises(Failed) as exc_info:
            imdb._ids_from_chart("top_movies", "en")

        error = str(exc_info.value)
        assert "HTML fallback returned no chart data for Top 250 Movies" in error
        assert "GraphQL request failed: GraphQL unavailable" in error

    def test_html_fallback_without_ids_raises_failed(self):
        imdb = self._imdb()
        imdb._chart_graphql = MagicMock(return_value=[])
        imdb._request = MagicMock(return_value=['{"props":{"pageProps":{}}}'])

        with pytest.raises(Failed, match="No IMDb IDs found in HTML fallback for Top 250 Movies"):
            imdb._ids_from_chart("top_movies", "en")


# ---------------------------------------------------------------------------
# Streaming title.* interface regression tests (modules/imdb.py
# _interface_rows, _interface, episode_ratings).
#
# title.episode reading streams instead of materialising all ~9.8M rows, and
# pools the ~29 distinct genre strings in title.basics. These tests pin the
# behaviour on small synthetic gzipped-TSV fixtures written to tmp_path -- no
# network call is ever made. requests.get_stream is the only network call in
# this path, so it is stubbed to copy a local fixture to the requested
# location.
# ---------------------------------------------------------------------------


def _write_gzip_tsv(path, rows):
    """Write ``rows`` (lists of str fields) as a tab-delimited gzip file at ``path``."""
    body = "\n".join("\t".join(row) for row in rows) + "\n"
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        f.write(body)


def _stub_get_stream(fixtures):
    """Build a ``get_stream(url, location, info)`` stub.

    Copies the fixture whose key appears as ``title.<key>.tsv.gz`` in the
    requested URL to ``location`` -- mirrors what ``self.requests.get_stream``
    would have downloaded, without touching the network.
    """

    def get_stream(url, location, info=None):
        for interface, fixture_path in fixtures.items():
            if f"title.{interface}.tsv.gz" in url:
                shutil.copy(fixture_path, location)
                return
        raise AssertionError(f"Unexpected get_stream call for URL: {url}")

    return get_stream


class TestInterfaceStreaming:

    def test_header_row_is_retained_in_ratings(self, tmp_path):
        """The TSV header is fed through csv.reader like any other row -- it must NOT
        be skipped, even though this produces the junk entry
        ratings["tconst"] = "averageRating". The junk entry is harmless (no real IMDb
        ID collides with "tconst") and reference output digests were captured with it
        present, so skipping the header would silently change output. A future
        "cleanup" that adds next(reader) to skip it would change this and must fail
        here.
        """
        fixture = tmp_path / "src_ratings.tsv.gz"
        _write_gzip_tsv(
            fixture,
            [
                ["tconst", "averageRating", "numVotes"],
                ["tt0000001", "5.6", "1645"],
            ],
        )
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream({"ratings": fixture})
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        result = imdb.ratings

        assert "tconst" in result
        assert result["tconst"] == "averageRating"
        assert result["tt0000001"] == "5.6"

    def test_genre_pooling_preserves_values_and_shares_objects(self, tmp_path):
        """Genre pooling must not change what genres[id] returns (value
        equality), and every occurrence of the same genre string across rows
        must be the *same* object (identity) -- that sharing is the entire
        point of the memory optimisation, not just a nice-to-have.
        """
        fixture = tmp_path / "src_basics.tsv.gz"
        _write_gzip_tsv(
            fixture,
            [
                ["tconst", "titleType", "primaryTitle", "originalTitle", "isAdult", "startYear", "endYear", "runtimeMinutes", "genres"],
                ["tt0000001", "movie", "A", "A", "0", "1990", "\\N", "90", "Action,Comedy"],
                ["tt0000002", "movie", "B", "B", "0", "1991", "\\N", "95", "Comedy,Drama"],
                ["tt0000003", "movie", "C", "C", "0", "1992", "\\N", "100", "Action"],
            ],
        )
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream({"basics": fixture})
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        result = imdb.genres

        assert result["tt0000001"] == ["Action", "Comedy"]
        assert result["tt0000002"] == ["Comedy", "Drama"]
        assert result["tt0000003"] == ["Action"]
        # Identity, not just equality: the pooled "Action" string is literally
        # the same object in row 1 and row 3, and likewise for "Comedy".
        assert result["tt0000001"][0] is result["tt0000003"][0]
        assert result["tt0000001"][1] is result["tt0000002"][0]

    def test_backslash_n_genre_rows_excluded_from_basics(self, tmp_path):
        """A row whose genres field is the literal IMDb null marker "\\N" is
        excluded from the resulting dict entirely, matching current behaviour.
        """
        fixture = tmp_path / "src_basics_null.tsv.gz"
        _write_gzip_tsv(
            fixture,
            [
                ["tconst", "titleType", "primaryTitle", "originalTitle", "isAdult", "startYear", "endYear", "runtimeMinutes", "genres"],
                ["tt0000001", "movie", "A", "A", "0", "1990", "\\N", "90", "Action"],
                ["tt0000002", "movie", "B", "B", "0", "1991", "\\N", "95", "\\N"],
            ],
        )
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream({"basics": fixture})
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        result = imdb.genres

        assert result["tt0000001"] == ["Action"]
        assert "tt0000002" not in result

    def test_episode_ratings_matches_pre_streaming_reference(self, tmp_path, monkeypatch):
        """episode_ratings must build the same nested parent/season/episode dict
        that the pre-streaming (fully materialised) implementation built. The
        expected dict is computed independently from the same rows -- including
        the header row, which csv.reader does not skip (see
        test_header_row_is_retained_in_ratings above) -- rather than hand-derived,
        and an episode id absent from ratings entirely must be skipped, not KeyError.
        """
        monkeypatch.setattr("modules.imdb.logger", FakeLogger())

        ratings_rows = [
            ["tconst", "averageRating", "numVotes"],
            ["tt1000001", "8.1", "500"],
            ["tt1000002", "7.9", "450"],
            ["tt1000003", "8.4", "600"],
        ]
        episode_rows = [
            ["tconst", "parentTconst", "seasonNumber", "episodeNumber"],
            ["tt1000001", "tt0100001", "1", "1"],
            ["tt1000002", "tt0100001", "1", "2"],
            ["tt1000003", "tt0100001", "2", "1"],
            # Absent from ratings entirely -- must be skipped.
            ["tt2000001", "tt0200001", "1", "1"],
        ]

        ratings_fixture = tmp_path / "src_ratings.tsv.gz"
        episode_fixture = tmp_path / "src_episode.tsv.gz"
        _write_gzip_tsv(ratings_fixture, ratings_rows)
        _write_gzip_tsv(episode_fixture, episode_rows)

        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream({"ratings": ratings_fixture, "episode": episode_fixture})
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        # Reference: the pre-streaming algorithm applied to the same rows,
        # header row included since csv.reader does not skip it.
        reference_ratings = {line[0]: line[1] for line in ratings_rows}
        expected = {}
        for imdb_id, parent_id, season_num, episode_num in episode_rows:
            if imdb_id not in reference_ratings:
                continue
            expected.setdefault(parent_id, {}).setdefault(season_num, {})[episode_num] = reference_ratings[imdb_id]

        result = imdb.episode_ratings

        assert result == expected
        assert "tt0200001" not in result

    def test_no_tsv_created_and_stale_tsv_removed(self, tmp_path):
        """A pre-existing title.episode.tsv (left behind by an older, pre-streaming
        version that wrote a ~1 GB intermediate .tsv and could die mid-run before
        deleting it) is removed, and the streaming implementation never creates one
        of its own -- checked both mid-stream and after the interface finishes, not
        just at the very end.
        """
        tsv_path = tmp_path / "title.episode.tsv"
        tsv_path.write_text("stale leftover from a version that died mid-run")

        fixture = tmp_path / "src_episode.tsv.gz"
        _write_gzip_tsv(
            fixture,
            [
                ["tconst", "parentTconst", "seasonNumber", "episodeNumber"],
                ["tt0000001", "tt0100001", "1", "1"],
            ],
        )
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream({"episode": fixture})
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        with imdb._interface_rows("episode") as (rows, _progress):
            # Removed as soon as the interface starts, before download even begins.
            assert not tsv_path.exists()
            list(rows)
            # Still absent after fully consuming the stream -- nothing wrote it back.
            assert not tsv_path.exists()

        assert not tsv_path.exists()
        assert not (tmp_path / "title.episode.tsv.gz").exists()

    def test_gz_cleanup_runs_even_when_consumer_raises(self, tmp_path):
        """Cleanup of the downloaded .tsv.gz lives in a finally block, so it
        must run even when the code consuming the rows raises.
        """
        fixture = tmp_path / "src_ratings.tsv.gz"
        _write_gzip_tsv(
            fixture,
            [
                ["tconst", "averageRating", "numVotes"],
                ["tt0000001", "5.6", "1645"],
            ],
        )
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream({"ratings": fixture})
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        with pytest.raises(RuntimeError, match="boom"):
            with imdb._interface_rows("ratings") as (rows, _progress):
                raise RuntimeError("boom")

        assert not (tmp_path / "title.ratings.tsv.gz").exists()


# ---------------------------------------------------------------------------
# prefetch() and the cache-backed get_rating/get_genres/get_episode_rating
# path (modules/cache.py's imdb_bulk_ratings/imdb_bulk_genres/imdb_bulk_episodes
# tables).
#
# Real (SQLite, tmp_path-backed) Cache instances are used throughout -- see
# tests/test_cache.py, which does the same rather than mocking the cache layer.
# Network access is stubbed the same way as TestInterfaceStreaming above:
# requests.get_stream copies a local gzipped-TSV fixture, never touching the network.
# ---------------------------------------------------------------------------


def make_cache(tmp_path, expiration=30):
    """Build a real SQLite-backed Cache in tmp_path.

    modules/cache.py does ``logger = util.logger`` at import time -- a separate
    binding from modules.util.logger, same as modules/imdb.py (see the note at the
    top of this file's docstring / the class-level _mock_logger fixtures below) -- so
    conftest's autouse patch_util_logger fixture never reaches it. Patch
    modules.cache.logger directly, matching tests/test_cache.py's own make_cache.
    """
    from modules import cache as cache_module
    from modules.cache import Cache

    cache_module.logger = FakeLogger()
    return Cache(config_path=str(tmp_path / "config.yml"), expiration=expiration)


RATINGS_ROWS = [
    ["tconst", "averageRating", "numVotes"],
    ["tt1000001", "8.1", "500"],
    ["tt1000002", "7.9", "450"],
    ["tt1000003", "8.4", "600"],
]
BASICS_ROWS = [
    ["tconst", "titleType", "primaryTitle", "originalTitle", "isAdult", "startYear", "endYear", "runtimeMinutes", "genres"],
    ["tt1000001", "movie", "A", "A", "0", "1990", "\\N", "90", "Action,Comedy"],
    ["tt1000002", "movie", "B", "B", "0", "1991", "\\N", "95", "Comedy,Drama"],
]
EPISODE_ROWS = [
    ["tconst", "parentTconst", "seasonNumber", "episodeNumber"],
    ["tt1000001", "tt0100001", "1", "1"],
    ["tt1000002", "tt0100001", "1", "2"],
    ["tt1000003", "tt0100001", "2", "1"],
    # Absent from ratings entirely -- both paths must skip it, not KeyError.
    ["tt2000001", "tt0200001", "1", "1"],
]


def _write_bulk_fixtures(tmp_path):
    fixtures = {
        "ratings": tmp_path / "src_ratings.tsv.gz",
        "basics": tmp_path / "src_basics.tsv.gz",
        "episode": tmp_path / "src_episode.tsv.gz",
    }
    _write_gzip_tsv(fixtures["ratings"], RATINGS_ROWS)
    _write_gzip_tsv(fixtures["basics"], BASICS_ROWS)
    _write_gzip_tsv(fixtures["episode"], EPISODE_ROWS)
    return fixtures


class TestPrefetchCacheBacked:

    @pytest.fixture(autouse=True)
    def _mock_logger(self, monkeypatch):
        monkeypatch.setattr("modules.imdb.logger", FakeLogger())

    def test_warm_fresh_cache_performs_zero_downloads(self, tmp_path):
        """Acceptance criterion: 'with a warm cache, a run performs zero IMDb dataset
        downloads.' Seed the bulk tables and mark them fresh directly -- as if an
        earlier prefetch() already ran on a previous run -- then prove prefetch()
        never touches requests.get_stream at all."""
        cache = make_cache(tmp_path)
        cache.populate_imdb_bulk("ratings", iter([("tt1000001", "8.1")]))
        cache.update_imdb_bulk_state("ratings", 1)
        cache.populate_imdb_bulk("basics", iter([("tt1000001", "Action,Comedy")]))
        cache.update_imdb_bulk_state("basics", 1)
        cache.populate_imdb_bulk("episode", iter([("tt0100001", "1", "1", "8.1")]))
        cache.update_imdb_bulk_state("episode", 1)

        requests = MagicMock()
        imdb = IMDb(requests=requests, cache=cache, default_dir=str(tmp_path))

        imdb.prefetch(["tt1000001"], parent_ids=["tt0100001"])

        requests.get_stream.assert_not_called()
        assert imdb.get_rating("tt1000001") == "8.1"
        assert imdb.get_genres("tt1000001") == ["Action", "Comedy"]
        assert imdb.get_episode_rating("tt0100001", 1, 1) == "8.1"
        requests.get_stream.assert_not_called()

    def test_stale_cache_repopulates_then_serves_from_cache(self, tmp_path):
        """A stale (here: absent) cache triggers exactly one download per interface
        (ratings, basics, episode); a later prefetch() against the now-warm cache must
        not download again."""
        fixtures = _write_bulk_fixtures(tmp_path)
        cache = make_cache(tmp_path)
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream(fixtures)
        imdb = IMDb(requests=requests, cache=cache, default_dir=str(tmp_path))

        imdb.prefetch(["tt1000001"], parent_ids=["tt0100001"])

        assert requests.get_stream.call_count == 3
        assert imdb.get_rating("tt1000001") == "8.1"
        assert imdb.get_genres("tt1000001") == ["Action", "Comedy"]
        assert imdb.get_episode_rating("tt0100001", 1, 1) == "8.1"
        assert imdb.get_episode_rating("tt0100001", 1, 2) == "7.9"

        _loaded_at, _row_count, expired = cache.query_imdb_bulk_state("ratings", 1)
        assert expired is False

        # A second IMDb instance sharing the same now-warm cache must not download again.
        requests2 = MagicMock()
        imdb2 = IMDb(requests=requests2, cache=cache, default_dir=str(tmp_path))
        imdb2.prefetch(["tt1000002"], parent_ids=["tt0100001"])
        requests2.get_stream.assert_not_called()
        assert imdb2.get_rating("tt1000002") == "7.9"

    def test_genuinely_stale_cache_repopulates(self, tmp_path):
        """Distinct from the absent-state case above: a bulk table that already has a
        row in imdb_bulk_state, but one older than imdb_interface_expiration, must also
        be treated as needing repopulation (query_imdb_bulk_state's `expired is True`
        branch, not just `expired is None`)."""
        cache = make_cache(tmp_path)
        cache.populate_imdb_bulk("ratings", iter([("tt1000001", "1.0")]))  # stale value
        cache.update_imdb_bulk_state("ratings", 1)
        stale = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        with sqlite3.connect(cache.cache_path) as connection:
            connection.execute("UPDATE imdb_bulk_state SET loaded_at = ? WHERE interface = ?", (stale, "ratings"))

        fixtures = _write_bulk_fixtures(tmp_path)
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream(fixtures)
        imdb = IMDb(requests=requests, cache=cache, default_dir=str(tmp_path))

        rating = imdb.get_rating("tt1000001")

        assert requests.get_stream.call_count == 1
        assert rating == "8.1"  # the fresh fixture value, not the stale "1.0"

    def test_cache_path_matches_phase1_in_memory_path(self, tmp_path):
        """get_rating/get_genres/get_episode_rating must return identical values from
        the cache-backed path and the Phase 1 fully-in-memory path, for the same rows
        -- including the ids that both paths must skip (missing rating, missing id)."""
        fixtures = _write_bulk_fixtures(tmp_path)

        requests_phase1 = MagicMock()
        requests_phase1.get_stream.side_effect = _stub_get_stream(fixtures)
        phase1 = IMDb(requests=requests_phase1, cache=None, default_dir=str(tmp_path))

        cache = make_cache(tmp_path)
        requests_cached = MagicMock()
        requests_cached.get_stream.side_effect = _stub_get_stream(fixtures)
        cached = IMDb(requests=requests_cached, cache=cache, default_dir=str(tmp_path))
        cached.prefetch(["tt1000001", "tt1000002", "tt1000003"], parent_ids=["tt0100001", "tt0200001"])

        for imdb_id in ["tt1000001", "tt1000002", "tt1000003", "tt9999999"]:
            assert cached.get_rating(imdb_id) == phase1.get_rating(imdb_id)
            assert cached.get_genres(imdb_id) == phase1.get_genres(imdb_id)
        for parent_id, season, episode in [("tt0100001", 1, 1), ("tt0100001", 1, 2), ("tt0100001", 2, 1), ("tt0200001", 1, 1)]:
            assert cached.get_episode_rating(parent_id, season, episode) == phase1.get_episode_rating(parent_id, season, episode)
        # Spot-check at least one of these is a real value, not just None == None.
        assert cached.get_episode_rating("tt0100001", 1, 1) == "8.1"
        assert cached.get_episode_rating("tt0200001", 1, 1) is None

    def test_cache_none_getters_match_phase1_behaviour(self, tmp_path):
        """With cache=None, get_rating/get_genres/get_episode_rating must fall back to
        the pre-cache in-memory implementation and behave exactly like it -- no crash,
        correct values, nothing silently skipped."""
        fixtures = _write_bulk_fixtures(tmp_path)
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream(fixtures)
        imdb = IMDb(requests=requests, cache=None, default_dir=str(tmp_path))

        imdb.prefetch(["tt1000001"], parent_ids=["tt0100001"])

        assert imdb.get_rating("tt1000001") == "8.1"
        assert imdb.get_rating("tt9999999") is None
        assert imdb.get_genres("tt1000001") == ["Action", "Comedy"]
        assert imdb.get_genres("tt9999999") == []
        assert imdb.get_episode_rating("tt0100001", 1, 1) == "8.1"
        assert imdb.get_episode_rating("tt0100001", 9, 9) is None

    def test_getter_called_without_prefetch_still_correct(self, tmp_path):
        """A caller that skips prefetch() entirely -- e.g. operations.py's per-item
        loop -- must still get correct answers: slower (a miss populates the cache on
        demand), but correct."""
        fixtures = _write_bulk_fixtures(tmp_path)
        cache = make_cache(tmp_path)
        requests = MagicMock()
        requests.get_stream.side_effect = _stub_get_stream(fixtures)
        imdb = IMDb(requests=requests, cache=cache, default_dir=str(tmp_path))

        assert imdb.get_rating("tt1000001") == "8.1"
        assert imdb.get_genres("tt1000001") == ["Action", "Comedy"]
        assert imdb.get_episode_rating("tt0100001", 1, 1) == "8.1"
        assert requests.get_stream.call_count == 3
