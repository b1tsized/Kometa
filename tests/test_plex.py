"""Tests for modules/plex.py — the Plex class.

Focuses on methods that can be tested in isolation without a real Plex
server connection.  Test instances are created via ``Plex.__new__`` with
manually-set attributes.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from plexapi.audio import Album
from plexapi.exceptions import BadRequest, NotFound
from plexapi.video import Episode, Season
from requests.exceptions import ConnectionError, ReadTimeout
from tenacity import wait_none

import modules.builder  # noqa: F401 — pre-import to break circular deps
from modules.plex import Plex
from modules.util import Failed
from tests.conftest import FakeLogger

# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


def make_plex(**attrs) -> Plex:
    """Create a minimal Plex instance with ``Plex.__new__``.

    Defaults provide enough for basic method calls.  Override any
    attribute via keyword arguments.

    Sets ``Plex.logger`` and ``plex_module.logger`` to FakeLogger.
    """
    import modules.plex as plex_module

    plex = Plex.__new__(Plex)

    # Required by Library base class
    plex.name = attrs.pop("name", "Test Library")
    plex.is_movie = attrs.pop("is_movie", True)
    plex.is_show = attrs.pop("is_show", False)
    plex.type = attrs.pop("type", "Movie")
    plex.cached_items = attrs.pop("cached_items", {})
    plex.collection_names = attrs.pop("collection_names", [])
    plex.collection_files = attrs.pop("collection_files", [])
    plex.config = attrs.pop("config", SimpleNamespace(notify=MagicMock(), notify_delete=MagicMock()))

    # Required by Plex class
    plex.plex = attrs.pop("plex", None)
    plex.url = attrs.pop("url", "http://localhost:32400")
    plex.token = attrs.pop("token", "fake-token")
    plex.PlexServer = attrs.pop("PlexServer", MagicMock())
    plex.Plex = attrs.pop("Plex", MagicMock())
    plex.session = attrs.pop("session", MagicMock())
    plex.timeout = attrs.pop("timeout", 30)
    plex.container_size = attrs.pop("container_size", 500)

    # Apply any remaining overrides
    for key, value in attrs.items():
        setattr(plex, key, value)

    plex_module.logger = FakeLogger()
    return plex


def make_plex_item(
    rating_key: int = 1,
    title: str = "Test Item",
    year: int = 2023,
    **extras,
) -> MagicMock:
    """Return a MagicMock that looks like a Plex video object."""
    item = MagicMock()
    item.ratingKey = rating_key
    item.title = title
    item.year = year
    item.type = extras.pop("type", "movie")
    for key, value in extras.items():
        setattr(item, key, value)
    return item


# ═══════════════════════════════════════════════════════════════════════
# image_update
# ═══════════════════════════════════════════════════════════════════════


class TestImageUpdate:
    def test_tmdb_reset_returns_structured_result_and_logs_success(self):
        import modules.plex as plex_module

        plex = make_plex(mass_poster_update={"source": "tmdb", "language": None})
        plex.upload_poster = MagicMock()
        plex.item_labels = MagicMock(return_value=[])

        result = plex.image_update(make_plex_item(), None, tmdb=("tmdb", "https://image.tmdb.org/poster.jpg"), title="S01E01")

        assert result == ("Reset", "TMDb", "Updated")
        plex.upload_poster.assert_called_once()
        assert "S01E01 Poster | Reset from TMDb" in plex_module.logger.info_messages

    def test_missing_tmdb_reset_returns_missing_result_and_keeps_warning(self):
        import modules.plex as plex_module

        plex = make_plex(mass_poster_update={"source": "tmdb", "language": None})

        result = plex.image_update(make_plex_item(), None, tmdb=("tmdb", None), title="S01E01")

        assert result == ("Reset", "TMDb", "Missing")
        assert "S01E01 Poster | No Reset Image Found" in plex_module.logger.warning_messages

    def test_asset_reset_is_counted_under_actual_source(self):
        plex = make_plex(mass_poster_update={"source": "tmdb", "language": None})
        plex.upload_poster = MagicMock()
        plex.item_labels = MagicMock(return_value=[])

        result = plex.image_update(make_plex_item(), SimpleNamespace(location="/assets/poster.jpg"), tmdb=("tmdb", "https://image.tmdb.org/poster.jpg"))

        assert result == ("Reset", "Assets", "Updated")


# ═══════════════════════════════════════════════════════════════════════
# validate_image_size
# ═══════════════════════════════════════════════════════════════════════


class TestValidateImageSize:
    def test_returns_true_when_under_limit(self, tmp_path):
        plex = make_plex()
        path = tmp_path / "small.jpg"
        path.write_bytes(b"a" * 100)
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is True

    def test_returns_false_when_over_limit(self, tmp_path, monkeypatch):
        import modules.plex as plex_module

        monkeypatch.setattr(plex_module, "MAX_IMAGE_SIZE", 50)
        plex = make_plex()
        path = tmp_path / "large.jpg"
        path.write_bytes(b"a" * 100)
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is False

    def test_zero_byte_file_under_limit(self, tmp_path):
        plex = make_plex()
        path = tmp_path / "empty.jpg"
        path.write_bytes(b"")
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is True

    def test_exactly_at_limit(self, tmp_path, monkeypatch):
        import modules.plex as plex_module

        monkeypatch.setattr(plex_module, "MAX_IMAGE_SIZE", 10)
        plex = make_plex()
        path = tmp_path / "exact.jpg"
        path.write_bytes(b"1234567890")  # 10 bytes
        assert plex.validate_image_size(SimpleNamespace(location=str(path), compare="abc")) is False


# ═══════════════════════════════════════════════════════════════════════
# notify / notify_delete
# ═══════════════════════════════════════════════════════════════════════


class TestNotify:
    def test_notify_delegates_to_config(self):
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.notify("Something happened", collection="Test Collection")
        mock_config.notify.assert_called_once()
        args, kwargs = mock_config.notify.call_args
        assert kwargs.get("server") == "MyServer"
        assert kwargs.get("collection") == "Test Collection"

    def test_notify_delete_delegates_to_config(self):
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.notify_delete("Collection removed")
        mock_config.notify_delete.assert_called_once()
        args, kwargs = mock_config.notify_delete.call_args
        assert kwargs.get("server") == "MyServer"
        assert kwargs.get("library") == "Test Library"

    def test_notify_playlist_delete_omits_library(self):
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.notify_delete("Playlist removed", playlist=True)
        mock_config.notify_delete.assert_called_once_with("Playlist removed", server="MyServer", library=None)


# ═══════════════════════════════════════════════════════════════════════
# search keys
# ═══════════════════════════════════════════════════════════════════════


class TestSearchKeys:
    def test_folder_location_uses_plex_source_filter(self):
        list_filters = MagicMock(
            return_value=[
                SimpleNamespace(filter="genre", title="Genre"),
                SimpleNamespace(filter="source", title="Folder Location"),
            ]
        )
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=list_filters,
        )
        plex = make_plex(Plex=section)

        assert plex.get_search_key("folder_location") == "source"
        list_filters.assert_called_once_with("movie")

    def test_folder_location_uses_requested_track_filter_type(self):
        list_filters = MagicMock(return_value=[SimpleNamespace(filter="source", title="Folder Location")])
        section = SimpleNamespace(TYPE="artist", listFilters=list_filters)
        plex = make_plex(Plex=section, is_movie=False, type="Music")

        assert plex.get_search_key("folder_location", libtype="track") == "source"
        list_filters.assert_called_once_with("track")

    def test_folder_location_falls_back_to_filter_title(self):
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=lambda libtype: [SimpleNamespace(filter="location", title="Folder Location")],
        )
        plex = make_plex(Plex=section)

        assert plex.get_search_key("folder_location") == "location"

    def test_folder_location_choices_map_paths_to_plex_location_ids(self):
        list_filters = MagicMock(return_value=[SimpleNamespace(filter="source", title="Folder Location")])
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=list_filters,
        )
        plex = make_plex(Plex=section)
        plex.get_tags = MagicMock(
            return_value=[
                SimpleNamespace(title="/media/movies", key="7"),
                SimpleNamespace(title="/media/movies-4k", key="8"),
            ]
        )

        choices, names = plex.get_search_choices("folder_location", title=False, libtype="track")

        assert choices["/media/movies"] == "7"
        assert choices["/media/movies-4k"] == "8"
        assert names == ["/media/movies", "/media/movies-4k"]
        list_filters.assert_called_once_with("track")
        plex.get_tags.assert_called_once_with("source")

    def test_folder_location_raises_when_plex_does_not_expose_filter(self):
        section = SimpleNamespace(
            TYPE="movie",
            listFilters=lambda libtype: [SimpleNamespace(filter="genre", title="Genre")],
        )
        plex = make_plex(Plex=section)

        with pytest.raises(NotFound, match="folder_location"):
            plex.get_search_key("folder_location")

        with pytest.raises(Failed, match="folder_location not supported"):
            plex.get_search_choices("folder_location")


# ═══════════════════════════════════════════════════════════════════════
# item_labels
# ═══════════════════════════════════════════════════════════════════════


class TestItemLabels:
    def test_returns_labels_from_item(self):
        labels = [SimpleNamespace(tag="Kometa"), SimpleNamespace(tag="PMM")]
        item = make_plex_item(labels=labels)
        plex = make_plex()
        assert plex.item_labels(item) == labels

    def test_returns_empty_list_when_no_labels(self):
        item = make_plex_item(labels=[])
        plex = make_plex()
        assert plex.item_labels(item) == []


# ═══════════════════════════════════════════════════════════════════════
# find_poster_url
# ═══════════════════════════════════════════════════════════════════════


class TestFindPosterUrl:
    def test_returns_none_for_unknown_item(self):
        """Without TMDb mapping, find_poster_url returns None."""
        from plexapi.video import Movie

        item = MagicMock(spec=Movie)
        item.ratingKey = 1
        plex = make_plex(movie_rating_key_map={})
        url = plex.find_poster_url(item)
        assert url is None


# ═══════════════════════════════════════════════════════════════════════
# load_from_cache / load_list_from_cache
# ═══════════════════════════════════════════════════════════════════════


class TestLoadFromCache:
    def test_cache_hit(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        assert plex.load_from_cache(101) is item

    def test_cache_miss(self):
        plex = make_plex()
        assert plex.load_from_cache(999) is None


class TestLoadListFromCache:
    def test_all_hit(self):
        items = {1: make_plex_item(rating_key=1), 2: make_plex_item(rating_key=2)}
        plex = make_plex(cached_items={k: (v, True) for k, v in items.items()})
        result = plex.load_list_from_cache([1, 2])
        assert len(result) == 2
        assert result[0] is items[1]

    def test_partial_miss(self):
        items = {1: make_plex_item(rating_key=1)}
        plex = make_plex(cached_items={1: (items[1], True)})
        result = plex.load_list_from_cache([1, 999])
        assert len(result) == 1
        assert result[0] is items[1]

    def test_all_miss(self):
        plex = make_plex()
        assert plex.load_list_from_cache([999, 888]) == []


# ═══════════════════════════════════════════════════════════════════════
# search / exact_search
# ═══════════════════════════════════════════════════════════════════════


class TestSearch:
    def test_search_calls_plex_library(self):
        mock_lib = MagicMock()
        mock_lib.search.return_value = [make_plex_item()]
        plex = make_plex(Plex=mock_lib)
        results = plex.search(title="Test", libtype="movie")
        mock_lib.search.assert_called_once_with(title="Test", sort=None, maxresults=None, libtype="movie")
        assert len(results) == 1

    def test_exact_search_with_year(self):
        mock_lib = MagicMock()
        mock_lib.search.return_value = [make_plex_item()]
        plex = make_plex(Plex=mock_lib)
        plex.exact_search(title="Test Movie", year=2023)
        mock_lib.search.assert_called_once_with(libtype=None, **{"title=": "Test Movie", "year": 2023})


# ═══════════════════════════════════════════════════════════════════════
# fetch_item
# ═══════════════════════════════════════════════════════════════════════


class TestFetchItem:
    def test_returns_cached_item(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        plex.reload = MagicMock(return_value=item)
        result = plex.fetch_item(101)
        assert result is item

    def test_raises_failed_for_missing(self):
        from plexapi.exceptions import NotFound as PlexNotFound

        plex = make_plex()
        plex.fetchItem = MagicMock(side_effect=PlexNotFound("not found"))
        plex.item_reload = MagicMock()
        import modules.util as util

        with pytest.raises(util.Failed, match="not found"):
            plex.fetch_item(999)

    def test_single_key_fetch_item_does_not_use_batch_path(self):
        """fetch_item()'s single-key path must keep working unchanged -- it
        should never route through fetch_items()/fetchItemsByKeys()."""
        from plexapi.video import Movie

        item = MagicMock(spec=Movie)
        item.ratingKey = 999
        plex = make_plex()
        plex.fetchItem = MagicMock(return_value=item)
        plex.fetchItemsByKeys = MagicMock()
        plex.item_reload = MagicMock()

        result = plex.fetch_item(999)

        assert result is item
        plex.fetchItemsByKeys.assert_not_called()
        plex.fetchItem.assert_called_once_with(999)


# ═══════════════════════════════════════════════════════════════════════
# fetch_items
# ═══════════════════════════════════════════════════════════════════════


class TestFetchItems:
    """fetch_items() is the multi-key counterpart to fetch_item(): it chunks a
    list of rating keys into <=100-key requests (plexapi turns a list of ints
    into one ``/library/metadata/1,2,3`` request), seeds cached_items for
    whatever Plex returns following get_all()'s (item, False) / never-
    downgrade convention, and tolerates Plex silently omitting unknown or
    deleted keys from a chunk's response instead of erroring.
    """

    @staticmethod
    def _echo_fetcher():
        """A fetchItemsByKeys stand-in that returns one item per requested key."""
        return MagicMock(side_effect=lambda chunk: [make_plex_item(rating_key=rk) for rk in chunk])

    def test_cold_fetch_of_1000_keys_issues_about_10_requests(self):
        plex = make_plex()
        plex.fetchItemsByKeys = self._echo_fetcher()

        keys = list(range(1, 1001))
        result = plex.fetch_items(keys)

        assert plex.fetchItemsByKeys.call_count == 10
        for call in plex.fetchItemsByKeys.call_args_list:
            assert len(call.args[0]) <= 100
        assert len(result) == 1000
        for rk in keys:
            assert plex.cached_items[rk] == (plex.cached_items[rk][0], False)

    def test_chunks_at_exactly_100_keys_per_request(self):
        plex = make_plex()
        plex.fetchItemsByKeys = self._echo_fetcher()

        plex.fetch_items(list(range(1, 101)))
        assert plex.fetchItemsByKeys.call_count == 1

        plex.fetch_items(list(range(101, 202)))  # 101 more keys -> 2 more chunks
        assert plex.fetchItemsByKeys.call_count == 1 + 2

    def test_cached_keys_are_not_rerequested(self):
        cached_item = make_plex_item(rating_key=10)
        plex = make_plex(cached_items={10: (cached_item, False)})
        plex.fetchItemsByKeys = self._echo_fetcher()

        result = plex.fetch_items([10, 11])

        plex.fetchItemsByKeys.assert_called_once_with([11])
        assert cached_item in result

    def test_all_keys_cached_skips_network_entirely(self):
        cached_item = make_plex_item(rating_key=10)
        plex = make_plex(cached_items={10: (cached_item, True)})
        plex.fetchItemsByKeys = MagicMock()

        result = plex.fetch_items([10])

        plex.fetchItemsByKeys.assert_not_called()
        assert result == [cached_item]

    def test_missing_key_in_chunk_does_not_raise_and_returns_found_items(self):
        """Plex silently omits an unknown/deleted rating key from the response
        instead of erroring for the whole chunk -- verified against
        plexapi.base.PlexObject.fetchItems, which just parses whatever the
        server hands back with no per-key existence check."""
        plex = make_plex()
        found_item = make_plex_item(rating_key=20)
        plex.fetchItemsByKeys = MagicMock(return_value=[found_item])

        result = plex.fetch_items([20, 21])

        assert result == [found_item]
        assert 20 in plex.cached_items
        assert 21 not in plex.cached_items

    def test_chunk_raising_not_found_is_skipped_not_fatal(self):
        from plexapi.exceptions import NotFound as PlexNotFound

        plex = make_plex()
        plex.fetchItemsByKeys = MagicMock(side_effect=PlexNotFound("gone"))

        result = plex.fetch_items([30, 31])

        assert result == []
        assert plex.cached_items == {}

    def test_seeded_entries_use_is_full_false(self):
        plex = make_plex()
        item = make_plex_item(rating_key=40)
        plex.fetchItemsByKeys = MagicMock(return_value=[item])

        plex.fetch_items([40])

        assert plex.cached_items[40] == (item, False)

    def test_does_not_downgrade_an_existing_full_entry(self):
        full_item = make_plex_item(rating_key=50)
        listing_item = make_plex_item(rating_key=50)
        plex = make_plex()
        plex.cached_items[50] = (full_item, True)
        plex.fetchItemsByKeys = MagicMock(return_value=[listing_item])

        result = plex.fetch_items([50])

        # Key 50 is already cached, so it's filtered out before any network
        # call is made -- it's never handed to fetchItemsByKeys in the first
        # place, let alone downgraded.
        plex.fetchItemsByKeys.assert_not_called()
        assert plex.cached_items[50] == (full_item, True)
        assert result == [full_item]

    def test_duplicate_keys_in_request_are_deduplicated(self):
        plex = make_plex()
        plex.fetchItemsByKeys = self._echo_fetcher()

        plex.fetch_items([70, 70, 70])

        plex.fetchItemsByKeys.assert_called_once_with([70])


# ═══════════════════════════════════════════════════════════════════════
# get_all
# ═══════════════════════════════════════════════════════════════════════


class TestGetAll:
    """get_all() must seed ``cached_items`` for every item it lists, at any
    builder level, so a later fetch_item()/reload() reuses the listing
    object instead of issuing a redundant per-item network fetch.  Seeded
    entries must be ``is_full=False`` (they lack detail fields like labels
    and collections that only a single-item GET returns) and must never
    downgrade an entry that's already been fully reloaded.
    """

    @staticmethod
    def _mock_listing(plex, items):
        """Wire the paginated-query internals so get_all() returns ``items``
        in a single page without touching a real Plex server."""
        plex.Plex.key = "1"
        plex.Plex._server.query = MagicMock(return_value=SimpleNamespace(attrib={"totalSize": str(len(items))}))
        plex.Plex.findItems = MagicMock(return_value=items)

    def test_sub_level_seeds_cached_items_as_not_full(self):
        items = [make_plex_item(rating_key=rk, type="episode") for rk in (201, 202, 203)]
        plex = make_plex(_all_items=[])
        self._mock_listing(plex, items)

        results = plex.get_all(builder_level="episode")

        assert results == items
        for item in items:
            assert plex.cached_items[item.ratingKey] == (item, False)

    def test_seeded_item_fetch_issues_no_network_call(self):
        """Load-bearing: fetch_item() for a rating key seeded by get_all()
        must not fall through to a network fetchItem call — that redundant
        per-item request is exactly the one get_all()'s cached_items seeding
        eliminates."""
        item = make_plex_item(rating_key=301, type="episode")
        plex = make_plex(_all_items=[])
        self._mock_listing(plex, [item])
        plex.get_all(builder_level="episode")

        plex.fetchItem = MagicMock()
        plex.item_reload = MagicMock()

        result = plex.fetch_item(301)

        assert result is item
        plex.fetchItem.assert_not_called()

    def test_full_entry_is_not_downgraded_by_a_later_listing(self):
        full_item = make_plex_item(rating_key=401, type="episode")
        listing_item = make_plex_item(rating_key=401, type="episode")
        plex = make_plex(cached_items={401: (full_item, True)}, _all_items=[])
        self._mock_listing(plex, [listing_item])

        plex.get_all(builder_level="episode")

        assert plex.cached_items[401] == (full_item, True)

    def test_reload_force_true_refetches_seeded_item(self):
        item = make_plex_item(rating_key=501, type="episode")
        plex = make_plex(_all_items=[])
        self._mock_listing(plex, [item])
        plex.get_all(builder_level="episode")
        assert plex.cached_items[501] == (item, False)

        plex.item_reload = MagicMock()
        result = plex.reload(item, force=True)

        assert result is item
        plex.item_reload.assert_called_once_with(item)
        assert plex.cached_items[501] == (item, True)

    def test_top_level_get_all_still_populates_all_items(self):
        items = [make_plex_item(rating_key=rk) for rk in (601, 602)]
        plex = make_plex(_all_items=[])
        plex.Plex.TYPE = "movie"
        self._mock_listing(plex, items)

        results = plex.get_all()

        assert results == items
        assert plex._all_items == items
        for item in items:
            assert plex.cached_items[item.ratingKey] == (item, False)


# ═══════════════════════════════════════════════════════════════════════
# get_all pagination -- container_size
# ═══════════════════════════════════════════════════════════════════════


class TestGetAllPagination:
    """Verifies get_all()'s pagination loop against plex.container_size.

    Unlike TestGetAll's ``_mock_listing`` (a single fixed page regardless of
    the requested container_start/size), this wires ``Plex._server.query``
    to genuinely slice the item list according to the
    X-Plex-Container-Start/X-Plex-Container-Size headers it receives, so the
    real pagination arithmetic in ``get_all`` is exercised end to end.
    """

    @staticmethod
    def _mock_paginated_listing(plex, items):
        plex.Plex.key = "1"
        total = len(items)

        def fake_query(key, headers=None):
            start = int(headers["X-Plex-Container-Start"])
            size = int(headers["X-Plex-Container-Size"])
            page_items = items[start : start + size]
            return SimpleNamespace(attrib={"totalSize": str(total)}, page_items=page_items)

        plex.Plex._server.query = MagicMock(side_effect=fake_query)
        plex.Plex.findItems = MagicMock(side_effect=lambda data, initpath=None: data.page_items)

    def test_default_container_size_is_500_when_unset(self):
        """Plex.__init__ reads container_size from params["plex"]; when the
        config layer didn't set it, this documents the value get_all() must
        fall back to -- verified against modules/config.py's check_container_size
        default of 500."""
        plex = make_plex(_all_items=[])
        assert plex.container_size == 500

    def test_explicit_container_size_is_used_in_request_headers(self):
        items = [make_plex_item(rating_key=rk) for rk in range(1, 4)]
        plex = make_plex(_all_items=[], container_size=250)
        self._mock_paginated_listing(plex, items)

        plex.get_all(builder_level="movie")

        call = plex.Plex._server.query.call_args
        assert call.kwargs["headers"]["X-Plex-Container-Size"] == "250"

    def test_pagination_exact_multiple_of_page_size(self):
        """20 items at a 10-item page size: exactly 2 pages, every item
        returned exactly once, in order."""
        items = [make_plex_item(rating_key=rk) for rk in range(1, 21)]
        plex = make_plex(_all_items=[], container_size=10)
        self._mock_paginated_listing(plex, items)

        results = plex.get_all(builder_level="movie")

        assert plex.Plex._server.query.call_count == 2
        assert results == items
        assert len(results) == 20
        assert len({r.ratingKey for r in results}) == 20

    def test_pagination_not_a_multiple_of_page_size(self):
        """25 items at a 10-item page size: 3 pages (10, 10, 5), every item
        returned exactly once, in order."""
        items = [make_plex_item(rating_key=rk) for rk in range(1, 26)]
        plex = make_plex(_all_items=[], container_size=10)
        self._mock_paginated_listing(plex, items)

        results = plex.get_all(builder_level="movie")

        assert plex.Plex._server.query.call_count == 3
        assert results == items
        assert len(results) == 25
        assert len({r.ratingKey for r in results}) == 25

    def test_pagination_total_smaller_than_one_page(self):
        """3 items at the default 500-item page size: a single request
        satisfies the whole library."""
        items = [make_plex_item(rating_key=rk) for rk in range(1, 4)]
        plex = make_plex(_all_items=[])
        self._mock_paginated_listing(plex, items)

        results = plex.get_all(builder_level="movie")

        assert plex.Plex._server.query.call_count == 1
        assert results == items
        assert len(results) == 3

    def test_pagination_empty_library_issues_single_request(self):
        plex = make_plex(_all_items=[], container_size=10)
        self._mock_paginated_listing(plex, [])

        results = plex.get_all(builder_level="movie")

        assert plex.Plex._server.query.call_count == 1
        assert results == []


# ═══════════════════════════════════════════════════════════════════════
# item_cache
# ═══════════════════════════════════════════════════════════════════════


class TestItemCache:
    """``Library.item_cache`` releases ``cached_items``/``_all_items`` once a
    library's run_order finishes, but must leave the (small) ID maps alone
    since playlists resolve items through them after every library is done.
    """

    def test_clears_caches_after_normal_completion(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)}, _all_items=[item])

        with plex.item_cache():
            pass

        assert plex.cached_items == {}
        assert plex._all_items == []

    def test_clears_caches_and_still_reraises_on_exception(self):
        """Regression guard: release must use try/finally, not a bare trailing call.

        A bare ``yield`` followed by cleanup code never reaches that cleanup
        when the wrapped block raises -- ``contextmanager`` re-raises the
        exception at the ``yield`` point and, absent a ``finally``, that
        propagates out of the generator immediately. This test fails if the
        implementation is written that way.
        """
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)}, _all_items=[item])

        class _Boom(Exception):
            pass

        with pytest.raises(_Boom):
            with plex.item_cache():
                raise _Boom("library blew up mid-run")

        assert plex.cached_items == {}
        assert plex._all_items == []

    def test_id_maps_are_not_cleared(self):
        """The ID maps are small and playlists need them after every library finishes."""
        item = make_plex_item(rating_key=101)
        id_maps = dict(
            movie_map={"tt0111161": [101]},
            show_map={"tt0903747": [202]},
            imdb_map={"tt0111161": [101]},
            anidb_map={1: [101]},
            mal_map={1: [101]},
            movie_rating_key_map={101: "tt0111161"},
            show_rating_key_map={202: "tt0903747"},
            imdb_rating_key_map={101: "tt0111161"},
            plex_map={"tt0111161": [101]},
        )
        plex = make_plex(cached_items={101: (item, True)}, _all_items=[item], **id_maps)

        with plex.item_cache():
            pass

        for attr, expected in id_maps.items():
            assert getattr(plex, attr) == expected, f"{attr} should not be touched by item_cache"

    def test_fetch_item_after_release_falls_back_to_network(self):
        """After release, fetch_item must still resolve the item via a fresh fetch."""
        from plexapi.video import Movie

        stale_item = make_plex_item(rating_key=101, title="Stale Cached Copy")
        fresh_item = MagicMock(spec=Movie)
        fresh_item.ratingKey = 101

        plex = make_plex(cached_items={101: (stale_item, False)}, _all_items=[stale_item])
        plex.item_reload = MagicMock()

        with plex.item_cache():
            pass
        assert plex.cached_items == {}

        plex.fetchItem = MagicMock(return_value=fresh_item)
        result = plex.fetch_item(101)

        assert result is fresh_item
        plex.fetchItem.assert_called_once_with(101)
        plex.item_reload.assert_called_once_with(fresh_item)

    def test_all_items_is_defined_on_library_base_class(self):
        """Regression: item_cache() clears self._all_items unconditionally on every
        Library instance (see modules/library.py), but that attribute was previously
        only ever set in Plex.__init__ -- a layering inversion, since Plex is just one
        Library subclass. Library.__init__ (the ABC) must define it directly rather
        than relying on a subclass to have set it first."""
        import inspect

        from modules.library import Library

        source = inspect.getsource(Library.__init__)
        assert "self._all_items" in source, "Library.__init__ must initialise self._all_items itself, not rely on a subclass (e.g. Plex) to have set it first."


# ═══════════════════════════════════════════════════════════════════════
# delete
# ═══════════════════════════════════════════════════════════════════════


class TestDelete:
    def test_delete_calls_server_delete_and_notifies_collection(self):
        item = make_plex_item(type="collection")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))
        plex.delete(item)
        item.delete.assert_called_once()
        mock_config.notify_delete.assert_called_once_with("Collection Test Item deleted", server="MyServer", library="Test Library")

    def test_delete_notifies_playlist_without_library(self):
        item = make_plex_item(title="My Playlist", type="playlist")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config, PlexServer=SimpleNamespace(friendlyName="MyServer"))

        plex.delete(item)

        mock_config.notify_delete.assert_called_once_with("Playlist My Playlist deleted", server="MyServer", library=None)

    def test_delete_can_suppress_notification(self):
        item = make_plex_item(type="playlist")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config)

        plex.delete(item, notify=False)

        item.delete.assert_called_once()
        mock_config.notify_delete.assert_not_called()

    def test_failed_delete_does_not_notify(self):
        item = make_plex_item(type="collection")
        mock_config = MagicMock()
        plex = make_plex(config=mock_config)
        plex.query = MagicMock(side_effect=RuntimeError("delete failed"))

        with pytest.raises(Failed, match="Plex Error: Failed to delete Test Item"):
            plex.delete(item)

        mock_config.notify_delete.assert_not_called()

    def test_delete_user_playlist_includes_user(self):
        item = make_plex_item(title="My Playlist", type="playlist")
        mock_config = MagicMock()
        server = MagicMock()
        server.friendlyName = "MyServer"
        server.switchUser.return_value.playlist.return_value = item
        plex = make_plex(config=mock_config, PlexServer=server)

        plex.delete_user_playlist("My Playlist", "Friend")

        mock_config.notify_delete.assert_called_once_with("Playlist My Playlist deleted on User Friend", server="MyServer", library=None)

    def test_delete_user_playlist_can_suppress_notification(self):
        item = make_plex_item(title="My Playlist", type="playlist")
        mock_config = MagicMock()
        server = MagicMock()
        server.switchUser.return_value.playlist.return_value = item
        plex = make_plex(config=mock_config, PlexServer=server)

        plex.delete_user_playlist("My Playlist", "Friend", notify=False)

        item.delete.assert_called_once()
        mock_config.notify_delete.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════
# moveItem retry behavior
# ═════════════════════════════════════════════════════════════════════


class TestMoveItemRetry:
    def test_bad_request_raises_failed_without_retry_error(self):
        import modules.util as util

        plex = make_plex()
        collection = MagicMock()
        collection.moveItem.side_effect = BadRequest("400 Bad Request")
        item = make_plex_item(title="Test Movie")

        with pytest.raises(util.Failed, match="Plex Error: Failed to move Test Movie: 400 Bad Request"):
            plex.moveItem(collection, item, None)

        collection.moveItem.assert_called_once_with(item, after=None)


class TestPlexRetryPolicy:
    def test_failed_is_terminal_for_generic_query(self):
        plex = make_plex()
        method = MagicMock(side_effect=Failed("terminal failure"))

        with pytest.raises(Failed, match="terminal failure"):
            plex.query(method)

        method.assert_called_once_with()

    def test_reload_wrapped_failed_is_terminal(self):
        plex = make_plex()
        plex.item_reload = MagicMock(side_effect=BadRequest("400 Bad Request"))
        item = make_plex_item(title="Test Movie")

        with pytest.raises(Failed, match="Item Failed to Load: 400 Bad Request"):
            plex.reload(item)

        plex.item_reload.assert_called_once_with(item)

    def test_query_collection_wraps_bad_request_without_retrying(self, monkeypatch):
        plex = make_plex()
        item = make_plex_item(title="Test Movie")
        item.addCollection.side_effect = BadRequest("400 Bad Request")
        monkeypatch.setattr(Plex.query_collection.retry, "wait", wait_none())

        with pytest.raises(Failed, match="Plex Error: Failed to add collection 'Favorites' to Test Movie: 400 Bad Request"):
            plex.query_collection(item, "Favorites")

        item.addCollection.assert_called_once_with("Favorites", locked=True)

    def test_get_actor_id_wraps_bad_request_without_retrying(self, monkeypatch):
        plex = make_plex()
        plex.Plex.hubSearch.side_effect = BadRequest("400 Bad Request")
        monkeypatch.setattr(Plex.get_actor_id.retry, "wait", wait_none())

        with pytest.raises(Failed, match="Plex Error: Failed to find person ID for 'Example Person': 400 Bad Request"):
            plex.get_actor_id("Example Person")

        plex.Plex.hubSearch.assert_called_once_with("Example Person")

    def test_exhausted_transient_error_reraises_underlying_exception(self, monkeypatch):
        plex = make_plex()
        plex.Plex.search.side_effect = ConnectionError("connection lost")
        monkeypatch.setattr(Plex.search.retry, "wait", wait_none())

        with pytest.raises(ConnectionError, match="connection lost"):
            plex.search(title="Test")

        assert plex.Plex.search.call_count == 6


# ════════════════════════════════════════════════════════════════════
# saveMultiEdits retry behavior
# ═══════════════════════════════════════════════════════════════════════


class TestSaveMultiEditsRetry:
    def test_retries_twice_then_succeeds(self, monkeypatch):
        import modules.plex as plex_module

        plex = make_plex()
        plex.Plex.saveMultiEdits.side_effect = [ReadTimeout("timeout-1"), ReadTimeout("timeout-2"), None]
        sleep_mock = MagicMock()
        monkeypatch.setattr(plex_module.time, "sleep", sleep_mock)

        plex._save_multi_edits_with_retry()

        assert plex.Plex.saveMultiEdits.call_count == 3
        sleep_mock.assert_any_call(2)
        sleep_mock.assert_any_call(5)
        assert any("attempt 1 timed out" in message for message in plex_module.logger.info_messages)
        assert any("attempt 2 timed out" in message for message in plex_module.logger.info_messages)

    def test_restores_batch_state_between_timeouts(self, monkeypatch):
        import modules.plex as plex_module

        plex = make_plex()
        plex.Plex._edits = {"items": [MagicMock()], "title.value": "New Title"}
        call_count = 0

        def save_multi_edits():
            nonlocal call_count
            call_count += 1
            if plex.Plex._edits is None:
                raise BadRequest("Batch multi-editing mode not enabled. Must call `batchMultiEdits()` first.")
            plex.Plex._edits = None
            if call_count == 1:
                raise ReadTimeout("timeout-1")

        plex.Plex.saveMultiEdits.side_effect = save_multi_edits
        sleep_mock = MagicMock()
        monkeypatch.setattr(plex_module.time, "sleep", sleep_mock)

        plex._save_multi_edits_with_retry()

        assert call_count == 2
        assert plex.Plex._edits is None

    def test_raises_after_third_timeout(self, monkeypatch):
        import modules.plex as plex_module
        import modules.util as util

        plex = make_plex()
        plex.Plex.saveMultiEdits.side_effect = [ReadTimeout("timeout-1"), ReadTimeout("timeout-2"), ReadTimeout("timeout-3")]
        sleep_mock = MagicMock()
        monkeypatch.setattr(plex_module.time, "sleep", sleep_mock)

        with pytest.raises(util.Failed, match="Plex Error: saveMultiEdits did not respond within the 30-second timeout"):
            plex._save_multi_edits_with_retry()

        assert plex.Plex.saveMultiEdits.call_count == 3
        sleep_mock.assert_any_call(2)
        sleep_mock.assert_any_call(5)
        assert any("attempt 2 timed out" in message for message in plex_module.logger.info_messages)


# ═══════════════════════════════════════════════════════════════════════
# reload
# ═══════════════════════════════════════════════════════════════════════


class TestReload:
    def test_reload_cached_item_does_not_refetch(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex(cached_items={101: (item, True)})
        plex.item_reload = MagicMock()
        result = plex.reload(item)
        assert result is item
        plex.item_reload.assert_not_called()

    def test_reload_uncached_item_fetches(self):
        item = make_plex_item(rating_key=101)
        plex = make_plex()
        plex.item_reload = MagicMock()
        result = plex.reload(item)
        assert result is item
        plex.item_reload.assert_called_once_with(item)


# ═══════════════════════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════════════════════


class TestEdgeCases:
    def test_collection_mode_query_calls_mode_update(self):
        """collection_mode_query calls modeUpdate on the collection."""
        plex = make_plex()
        collection = MagicMock()
        plex.collection_mode_query(collection, "default")
        collection.modeUpdate.assert_called_once_with(mode="default")

    def test_collection_order_query_calls_sort_update(self):
        plex = make_plex()
        collection = MagicMock()
        plex.collection_order_query(collection, "release")
        collection.sortUpdate.assert_called_once_with(sort="release")


# ═══════════════════════════════════════════════════════════════════════
# get_item_display_title / _parent_title_sort
# ═══════════════════════════════════════════════════════════════════════


class TestGetItemDisplayTitle:
    """get_item_display_title() feeds the overlays.py sorted() key (one call per
    item). Its Season/Episode/Album branches used to call .show()/.artist()
    unconditionally -- a network round-trip -- even though the result was only
    ever used when sort=True, and even then re-fetched the same show/artist for
    every child with no memoization. These tests pin: (1) sort=False never
    touches the network at all, (2) sort=True resolves the parent from
    cached_items first and only falls back to .show()/.artist() on a genuine
    miss or an unusable cached value, and (3) every string produced is
    byte-identical to the original unconditional-fetch formula.
    """

    # ── Album ────────────────────────────────────────────────────────────

    def test_album_sort_false_matches_original_formula_and_skips_network(self):
        item = MagicMock(spec=Album)
        item.parentTitle = "Parent Artist"
        item.title = "Album Title"
        item.artist = MagicMock(side_effect=AssertionError(".artist() must not be called when sort=False"))
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=False) == "Parent Artist Album Album Title"
        item.artist.assert_not_called()

    def test_album_sort_true_cache_hit_matches_original_formula_and_skips_network(self):
        artist = make_plex_item(rating_key=55, titleSort="Artist Sort")
        item = MagicMock(spec=Album)
        item.parentRatingKey = 55
        item.titleSort = "Album Sort"
        item.artist = MagicMock(side_effect=AssertionError(".artist() must not be called on a cache hit"))
        plex = make_plex(cached_items={55: (artist, False)})
        assert plex.get_item_display_title(item, sort=True) == "Artist Sort Album Album Sort"
        item.artist.assert_not_called()

    def test_album_sort_true_cache_miss_falls_back_and_memoizes(self):
        artist = make_plex_item(rating_key=55, titleSort="Artist Sort")
        item = MagicMock(spec=Album)
        item.parentRatingKey = 55
        item.titleSort = "Album Sort"
        item.artist = MagicMock(return_value=artist)
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=True) == "Artist Sort Album Album Sort"
        item.artist.assert_called_once()
        # is_full=False: item_reload() is the only site allowed to write is_full=True (see
        # plex.py:1186's include*=False + _autoReload=False contract); _parent_title_sort's
        # fetch_parent() call doesn't go through it, so the seed must stay not-full.
        assert plex.cached_items[55] == (artist, False)

    # ── Season ───────────────────────────────────────────────────────────

    def test_season_sort_false_matches_original_formula_and_skips_network(self):
        item = MagicMock(spec=Season)
        item.parentTitle = "Show Parent"
        item.seasonNumber = 3
        item.show = MagicMock(side_effect=AssertionError(".show() must not be called when sort=False"))
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=False) == "Show Parent Season 3"
        item.show.assert_not_called()

    def test_season_sort_true_cache_hit_matches_original_formula_and_skips_network(self):
        show = make_plex_item(rating_key=60, titleSort="Show Sort")
        item = MagicMock(spec=Season)
        item.parentRatingKey = 60
        item.seasonNumber = 3
        item.show = MagicMock(side_effect=AssertionError(".show() must not be called on a cache hit"))
        plex = make_plex(cached_items={60: (show, False)})
        assert plex.get_item_display_title(item, sort=True) == "Show Sort Season 3"
        item.show.assert_not_called()

    def test_season_sort_true_cache_miss_falls_back_and_memoizes(self):
        show = make_plex_item(rating_key=60, titleSort="Show Sort")
        item = MagicMock(spec=Season)
        item.parentRatingKey = 60
        item.seasonNumber = 3
        item.show = MagicMock(return_value=show)
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=True) == "Show Sort Season 3"
        item.show.assert_called_once()
        # is_full=False -- see the comment on the Album case above.
        assert plex.cached_items[60] == (show, False)

    # ── Episode ──────────────────────────────────────────────────────────

    def test_episode_sort_false_matches_original_formula_and_skips_network(self):
        item = MagicMock(spec=Episode)
        item.grandparentTitle = "Grandparent Show"
        item.seasonEpisode = "s01e02"
        item.show = MagicMock(side_effect=AssertionError(".show() must not be called when sort=False"))
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=False) == "Grandparent Show S01E02"
        item.show.assert_not_called()

    def test_episode_sort_true_cache_hit_matches_original_formula_and_skips_network(self):
        show = make_plex_item(rating_key=70, titleSort="Show Sort")
        item = MagicMock(spec=Episode)
        item.grandparentRatingKey = 70
        item.seasonEpisode = "s01e02"
        item.show = MagicMock(side_effect=AssertionError(".show() must not be called on a cache hit"))
        plex = make_plex(cached_items={70: (show, False)})
        assert plex.get_item_display_title(item, sort=True) == "Show Sort S01E02"
        item.show.assert_not_called()

    def test_episode_sort_true_cache_miss_falls_back_and_memoizes(self):
        show = make_plex_item(rating_key=70, titleSort="Show Sort")
        item = MagicMock(spec=Episode)
        item.grandparentRatingKey = 70
        item.seasonEpisode = "s01e02"
        item.show = MagicMock(return_value=show)
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=True) == "Show Sort S01E02"
        item.show.assert_called_once()
        # is_full=False -- see the comment on the Album case above.
        assert plex.cached_items[70] == (show, False)

    def test_cached_parent_with_empty_titlesort_falls_back_instead_of_returning_empty(self):
        """The failure mode called out in the task: a cached (possibly listing-shape)
        parent whose titleSort reads as an empty string must NOT be trusted -- that
        would silently produce a wrong (empty-prefixed) sort key. It must fall back
        to .show(), exactly like a cache miss would."""
        stale_parent = make_plex_item(rating_key=70, titleSort="")
        real_show = make_plex_item(rating_key=70, titleSort="Real Show Sort")
        item = MagicMock(spec=Episode)
        item.grandparentRatingKey = 70
        item.seasonEpisode = "s01e02"
        item.show = MagicMock(return_value=real_show)
        plex = make_plex(cached_items={70: (stale_parent, False)})
        assert plex.get_item_display_title(item, sort=True) == "Real Show Sort S01E02"
        item.show.assert_called_once()
        # is_full=False -- see the comment on the Album case above.
        assert plex.cached_items[70] == (real_show, False)

    # ── default branch (Movie/Show/Artist/Track) ────────────────────────

    def test_default_branch_matches_original_formula(self):
        item = make_plex_item(rating_key=1, title="Movie Title", titleSort="Movie Sort")
        plex = make_plex()
        assert plex.get_item_display_title(item, sort=False) == "Movie Title"
        assert plex.get_item_display_title(item, sort=True) == "Movie Sort"

    # ── N+1 acceptance criteria ──────────────────────────────────────────

    def test_sorting_episodes_across_shows_issues_at_most_one_lookup_per_show(self):
        """Sorting N episodes across M shows must issue at most M parent lookups
        (one .show() call per distinct show, not one per episode), and ZERO when
        every show is already in cached_items (e.g. seeded by get_all())."""

        def make_episodes(grandparent_key, show, count):
            eps = []
            for n in range(count):
                ep = MagicMock(spec=Episode)
                ep.grandparentRatingKey = grandparent_key
                ep.seasonEpisode = f"s01e{n:02}"
                ep.show = MagicMock(return_value=show)
                eps.append(ep)
            return eps

        show_a = make_plex_item(rating_key=100, titleSort="Show A")
        show_b = make_plex_item(rating_key=200, titleSort="Show B")
        episodes = make_episodes(100, show_a, 5) + make_episodes(200, show_b, 5)

        # Cold: at most one .show() call per distinct show (2 shows -> 2 calls, not 10).
        plex = make_plex()
        sorted(episodes, key=lambda ep: plex.get_item_display_title(ep, sort=True))
        assert sum(ep.show.call_count for ep in episodes) == 2
        assert sum(1 for ep in episodes if ep.grandparentRatingKey == 100 and ep.show.call_count == 1) == 1
        assert sum(1 for ep in episodes if ep.grandparentRatingKey == 200 and ep.show.call_count == 1) == 1

        # Already cached: zero lookups.
        for ep in episodes:
            ep.show.reset_mock()
        plex2 = make_plex(cached_items={100: (show_a, False), 200: (show_b, False)})
        sorted(episodes, key=lambda ep: plex2.get_item_display_title(ep, sort=True))
        assert sum(ep.show.call_count for ep in episodes) == 0
