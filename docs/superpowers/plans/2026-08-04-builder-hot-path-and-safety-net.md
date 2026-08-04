# Builder Hot Path and Safety Net Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the quadratic de-duplication in `CollectionBuilder.filter_and_save_items`, then build the characterization harness that any future structural work on `modules/builder.py` must be gated behind.

**Architecture:** `builder.py` is 296 KB and decides what goes into every collection, so it is simultaneously the highest-value and highest-risk file in the project. This plan does the one measured performance fix that is safe in isolation, then invests in a safety net rather than attempting decomposition. The net captures what every collection resolves to today — membership, order, and counts — as a fingerprint, so a later refactor can prove it changed nothing. Decomposition itself is deliberately **not** in this plan; it is unsafe without the net and it is maintainability work, not performance work.

**Tech Stack:** Python 3.13, pytest, existing `modules/util.py` / `tests/conftest.py` patterns. No new dependencies.

## Global Constraints

- **Collection membership and order must not change.** `add_to_collection` truncates by index at `modules/builder.py:4360` (`self.found_items = self.found_items[: i - 1]`) when `limit` is set, and that truncation runs on the pre-existing order, *before* any Plex-side `collection_order` is applied. So for any size-limited collection, order is load-bearing even when `collection_order` is not configured. Any change that reorders `found_items` silently changes which items make the cut.
- **No threading, asyncio, or multiprocessing.** `modules/timings.py` documents single-threadedness as load-bearing ("no locks").
- **No new dependencies.**
- **Style:** `black .` and `isort .` read `pyproject.toml`. flake8 does NOT — its only config is `.pre-commit-config.yaml:18`. Lint with `flake8 --max-line-length=256 --extend-ignore=E203,W503,E501` over `modules/ tests/`.
- **Changelog:** each task adds a `CHANGELOG.md` entry under `## [Unreleased]` → `### Performance` (Task 1) or `### Added` (Task 2), one to two sentences, user-facing, per `CONTRIBUTING.md:88-98`.
- **Baseline:** branch `perf/imdb-interface-memory` at `9288c69b`, full suite **1075 passing**. Run `./.venv/bin/python -m pytest`.

## File Structure

- `modules/builder.py` — Task 1 touches only the de-duplication check inside `filter_and_save_items` and the initialisation beside `self.found_items`. No other behaviour changes.
- `tests/test_builder.py` — Task 1's tests.
- `tests/characterization/` (new) — Task 2's harness: a fingerprint recorder and a comparison runner, kept separate from the unit suite because it runs against a live Plex server and is opt-in.

---

### Task 1: Replace the quadratic de-duplication with a rating-key set

**Files:**
- Modify: `modules/builder.py:1126-1128` (add the tracking set beside `found_items`)
- Modify: `modules/builder.py:3891` (the `not in` check)
- Test: `tests/test_builder.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `CollectionBuilder._found_keys: set[int]` — the rating keys currently in `self.found_items`. Task 2 does not depend on it.

`modules/builder.py:3891` is `if item not in self.found_items:` — a linear scan through a list, inside a loop over all items, making the de-duplication O(n²). Each comparison also routes through plexapi's `PlexPartialObject.__eq__`, which compares `.key` through the `__getattribute__` override, so the constant factor is high too.

Measured with real plexapi objects:

| Collection size | Current `not in` list | `ratingKey` set | Speedup |
|---|---|---|---|
| 1,000 | 0.56 s | 0.0014 s | 398x |
| 2,000 | 2.27 s | 0.0027 s | 836x |
| 4,000 | 9.48 s | 0.0057 s | 1655x |

Growth is quadratic: doubling the collection size roughly quadruples the time. Kometa's shipped `defaults/` include collections that routinely hold thousands of items.

Two things make this safe to change:
- `PlexPartialObject.__eq__` compares `self.key`, and every item in `found_items` is a distinct Plex object with a distinct `ratingKey`, so a set of rating keys is an exact substitute for list membership.
- The existing `self.filtered_keys` dict at `modules/builder.py:1128` is already keyed by `ratingKey`, so this follows a pattern the file already uses.

Do **not** use a set of the item objects themselves: plexapi's `__hash__` is `hash(repr(self))`, which rebuilds a string on every lookup and would partly defeat the point.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_builder.py
def test_duplicate_items_are_added_once_and_order_is_preserved(make_builder, make_items):
    """De-duplication must keep first-seen order — `limit` truncates found_items by index."""
    builder = make_builder()
    a, b, c = make_items(3)

    builder.filter_and_save_items([(a.ratingKey, "ratingKey"), (b.ratingKey, "ratingKey")])
    builder.filter_and_save_items([(b.ratingKey, "ratingKey"), (c.ratingKey, "ratingKey")])

    assert [i.ratingKey for i in builder.found_items] == [a.ratingKey, b.ratingKey, c.ratingKey]
```

- [ ] **Step 2: Write the test that proves the scan is no longer linear**

```python
def test_dedupe_does_not_scan_found_items_linearly(make_builder, make_items):
    """Guards the optimisation itself: a list `in` check would call __eq__ O(n) times."""
    builder = make_builder()
    items = make_items(50)
    builder.filter_and_save_items([(i.ratingKey, "ratingKey") for i in items])

    comparisons = 0
    original_eq = type(items[0]).__eq__

    def counting_eq(self, other):
        nonlocal comparisons
        comparisons += 1
        return original_eq(self, other)

    type(items[0]).__eq__ = counting_eq
    try:
        builder.filter_and_save_items([(items[-1].ratingKey, "ratingKey")])
    finally:
        type(items[0]).__eq__ = original_eq

    assert comparisons == 0, f"de-dup should be a set lookup, not {comparisons} __eq__ calls"
```

- [ ] **Step 3: Run both and confirm they fail**

Run: `./.venv/bin/python -m pytest tests/test_builder.py -k "duplicate_items or linearly" -v`
Expected: the ordering test may pass already; the comparison-count test must FAIL with a non-zero count.

- [ ] **Step 4: Add the tracking set**

At `modules/builder.py:1126`, beside `self.found_items = []`:

```python
self.found_items = []
# Mirrors found_items for O(1) de-duplication. plexapi's __eq__ compares .key, so a
# rating-key set is an exact substitute for `item not in self.found_items`, without
# the O(n) scan. Do not use a set of items: plexapi's __hash__ is hash(repr(self)).
self._found_keys = set()
```

- [ ] **Step 5: Use it in the de-duplication check**

At `modules/builder.py:3891`, replace `if item not in self.found_items:` with `if item.ratingKey not in self._found_keys:`, and add `self._found_keys.add(item.ratingKey)` immediately alongside the existing `self.found_items.append(item)` so the two never drift.

- [ ] **Step 6: Run the tests**

Run: `./.venv/bin/python -m pytest tests/test_builder.py -v`
Expected: PASS, comparison count 0.

- [ ] **Step 7: Handle the truncation desync**

`add_to_collection` reassigns `self.found_items = self.found_items[: i - 1]` at `modules/builder.py:4360`, which would leave `_found_keys` holding keys no longer present. Confirm by reading the call order that this happens **after** all `filter_and_save_items` calls for that builder, so the set is never consulted again afterwards. Add a comment at the truncation site recording that, so a future editor who moves the truncation earlier knows the set must be rebuilt.

- [ ] **Step 8: Run the full suite**

Run: `./.venv/bin/python -m pytest`
Expected: 1075+ passing.

- [ ] **Step 9: Commit**

```bash
git add modules/builder.py tests/test_builder.py CHANGELOG.md
git commit -m "perf: de-duplicate builder items via rating-key set instead of list scan"
```

---

### Task 2: Collection membership characterization harness

**Files:**
- Create: `tests/characterization/__init__.py`
- Create: `tests/characterization/fingerprint.py`
- Create: `tests/characterization/README.md`
- Test: `tests/characterization/test_fingerprint.py`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `fingerprint_run(config_path: str, out_path: str) -> dict` — runs Kometa in a read-only mode against a real config and writes a JSON fingerprint.
  - `compare_fingerprints(before_path: str, after_path: str) -> list[str]` — returns a list of human-readable differences; empty list means identical.

`modules/builder.py` decides what goes into every collection. Restructuring it without a way to prove membership did not change is the highest-risk work available in this codebase, because the failure mode is silent: no exception, no failing test — collections just quietly contain different items, and Kometa writes that to Plex.

This is the same discipline that made the IMDb work safe. Phase 1 was provable because output identity was reduced to two digests (`275454c6c1e170a2`, `f346f08f6f7ecca6`) that either matched or did not. This task builds the equivalent for collections.

The harness is **opt-in and lives outside the unit suite** — it needs a real Plex server and a real config, so it must never run in CI by default.

- [ ] **Step 1: Write the failing test for the comparison function**

```python
# tests/characterization/test_fingerprint.py
from tests.characterization.fingerprint import compare_fingerprints


def test_identical_fingerprints_compare_clean(tmp_path):
    fp = {"collections": {"Top 250": {"count": 3, "keys": [1, 2, 3], "order_hash": "abc"}}}
    a = tmp_path / "a.json"; b = tmp_path / "b.json"
    a.write_text(json.dumps(fp)); b.write_text(json.dumps(fp))
    assert compare_fingerprints(str(a), str(b)) == []


def test_reordering_is_reported(tmp_path):
    """Order matters: `limit` truncates found_items by index at builder.py:4360."""
    before = {"collections": {"Top 250": {"count": 3, "keys": [1, 2, 3], "order_hash": "abc"}}}
    after = {"collections": {"Top 250": {"count": 3, "keys": [3, 2, 1], "order_hash": "xyz"}}}
    a = tmp_path / "a.json"; b = tmp_path / "b.json"
    a.write_text(json.dumps(before)); b.write_text(json.dumps(after))
    diffs = compare_fingerprints(str(a), str(b))
    assert any("order" in d.lower() for d in diffs)


def test_membership_change_is_reported(tmp_path):
    before = {"collections": {"Top 250": {"count": 3, "keys": [1, 2, 3], "order_hash": "abc"}}}
    after = {"collections": {"Top 250": {"count": 3, "keys": [1, 2, 4], "order_hash": "abc"}}}
    ...
    assert any("4" in d for d in diffs)
```

- [ ] **Step 2: Run and confirm they fail**

Run: `./.venv/bin/python -m pytest tests/characterization/ -v`
Expected: FAIL — `fingerprint.py` does not exist.

- [ ] **Step 3: Implement `compare_fingerprints`**

Report, per collection: items added, items removed, count change, and order change (compare `order_hash` only when the key *sets* match, so a membership change is not also reported as an order change). Return human-readable strings naming the collection and the specific rating keys — a diff a person can act on, not a boolean.

- [ ] **Step 4: Run the tests**

Run: `./.venv/bin/python -m pytest tests/characterization/ -v`
Expected: PASS

- [ ] **Step 5: Implement `fingerprint_run`**

Record for every collection the builder resolves: `count`, the ordered list of `ratingKey`, and `order_hash` (a stable hash of that ordered list). Capture at the point `found_items` is final — after all `filter_and_save_items` calls and filtering, before `add_to_collection` mutates anything.

**It must not write to Plex.** Use the existing run flags to reach collection resolution without applying changes, and assert in the harness that no upload/edit path was reached. If no such flag combination exists, add the capture behind an environment variable read at the same place `--timings` is read (`kometa.py:279`), and say so in the README — do not invent a new CLI flag in this task.

- [ ] **Step 6: Write the README**

`tests/characterization/README.md` must state: this needs a real Plex server and config; it is not run by CI; how to capture a before fingerprint, make a change, capture an after, and compare; and that a clean comparison is the **precondition** for merging any structural change to `builder.py`.

- [ ] **Step 7: Capture a real baseline**

Run the harness against a real library and commit the resulting fingerprint to `tests/characterization/baselines/` with the date and the commit it was captured at. Note in the README that a baseline is only valid for the library it was captured from.

- [ ] **Step 8: Prove the harness catches a real regression**

Deliberately reintroduce a defect — e.g. change the de-duplication from Task 1 to compare `item.title` instead of `ratingKey`, so two same-titled items collapse. Re-run, confirm the comparison reports the membership change, then revert. A harness that has never failed is not yet a safety net.

- [ ] **Step 9: Run the full suite and commit**

```bash
git add tests/characterization/ CHANGELOG.md
git commit -m "test: add collection membership characterization harness"
```

---

## Deliberately not in this plan

**Decomposing `CollectionBuilder.__init__`.** It is **1,062 lines** containing **44 attribute-validation branches**, and it is the reason `builder.py` is 296 KB. Extracting those into a registry of per-attribute validators would make each independently testable and make adding a data source a local change instead of an edit to a thousand-line method.

It is not here for two reasons:

1. **It is maintainability work, not performance work.** It will not make a run faster. Funding it expecting speed is how projects spend a year restructuring and land at the same runtime.
2. **It is unsafe until Task 2 exists.** Task 2 is the precondition, not a nice-to-have.

Same reasoning applies to splitting `_imdb` (338 lines), `_mal` (290), and `_mojo` (245) into per-source modules — natural boundaries, real benefit, but gated on the same net.

When those are taken on, they should be their own plan, sequenced after a green characterization run, and split so each source module moves in its own reviewable task.
