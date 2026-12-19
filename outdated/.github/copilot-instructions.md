# Copilot instructions (cdrdao-processor)

## Commands

### Setup (recommended: uv)
- Python: `pyproject.toml` requires **Python >= 3.14**.
- Install deps (uses `pyproject.toml` + `uv.lock`):
  - `uv sync --frozen`
- Run any script:
  - `uv run python <script>.py [args]`

### Manual smoke checks (no automated test or lint suite is configured in this repo)
- Parse all sample TOCs under `tocs\`:
  - `uv run python toc_parser.py`
- Parse a single TOC end-to-end against MINC (requires `.env` + login):
  - `uv run python product_number_detector.py --toc .\tocs\EPCE-7845.toc`
- Fix `FILE "...bin"` lines in TOCs (dry-run first):
  - `uv run python fix_toc_filenames.py .\tocs --dry-run`

### Playwright (used by MINC login)
- First-time browser install (when Playwright errors about missing browsers):
  - `uv run playwright install chromium`

## High-level architecture

This repository is a collection of small, script-style modules (no package/CLI entrypoint yet). The main workflows are:

### 1) CDRDAO TOC parsing
- `toc_parser.py` parses cdrdao-generated `.toc` (CD-DA only).
- Core domain types:
  - `MSF` (minutes/seconds/frames; 75 fps)
  - `Track` (file offset/length, optional ISRC, optional pregap from `START`)
  - `TOC` (catalog/MCN + ordered tracks)

### 2) MINC scraping (ISRC → metadata)
- `minc_parser.py`:
  - Loads credentials from `.env` (`MINC_EMAIL`, `MINC_PASSWORD`).
  - Uses Playwright to log in to `minc.or.jp` and persists cookies to `minc_cookies.txt`.
  - Uses `aiohttp` + `BeautifulSoup` to perform searches and parse HTML into dataclasses (`MincSongSearchResult`, `MincAlbumTrack`, etc.).
- `product_number_detector.py` wires `toc_parser.parse_toc()` + `minc_parser.search_with_isrc()` to process a single `.toc`.

### 3) Physical CD matching (ISRCs → Disc Number)
- `isrc_disc_matcher.py`:
  - Reads ISRCs from an inserted audio CD via `python-discid`.
  - Resolves track titles best-effort via `yt-dlp` (Python API; `ytsearch1:<ISRC>`).
  - Matches ordered titles against `merged_release_registry.xlsx` using a heuristic score.
  - Interactively prompts when multiple candidates remain.

### 4) Registry generation (web scrape → SQLite/registry)
- `upfront_release_parser.py` / `upfront_release_sqlite.py` scrape release pages (Hello! Project + Up-Front Works), build `Release/Package/Disc/Track` dataclasses, then merge and persist the resulting registry (SQLite output in `upfront_release_sqlite.py`).

## Key conventions / repo-specific gotchas

- **Windows + discid DLL**: scripts that use `discid` prepend `discid_dll\` onto `PATH` before `import discid` (see `discid_test.py`, `isrc_disc_matcher.py`). Keep that pattern if adding new discid-based scripts.
- **TOC parsing rules**: `toc_parser.py` ignores cdrdao boilerplate lines (e.g., `NO COPY`, `TWO_CHANNEL_AUDIO`) and treats `START` as pregap.
- **Title normalization for matching**: `isrc_disc_matcher._norm_title()` uses Unicode NFKC + `casefold()` and removes whitespace/punctuation/symbol categories via `unicodedata.category`.
- **Registry expectations**: `isrc_disc_matcher` expects Excel columns `Disc Number`, `Track Order`, `Track Title` (and optionally `Release Title`, `Artist`, `Release Date` for display).
- **Generated/local state**:
  - `.env` is local-only (use `.env.example` as a template).
  - `minc_cookies.txt` and `user_data_dir\` are runtime artifacts for MINC/Playwright.

