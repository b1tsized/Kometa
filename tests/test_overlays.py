"""Tests for modules/overlays.py — the Overlays application engine.

Focuses on the simpler public methods: get_overlay_items and remove_overlay.
The compile_overlays and run_overlays methods are deeply coupled to
CollectionBuilder and are tested through integration tests.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401
from modules.util import Failed
from tests.conftest import FakeLogger


def make_overlays(**attrs):
    """Create a minimal Overlays instance via __new__."""
    from modules.overlays import Overlays

    o = Overlays.__new__(Overlays)
    defaults = {
        "config": MagicMock(),
        "cache": MagicMock(),
        "library": MagicMock(),
        "overlays": [],
    }
    defaults.update(attrs)
    for k, v in defaults.items():
        setattr(o, k, v)
    return o


class TestInit:
    def test_sets_attributes(self):
        config = MagicMock()
        cache = MagicMock()
        config.Cache = cache
        lib = MagicMock()
        from modules.overlays import Overlays

        o = Overlays(config, lib)
        assert o.config is config
        assert o.cache is cache
        assert o.library is lib
        assert o.overlays == []


class TestGetOverlayItems:
    def test_searches_library_with_label(self):
        o = make_overlays()
        o.library.search.return_value = ["item1", "item2"]
        result = o.get_overlay_items(label="MyLabel")
        o.library.search.assert_called_once_with(label="MyLabel", libtype=None)
        assert result == ["item1", "item2"]

    def test_filters_ignored_items(self):
        o = make_overlays()
        item_a = MagicMock()
        item_a.ratingKey = "101"
        item_b = MagicMock()
        item_b.ratingKey = "102"
        o.library.search.return_value = [item_a, item_b]
        result = o.get_overlay_items(label="Overlay", ignore=["101"])
        assert result == [item_b]

    def test_empty_library_returns_empty(self):
        o = make_overlays()
        o.library.search.return_value = []
        result = o.get_overlay_items()
        assert result == []


class TestRemoveOverlay:
    @pytest.fixture
    def overlay(self):
        o = make_overlays()
        o.library.find_item_assets.return_value = (None, None, None, None, None, None)
        o.library.item_posters.return_value = "/path/to/poster.jpg"
        return o

    def test_removes_label_via_edit_tags(self, overlay, monkeypatch):
        monkeypatch.setattr("modules.overlays.logger", FakeLogger())
        item = MagicMock()
        overlay.remove_overlay(item, "Test Item", "Overlay", ["/tmp/poster.png"])
        overlay.library.edit_tags.assert_called_once_with("label", item, remove_tags=["Overlay"], do_print=False)

    def test_handles_missing_assets_gracefully(self, overlay, monkeypatch):
        monkeypatch.setattr("modules.overlays.logger", FakeLogger())
        overlay.library.find_item_assets.side_effect = Failed("not found")
        overlay.library.item_posters.side_effect = Failed("not found")
        item = MagicMock()
        overlay.remove_overlay(item, "Test", "Overlay", ["/nonexistent"])
        overlay.library.edit_tags.assert_not_called()


class TestRuntimeValues:
    """_runtime_values() is the memoized item.episodes()/item.tracks() fetch shared
    by the `runtime` and `total_runtime` text-overlay variables -- and the cache-based
    change-detection check above them -- inside run_overlays(). Before this, a show
    with both a `runtime` and `total_runtime` text overlay fetched its full episode
    list from Plex twice per item (once per branch); a show with only one of those
    overlays plus overlay-value cache checking could fetch it a third time. Each call
    site now goes through this one method with a `memo` dict scoped to a single item
    (run_overlays() builds `child_items_cache = {}` fresh every loop iteration).
    """

    def test_show_level_fetches_episodes_once_for_runtime_and_total_runtime(self):
        o = make_overlays()
        item = MagicMock()
        item.episodes.return_value = [MagicMock(duration=1000), MagicMock(duration=2000)]
        memo = {}

        runtime_call = o._runtime_values(item, "show", memo)  # what the `runtime` branch does
        total_runtime_call = o._runtime_values(item, "show", memo)  # what the `total_runtime` branch does

        item.episodes.assert_called_once()
        item.tracks.assert_not_called()
        assert runtime_call == [1000, 2000]
        assert total_runtime_call == [1000, 2000]

    def test_season_level_uses_episodes_and_is_memoized(self):
        o = make_overlays()
        item = MagicMock()
        item.episodes.return_value = [MagicMock(duration=500)]
        memo = {}
        o._runtime_values(item, "season", memo)
        o._runtime_values(item, "season", memo)
        item.episodes.assert_called_once()

    def test_album_and_artist_levels_fetch_tracks_once_and_share_memo(self):
        o = make_overlays()
        item = MagicMock()
        item.tracks.return_value = [MagicMock(duration=100), MagicMock(duration=200)]
        memo = {}
        first = o._runtime_values(item, "album", memo)
        second = o._runtime_values(item, "artist", memo)
        item.tracks.assert_called_once()
        item.episodes.assert_not_called()
        assert first == [100, 200] == second

    def test_filters_children_without_a_usable_duration(self):
        """Preserves the original filter: `hasattr(ep, "duration") and ep.duration`."""
        o = make_overlays()
        item = MagicMock()
        zero_duration = MagicMock(duration=None)
        no_duration_attr = object()
        good = MagicMock(duration=42)
        item.episodes.return_value = [zero_duration, no_duration_attr, good]
        memo = {}
        assert o._runtime_values(item, "show", memo) == [42]

    def test_memo_does_not_leak_between_items(self):
        """run_overlays() builds a fresh `child_items_cache` per loop iteration --
        one item's cached durations must never answer another item's lookup."""
        o = make_overlays()
        item_a = MagicMock()
        item_a.episodes.return_value = [MagicMock(duration=111)]
        item_b = MagicMock()
        item_b.episodes.return_value = [MagicMock(duration=222)]

        memo_a, memo_b = {}, {}
        result_a = o._runtime_values(item_a, "show", memo_a)
        result_b = o._runtime_values(item_b, "show", memo_b)

        assert result_a == [111]
        assert result_b == [222]
        item_a.episodes.assert_called_once()
        item_b.episodes.assert_called_once()

    def test_scoped_like_the_real_loop_two_items_two_overlay_branches_each(self):
        """End-to-end shape of run_overlays()'s per-item loop: for each item, a fresh
        memo is created, then both the `runtime` and `total_runtime` branches query it.
        Each item's children are fetched exactly once; the two items never mix."""
        o = make_overlays()
        item_a = MagicMock()
        item_a.episodes.return_value = [MagicMock(duration=111)]
        item_b = MagicMock()
        item_b.episodes.return_value = [MagicMock(duration=222)]

        results = []
        for item in (item_a, item_b):
            child_items_cache = {}  # mirrors run_overlays()'s per-iteration cache
            results.append(o._runtime_values(item, "show", child_items_cache))  # runtime branch
            results.append(o._runtime_values(item, "show", child_items_cache))  # total_runtime branch

        assert results == [[111], [111], [222], [222]]
        item_a.episodes.assert_called_once()
        item_b.episodes.assert_called_once()
