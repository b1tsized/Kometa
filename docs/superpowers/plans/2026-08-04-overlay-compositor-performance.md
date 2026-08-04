# Overlay Compositor Performance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the per-item overlay compose loop allocate 37x less memory, run measurably faster, and stop routing every generated poster through a single shared temp file — without changing a single output pixel.

**Architecture:** `Overlay.get_backdrop()` currently allocates an RGBA image the size of the entire poster in order to draw a badge that occupies a fraction of it, then pastes that full canvas at `(0,0)`. Changing it to allocate only the badge's bounding box and paste at an offset is provably pixel-identical (verified below) because `Image.paste` performs the same alpha blend and clips identically at canvas edges. Separately, each composed poster is written to a fixed path `overlay_folder/temp.<ext>` and re-read for upload; moving that to an in-memory buffer removes two disk operations per item and removes a shared-mutable-file hazard that would corrupt output under any future concurrency.

**Tech Stack:** Python 3.13, Pillow 12.3.0, pytest. No new dependencies.

## Global Constraints

- **Output must be pixel-identical.** Verified empirically before writing this plan: right-sizing produced **0 differing pixels of 1,500,000** for a shape-only badge, **0** with text, and **0** for a badge deliberately overflowing the canvas edge. Any task that cannot preserve this must stop and report rather than ship a visual difference.
- **No new dependencies.** `pyvips` is deliberately out of scope: it requires the `libvips` system library, and `Dockerfile.base` currently installs only `libjpeg62-turbo-dev`/`zlib1g-dev`. Adding a system package is a separate decision with its own packaging risk.
- **No threading, asyncio, or multiprocessing.** `modules/timings.py` documents single-threadedness as load-bearing ("no locks"). This plan makes concurrency *possible* later by removing the shared temp file; it does not introduce it.
- **Style:** `black .` and `isort .` read `pyproject.toml`. flake8 does NOT — its only config is `.pre-commit-config.yaml:18`. Lint with `flake8 --max-line-length=256 --extend-ignore=E203,W503,E501` over `modules/ tests/`.
- **Changelog:** each task adds a `CHANGELOG.md` entry under `## [Unreleased]` → `### Performance` (or `### Fixed` for Task 3), one to two sentences, user-facing, per `CONTRIBUTING.md:88-98`.
- **Baseline:** branch `perf/imdb-interface-memory` at `9288c69b`, full suite **1075 passing**. Run `./.venv/bin/python -m pytest`.

## File Structure

- `modules/overlay.py` — `Overlay.get_backdrop()` changes its return contract from a full-canvas image to `(image, paste_position, addon_box)`. This is the only file where the allocation decision lives.
- `modules/overlays.py` — the four call sites that consume `get_backdrop()`/`get_coordinates()` (lines 381, 419, 425, 428) adapt to the new contract; the save/upload step moves to an in-memory buffer.
- `modules/plex.py` — `upload_poster()` gains the ability to accept a file-like object in addition to a path.
- `tests/test_overlay.py`, `tests/test_overlays.py`, `tests/test_plex.py` — new tests.

---

### Task 1: Right-size the backdrop allocation

**Files:**
- Modify: `modules/overlay.py:422-490` (`get_backdrop`)
- Modify: `modules/overlays.py:381,419,425` (three `get_backdrop` call sites)
- Test: `tests/test_overlay.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `Overlay.get_backdrop(canvas_box, box=None, text=None, new_cords=None) -> tuple[Image.Image | None, tuple[int, int], tuple[int, int] | None]` — returns `(overlay_image, paste_at, addon_box)` where `overlay_image` is sized to its own content (not the canvas), `paste_at` is the `(x, y)` position the caller must paste it at, and `addon_box` keeps its current meaning. Task 2 relies on this signature.

- [ ] **Step 1: Write the failing pixel-identity test**

```python
# tests/test_overlay.py
from PIL import Image, ImageDraw


def _poster():
    p = Image.new("RGB", (1000, 1500), (18, 22, 28))
    d = ImageDraw.Draw(p)
    for i in range(0, 1500, 37):
        d.line([(0, i), (1000, i)], fill=(40 + i % 60, 30, 70), width=3)
    return p


def _diff(a, b):
    return sum(1 for pa, pb in zip(a.get_flattened_data(), b.get_flattened_data()) if pa != pb)


def test_right_sized_backdrop_is_pixel_identical(make_text_overlay):
    """Right-sizing must not change a single pixel, including at the canvas edge."""
    overlay = make_text_overlay(back_color=(0, 0, 0, 190), back_radius=20)
    canvas = (1000, 1500)

    expected = _poster()
    full = Image.new("RGBA", canvas, (255, 255, 255, 0))
    ImageDraw.Draw(full).rounded_rectangle((50, 1300, 410, 1410), fill=(0, 0, 0, 190), radius=20)
    expected.paste(full, (0, 0), full)

    actual = _poster()
    img, paste_at, _ = overlay.get_backdrop(canvas, box=(360, 110), new_cords=(50, 1300))
    actual.paste(img, paste_at, img)

    assert img.size != canvas, "backdrop must not allocate the whole canvas"
    assert _diff(expected, actual) == 0
```

- [ ] **Step 2: Run it and confirm it fails**

Run: `./.venv/bin/python -m pytest tests/test_overlay.py::test_right_sized_backdrop_is_pixel_identical -v`
Expected: FAIL — `get_backdrop` currently returns a 2-tuple and a canvas-sized image, so the unpack raises `ValueError` or the size assertion fails.

- [ ] **Step 3: Change `get_backdrop` to allocate its own bounding box**

In `modules/overlay.py:445`, replace `overlay_image = Image.new("RGBA", canvas_box, (255, 255, 255, 0))` with an allocation sized to the drawn region, and translate every drawing coordinate from canvas-absolute to box-local by subtracting the box origin. Return the origin as `paste_at` so the caller can position it. All existing coordinate math (`back_padding`, `back_align`, `addon_position`) stays — only the frame of reference shifts.

- [ ] **Step 4: Run the test and confirm it passes**

Run: `./.venv/bin/python -m pytest tests/test_overlay.py -v`
Expected: PASS

- [ ] **Step 5: Update the three call sites**

`modules/overlays.py:381`, `:419`, `:425` currently do `new_poster.paste(overlay_image, (0, 0), overlay_image)`. Change each to paste at the returned `paste_at`.

- [ ] **Step 6: Add the overflow and text cases**

```python
def test_backdrop_clips_identically_when_overflowing_canvas(make_text_overlay):
    """A badge positioned past the edge must clip exactly as the full-canvas version did."""
    # position at (900, 1460) on a 1000x1500 canvas so it overflows right and bottom
```

```python
def test_backdrop_with_text_is_pixel_identical(make_text_overlay):
    """Text drawn at box-local coordinates must land in the same absolute position."""
```

- [ ] **Step 7: Run the full suite**

Run: `./.venv/bin/python -m pytest`
Expected: 1075+ passing.

- [ ] **Step 8: Commit**

```bash
git add modules/overlay.py modules/overlays.py tests/test_overlay.py CHANGELOG.md
git commit -m "perf: right-size overlay backdrop allocation"
```

---

### Task 2: Close composite intermediates explicitly

**Files:**
- Modify: `modules/overlays.py:381-430` (the per-overlay compose block)
- Test: `tests/test_overlays.py`

**Interfaces:**
- Consumes: `get_backdrop()`'s 3-tuple return from Task 1.
- Produces: no new interface.

Measured: 200 canvas-sized RGBA images held **1141 MB**; after `close()` on each, **361 MB**. `close()` releases the decoded buffer immediately instead of waiting for garbage collection. Task 1 shrinks each buffer 37x; this ensures they are released promptly rather than accumulating within one item's compose.

- [ ] **Step 1: Write the failing test**

```python
def test_compose_closes_backdrop_intermediates(monkeypatch):
    """Each backdrop image must be closed after it is pasted, not left to GC."""
    closed = []
    real_new = Image.new

    def tracking_new(mode, size, *a, **k):
        img = real_new(mode, size, *a, **k)
        original_close = img.close
        img.close = lambda: (closed.append(size), original_close())[1]
        return img

    monkeypatch.setattr(Image, "new", tracking_new)
    # run one compose iteration with two overlays
    # assert len(closed) >= 2
```

- [ ] **Step 2: Run it and confirm it fails**

Run: `./.venv/bin/python -m pytest tests/test_overlays.py::test_compose_closes_backdrop_intermediates -v`
Expected: FAIL — `closed` is empty; nothing calls `close()`.

- [ ] **Step 3: Close each backdrop after pasting**

After each `new_poster.paste(overlay_image, paste_at, overlay_image)` in `modules/overlays.py`, call `overlay_image.close()`. Do **not** close `current_overlay.image` — that is the cached, reused overlay asset owned by `properties` and closed once at `overlays.py:457` after the whole loop.

- [ ] **Step 4: Run tests**

Run: `./.venv/bin/python -m pytest tests/test_overlays.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add modules/overlays.py tests/test_overlays.py CHANGELOG.md
git commit -m "perf: release overlay composite intermediates promptly"
```

---

### Task 3: Remove the shared temp file from the upload path

**Files:**
- Modify: `modules/overlays.py:431-439`
- Modify: `modules/plex.py` (`upload_poster`)
- Test: `tests/test_overlays.py`, `tests/test_plex.py`

**Interfaces:**
- Consumes: nothing from Tasks 1-2.
- Produces: `Plex.upload_poster(item, image, url=False)` accepts `image` as a path (unchanged), or as a file-like object positioned at 0.

Every composed poster is currently written to `os.path.join(self.library.overlay_folder, f"temp.{ext}")` — a **fixed filename shared by every item** — then re-read for upload. Two problems:

1. Two disk operations per item, ~110,000 across a 55k-item run.
2. The shared name is a correctness hazard the moment anything runs concurrently: every worker would write the same path and posters would be cross-assigned. This must be fixed **before** any parallelism work, and it is easy to mistake for a mere performance nit.

- [ ] **Step 1: Write the failing test**

```python
def test_compose_uploads_without_writing_a_shared_temp_file(tmp_path, monkeypatch):
    """The composed poster must reach upload_poster as a buffer, leaving no temp.* behind."""
    # run one compose iteration with overlay_folder=tmp_path
    assert not list(tmp_path.glob("temp.*")), "compose must not write a shared temp file"
```

- [ ] **Step 2: Run it and confirm it fails**

Run: `./.venv/bin/python -m pytest tests/test_overlays.py::test_compose_uploads_without_writing_a_shared_temp_file -v`
Expected: FAIL — `temp.jpg` is present in `tmp_path`.

- [ ] **Step 3: Teach `upload_poster` to accept a buffer**

```python
def upload_poster(self, item, image, url=False):
    if url:
        item.uploadPoster(url=image)
    elif hasattr(image, "read"):
        item.uploadPoster(filepath=None, data=image.read())
    else:
        item.uploadPoster(filepath=image)
```

Check plexapi's `uploadPoster` signature in `.venv/lib/python3.13/site-packages/plexapi/mixins.py` before writing this — confirm whether it accepts raw bytes, and if it does not, read the bytes and post them via the same path `upload_theme` uses (`modules/plex.py:980-985` posts `open(filepath,"rb").read()`).

- [ ] **Step 4: Save to a buffer instead of a path**

```python
buffer = io.BytesIO()
if self.library.overlay_artwork_quality and self.library.overlay_artwork_filetype in ["jpg", "webp_lossy"]:
    new_poster.save(buffer, format=pil_format, exif=exif_tags, quality=self.library.overlay_artwork_quality)
elif self.library.overlay_artwork_filetype == "webp_lossless":
    new_poster.save(buffer, format=pil_format, exif=exif_tags, lossless=True)
else:
    new_poster.save(buffer, format=pil_format, exif=exif_tags)
buffer.seek(0)
```

`Image.save` infers format from a filename extension but **not** from a buffer, so `format=` is now required. Map `overlay_artwork_filetype` (`jpg`, `png`, `webp_lossy`, `webp_lossless`) to Pillow format names (`JPEG`, `PNG`, `WEBP`) explicitly — do not pass the extension through.

- [ ] **Step 5: Run tests**

Run: `./.venv/bin/python -m pytest tests/test_overlays.py tests/test_plex.py -v`
Expected: PASS

- [ ] **Step 6: Verify a real composed poster still round-trips**

Write one composed image through the new path to a real file and reopen it with Pillow; assert the format and dimensions match what the old path produced, and that EXIF tag `0x04BC` is still `"overlay"` (the marker `overlays.py:236` sets and later runs rely on).

- [ ] **Step 7: Run the full suite and commit**

```bash
git add modules/overlays.py modules/plex.py tests/ CHANGELOG.md
git commit -m "fix: compose overlays in memory instead of a shared temp file"
```

---

## Verification

After all three tasks, re-run the measurement that motivated this plan and record the result in the PR description:

```bash
./.venv/bin/python /path/to/scratchpad/verify_rightsize.py
```

Expected: 0 differing pixels across all three comparisons; per-badge allocation 0.153 MB rather than 5.72 MB.

## Out of scope

- **Parallelism.** Gated on a `--timings` run against a real library to establish whether the overlay phase is I/O- or CPU-bound. Task 3 removes the blocker; it does not add threads.
- **`pyvips`.** Potentially a large win, but needs `libvips` in `Dockerfile.base`. Benchmark first, decide separately.
- **`Image.draft()`** for faster JPEG decode. Only applies to the source poster load and changes decode quality; measure before adopting.
