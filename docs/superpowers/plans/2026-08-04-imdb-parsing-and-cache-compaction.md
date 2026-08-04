# Plan: Phase 5 — Correct IMDb parsing, compact the cache, stop re-downloading

## Context

Phases 1-4 (branch `perf/imdb-interface-memory`, 18 commits, 1075 tests) took Kometa's
IMDb data path from 7.15 GB peak RSS to 0.07 GB, released Plex item caches per library,
and removed tens of thousands of redundant HTTP round-trips.

Phase 5 addresses what that work exposed rather than fixed:

1. **The TSV header row is parsed as data.** `modules/imdb.py` reads every line of the
   IMDb datasets as a record, including line 1 (the column names). The result is three
   junk entries — `ratings["tconst"] = "averageRating"`, `genres["tconst"] = ["genres"]`,
   and a nested equivalent in `episode_ratings`. Harmless only by accident: no real IMDb
   id matches `^tt\d+$` for the string `tconst`, so nothing ever reads them.

2. **Columns are addressed positionally, never by name.** `line[0]`, `line[1]`,
   `line[-1]`, and a 4-way unpack. `line[-1]` for genres means "whatever column happens
   to be last". IMDb has added columns to these datasets before. If they append one to
   `title.basics`, Kometa silently writes the new column's values to Plex as genres —
   no error, no log line. `line[1]` for `averageRating` has the same exposure on a
   reorder. Only the episode path fails loudly, and only because a 4-way unpack happens
   to break on a column-count change.

3. **The cache is larger than the file it caches.** `imdb_bulk_genres` is 314 MB on disk
   for a 215 MB source, because it stores `tt0133093` as TEXT and `"Action,Sci-Fi"` as
   TEXT across 12.1M rows.

4. **Every refresh re-downloads unconditionally.** Freshness is a date comparison
   (`loaded_at`, 1-day default). IMDb's CDN supports conditional requests, so a run can
   skip the transfer entirely when nothing changed.

Fixing (2) properly subsumes (1) — parsing the header as a header consumes it, so the
junk entries disappear as a side effect rather than as a deliberate deletion — and
unlocks (3), because `int("onst")` is what blocks INTEGER ids today.

## Measurements this plan is built on

All taken against the live datasets on 2026-08-04, not estimated.

| Fact | Value |
|---|---|
| `title.basics` rows (genres not `\N`) | 12,148,952 |
| Current `imdb_bulk_genres` on disk | 314.1 MB |
| TEXT id + INTEGER genre bitmask | 211.1 MB (−33%) |
| INTEGER id + INTEGER genre bitmask | 141.8 MB (−55%) |
| Distinct genre values across all rows | 29 (fits a 32-bit mask) |
| `int(tconst[2:])` collisions across all 3 datasets | **0** across 34,007,694 id values |
| Max integer id | 43,735,283 |
| `If-None-Match` / `If-Modified-Since` on datasets.imdbws.com | **304, 0 bytes** |

## Global Constraints (Phase 5)

**P5-1. Integer ids are collision-free — verified, not assumed.** 0 collisions across
34,007,694 id values in `title.ratings`, `title.basics`, and `title.episode`
(both `tconst` and `parentTconst`). Max value 43,735,283, trivially inside SQLite's
signed 64-bit INTEGER. Re-verify if this is ever extended to another IMDb dataset.

**P5-2. `int → tconst` is LOSSY. Never reconstruct an id from a stored integer.**
Zero-padding is not fixed-width — both 7-digit (`tt0000001`) and 8-digit (`tt10001002`)
forms exist, and `int()` discards leading zeros. Every query method must return results
keyed by **the caller's own id strings**, which it already has. Any code that rebuilds
a tconst from an integer is a defect regardless of whether a test catches it.

**P5-3. Two `title.episode` rows carry `parentTconst = \N`.** Real episodes with no
parent show. They are stored today as TEXT and never queried. An INTEGER `parent_id`
column must handle them — store NULL and let the join drop them, or filter at population.
Do not let the population raise.

**P5-4. 21% of `title.episode` rows carry `\N` for season and episode**
(2,047,549 of 9,808,098). Those columns must stay TEXT, or become NULLable INTEGER with
the join adjusted. Do not assume they are numeric.

**P5-5. Header parsing must fail loudly, not silently.** If an expected column name is
absent from the header, raise a clear, contextual error naming the dataset and the
missing column. Silently falling back to positional indexing would reinstate exactly the
fragility this phase exists to remove.

**P5-6. Output identity is no longer the acceptance gate for the affected lookups —
it is explicitly being changed.** Phase 1's digests (`275454c6c1e170a2` /
`f346f08f6f7ecca6`) were captured with the junk entries present and will no longer match.
That is intended. The new gate is: for every id matching `^tt\d+$`, the value returned by
`get_rating` / `get_genres` / `get_episode_rating` is unchanged; and the only keys that
disappear are `tconst` / `parentTconst`. Prove that, do not assert it.

**P5-7. Style and process.** `black .` and `isort .` read `pyproject.toml`. flake8 does
NOT — its only config is `.pre-commit-config.yaml:18`, so lint with
`flake8 --max-line-length=256 --extend-ignore=E203,W503,E501` over `modules/ tests/`.
Each task adds a `CHANGELOG.md` entry under `## [Unreleased]`, in `### Fixed`,
`### Performance`, or `### Added` as appropriate per `CONTRIBUTING.md:88-98`, one to two
sentences, user-facing.

**P5-8. No threading, asyncio, or multiprocessing.** `modules/timings.py` documents
single-threadedness as load-bearing ("no locks"). Parallelism is out of scope for this
phase and is gated on a `--timings` run that has not happened yet.

---

## Task 1: Parse the IMDb TSV header as a header

**Files:** `modules/imdb.py`, `tests/test_imdb.py`

Replace positional column access with name-based access derived from row 1.

- In `_interface_rows`, consume the header via `next(reader)` and expose a mapping of
  column name → index to callers, alongside the reader and the existing progress callable.
- `_interface("ratings")` uses the `tconst` and `averageRating` indices, not `line[0]`/`line[1]`.
- `_interface("basics")` uses the `tconst` and `genres` indices, not `line[0]`/`line[-1]`.
- `episode_ratings` and `_populate_episode_bulk` use `tconst`, `parentTconst`,
  `seasonNumber`, `episodeNumber` indices rather than a positional 4-way unpack.
- Missing expected column → raise `Failed` naming the dataset and column (P5-5).

The three junk entries disappear because the header is now consumed rather than stored.
That is the point, not a side quest — say so in the CHANGELOG.

### Acceptance criteria
- `"tconst"` is absent from `ratings` and `genres`; the `parentTconst` nested entry is
  absent from `episode_ratings`.
- For a fixture whose columns are **reordered**, values are still read correctly — this
  is the regression the task exists to prevent, and it must fail without the fix.
- For a fixture with an **appended** column, `genres` still reads the genres column.
- A fixture missing an expected column raises a clear error rather than silently
  mis-parsing.
- Row counts drop by exactly 1 per dataset versus the current implementation.
- Full suite green; several existing tests assert the junk entries are present and must
  be updated — update them, do not delete them, and keep the rationale in their docstrings.

---

## Task 2: Compact the bulk cache schema

**Files:** `modules/cache.py`, `modules/imdb.py`, `tests/test_cache.py`, `tests/test_imdb.py`

Depends on Task 1 (INTEGER ids are impossible while the header row is stored).

- `imdb_bulk_ratings.imdb_id` and `imdb_bulk_genres.imdb_id` become `INTEGER PRIMARY KEY`,
  populated as `int(tconst[2:])`.
- `imdb_bulk_genres.genres` becomes an `INTEGER` bitmask over the 29 distinct genre values.
  Keep the name → bit mapping as a module-level constant in `cache.py`, ordered so the
  mapping is stable across releases; decode on read.
- `imdb_bulk_episodes.parent_id` becomes INTEGER, storing NULL for the two `\N` rows (P5-3).
- `season` and `episode` stay TEXT (P5-4). Do not convert them in this task.
- Query methods keep their existing signatures and continue to return dicts keyed by the
  **caller's id strings** (P5-2). Convert on the way in, key off the input on the way out.

### Acceptance criteria
- `imdb_bulk_genres` on disk ≤ 160 MB after VACUUM, against the real `title.basics`
  (measured 141.8 MB; the allowance is for schema overhead).
- For a sample of ≥ 1,000 real ids spanning both 7- and 8-digit forms, `get_genres` and
  `get_rating` return values identical to the pre-change implementation.
- A test asserts that no query method reconstructs a tconst from an integer — e.g. that
  a caller-supplied id string appears verbatim as the returned dict key.
- Population of all three datasets still streams; peak Python RSS stays under 200 MB.
- Existing schema-migration behaviour holds: an existing user's cache DB upgrades cleanly.
  Reuse the `upgrade_gate.py` approach — build a DB with the previous schema, open with
  the new code, assert no error and no data loss.

---

## Task 3: Conditional requests — stop re-downloading unchanged datasets

**Files:** `modules/imdb.py`, `modules/cache.py`, `modules/request.py`, tests

IMDb publishes full daily dumps, not deltas, but its CDN honours conditional requests.
Verified against all three datasets: `If-None-Match` and `If-Modified-Since` both return
**304 with 0 bytes**.

- Extend `imdb_bulk_state` with `etag` and `last_modified` columns.
- `get_stream` (or a sibling) gains the ability to send `If-None-Match` and to report a
  304 to its caller without writing a file.
- `_ensure_bulk_fresh` sends the stored validator. On 304: skip the download **and** the
  repopulation, and refresh `loaded_at` so the time-based window restarts.
- On 200: download, repopulate, store the new `etag`/`last_modified`.
- Keep the existing time-based expiry as the outer gate — the conditional request is what
  happens *when* the timer says to check, not a replacement for it. A missing or malformed
  validator must degrade to the current unconditional behaviour.

### Acceptance criteria
- With a stored validator matching the server, a refresh issues one request, transfers
  0 bytes, and performs no repopulation — asserted on both request count and a
  populate-was-not-called check.
- With a changed validator, the full download and repopulation run.
- No validator stored (first run, or upgrade from a cache without the columns) behaves
  exactly as today.
- A 304 refreshes `loaded_at`, so a subsequent run inside the window does not re-check.
- Tests must not reach the network — stub at the same seam the existing IMDb tests use.

---

## Task 4: Make the bulk cache configurable

**Files:** `modules/config.py`, `modules/imdb.py`, `config/config.yml.template`,
`json-schema/config-schema.json`, `docs/`, tests

Three independent knobs, all under `settings:`. Follow how `cache`/`cache_expiration`
are declared and validated; do not invent a new pattern.

- `imdb_bulk_cache: true|false` (default `true`) — when false, use the Phase 1 in-memory
  path, which already exists and is tested as the `cache: false` fallback.
- `imdb_interface_expiration: <int days>` (default 1) — wire the parameter that
  `IMDb.__init__` already accepts and that `config.py` currently never passes.
- `imdb_bulk_scope: full|library` (default `full`) — `library` stores only ids present in
  the configured libraries' `imdb_map`, for disk-constrained deployments. Document the
  trade plainly: a newly-added Plex item will not be in a `library`-scoped cache and needs
  the dataset re-fetched.

Schema: add all three to `config-schema.json`. Note both `plex-server` and
`plex-server-lib` carry `additionalProperties: false` — the settings block may too, so
check before assuming, and follow how `db_cache` expresses a blank/null alternative
(`oneOf`, not `anyOf`).

Docs: extend the existing "Disk Space" admonition in `docs/config/settings.md` with the
post-compaction figure and what `imdb_bulk_scope` changes.

### Acceptance criteria
- Each setting's default reproduces current behaviour exactly.
- `imdb_bulk_cache: false` produces the same lookup results as `true`, via the in-memory path.
- `imdb_bulk_scope: library` yields a cache DB an order of magnitude smaller, and a lookup
  for an id outside the library returns the same "not found" result the full scope would.
- Invalid values produce a clear config error, isolated to the affected library where the
  surrounding code isolates it.
- `--validate-file` accepts a config using all three, including blank values.

---

## Sequencing

Task 1 → Task 2 (hard dependency). Tasks 3 and 4 are independent of both and of each other.

Suggested order: **1, 3, 2, 4** — Task 3 is the largest real-world win (a warm run stops
transferring 275 MB) and does not depend on the schema work, so landing it early means
the benefit arrives even if Task 2 needs iteration.

## Expected end state

| | Now | After Phase 5 |
|---|---|---|
| `imdb_bulk_genres` on disk | 314 MB | ~142 MB |
| Total IMDb cache | ~412 MB | ~200 MB |
| Warm-run transfer | 275 MB every refresh | 0 bytes when unchanged |
| Column-order change in an IMDb dataset | silent wrong genres written to Plex | clear error |
| Junk entries in the lookup tables | 3 | 0 |
| Cache controllable from config | no | on/off, expiry, scope |

## Out of scope

- **Parallelism.** Gated on a `--timings` run against the real library to establish
  whether the overlay phase is I/O- or CPU-bound. Those want opposite fixes.
- **Overlay canvas right-sizing** (`overlay.py:445` allocates 5.72 MB to draw a 0.15 MB
  badge; measured 21× faster when right-sized). Real and worth doing, but it is an
  overlay-pipeline change, not an IMDb/cache change, and belongs with the parallelism work.
- **`season`/`episode` as INTEGER** (P5-4). Possible with NULLs, but the join changes and
  the win is small next to the genres bitmask.
