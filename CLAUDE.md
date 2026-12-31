# CLAUDE.md

## Project Overview

Automated GitHub repository discovery tool. Fetches and categorizes open-source repos by **platform** (android, windows, macos, linux) and **category** (trending, new-releases, most-popular), then commits the results as cached JSON. Runs daily via GitHub Actions.

## Architecture

```
scripts/
  fetch_all_categories.py   — Main fetcher (async Python, aiohttp)
  fetch_gitlab_apps.py      — Looks up the apps in gitlab-apps.txt (stdlib + the installer rules above)
  validate_releases.py      — Release date validator (sync, requests)
  requirements.txt          — Python deps: requests, aiohttp
gitlab-apps.txt             — Hand-kept list of GitLab apps, one project path per line
cached-data/
  gitlab/{platform}.json
  trending/{platform}.json
  new-releases/{platform}.json
  most-popular/{platform}.json
.github/workflows/
  fetch_all_categories_workflow.yml — Daily cron (2am UTC) + manual dispatch
  gitlab_apps.yml           — Daily cron (05:40 UTC), on list changes, and a check on PRs
```

## How It Works

1. `fetch_all_categories.py` reads 3 per-category tokens (`GH_TOKEN_TRENDING`, `GH_TOKEN_NEW_RELEASES`, `GH_TOKEN_MOST_POPULAR`), falling back to `GITHUB_TOKEN`
2. Each category gets its own `GitHubClient` with a dedicated token
3. If tokens are shared (same underlying user), the budget is split evenly across categories
4. For each category × platform (12 combos), checks if cached JSON is fresh (<23h)
5. If stale, queries GitHub Search API with platform-specific topics/languages/keywords
6. Filters repos that have **real releases with platform installers** — only dedicated installer formats count, plus ZIP and MSIX files the backend has checked for Windows (see Platform Detection)
7. Repos with NSFW/inappropriate topics or descriptions are excluded via `BLOCKED_TOPICS`
8. Verifies ALL candidates — no artificial caps. Stops gracefully when per-platform budget is exhausted or rate limit drops below `RATE_LIMIT_FLOOR` (50)
9. Never saves 0-repo results; never overwrites good cached data with poor results
10. Saves results to `cached-data/{category}/{platform}.json`
11. GitHub Actions commits and pushes changes

### Token Strategy
- 3 GitHub Classic PATs (scope: `public_repo`), each from a **separate GitHub account**
- GitHub rate limits are per-user (not per-token), so 3 accounts = 3 independent 5,000 req/hr pools = 15,000 total
- Stored as GitHub Actions repository secrets: `GH_TOKEN_TRENDING`, `GH_TOKEN_NEW_RELEASES`, `GH_TOKEN_MOST_POPULAR`
- Backward compatible: falls back to single `GITHUB_TOKEN` if per-category tokens aren't set
- If shared tokens detected, budget is automatically split evenly across categories

### Rate Limit Management

**Two independent rate limits at play:**

| Limit | Pool | Scope |
|---|---|---|
| Core API | 5,000/hr per user | Release checks, rate_limit endpoint |
| Search API | 30/min per user | `search/repositories` queries |

**Core API budget system:**
- `main()` detects shared tokens and caps each category to its fair share
- `process_category()` divides the category's budget evenly across 4 platforms
- Budget recalculates after each platform — unused budget carries forward
- `verify_installers()` stops when per-platform budget is exhausted (not just global floor)

**Search API throttling:**
- Sliding window rate limiter (`_acquire_search_slot()`) tracks timestamps of all search API calls
- Automatically pauses when approaching 28 calls per 60-second window (GitHub allows 30, 2 left as buffer)
- Pacing is per-call — no blunt inter-platform pauses needed; search calls are spaced automatically
- `_update_rate_info()` ignores search API headers to prevent core rate tracking pollution

**Safety caps:**
- `_wait_for_rate_limit()` never sleeps more than 60s (prevents workflow timeout)
- Minimum budget of 100 requests per platform regardless of remaining
- Workflow timeout: 45 minutes

### Categories
- **trending**: High star velocity + recent activity. Sorted by trending score (platform score + velocity × 10)
- **new-releases**: Repos with stable releases in last 14 days. Sorted by release date
- **most-popular**: Repos with 5,000+ stars. Sorted by star count

### Platform Detection

Each platform has: topics, installer file extensions, scoring keywords (high/medium/low), primary/secondary languages, and frameworks. See `PLATFORMS` dict.

**Installer detection** — only client-installable file extensions count (generic archives like `.zip`/`.tar.gz` don't count here; Windows ZIPs are handled below). These sets MUST stay byte-for-byte equivalent to the client's `core.domain.utils.AssetPlatform` + `isAssetInstallable`, else `has_installers_*` advertises what the client refuses to install:
- Android: `.apk` **passing `is_android_apk`** — `.apk` is overloaded (nfpm/goreleaser emit Alpine Linux packages with it); a name-token discriminator (`linux`/`amd64`/`386` ⇒ NOT Android) is required. `.aab` is a Play Store bundle, not user-installable — excluded.
- Windows: `.msi`, `.exe` (`.msix` and `.zip` never set the flag; see "Windows apps in a ZIP or MSIX")
- macOS: `.dmg`, `.pkg`
- Linux: `.appimage`, `.deb`, `.rpm`, `.pkg.tar.zst` (Alpine `.apk` is NOT in the client's Linux set, so an Alpine-`.apk`-only repo is installable on nothing)

**Across releases, not just the newest** (`platform_availability`) — a platform counts when any stable release ships an installer for it, unless that platform's newest build is more than `STALE_PLATFORM_DAYS` (365) older than the repo's newest stable release. Repos that publish desktop and mobile builds in separate releases (notesnook `v3.4.8` desktop vs `3.4.13-android`, ente `photos-v*` vs `auth-v*`) would otherwise lose a platform every time the other one releases. Each platform's newest build is kept as `{tag, publishedAt}` in `ReleaseInfo.platform_releases`. The `new-releases` age filter uses that platform's own date, so an Android release doesn't put an old Windows build in `new-releases/windows`. Each summary carries all four `hasInstallers*` flags plus `platformReleases`; `db_writer` overwrites the row's flags with them (no OR), so a dropped platform clears, and writes `platform_releases` (JSON text, V22 in the backend) which `meili_sync.py` copies into the Meili doc. Must match the backend's `ingest/PlatformAvailability.kt`; served as `RepoResponse.platformReleases`.

**Windows apps in a ZIP or MSIX** (`PackageChecks`, `windows_package_rank`): a ZIP can hold anything, so a name is never enough. The backend opens each file once and keeps the verdict in `windows_package_checks` (`app`, `cli` or `none`, by asset id). This script never opens files: it loads the known verdicts at the start, queues files without one after each category (again on every run until there is a verdict), and picks the answers up on the next run.
- A repo whose newest Windows build is an `app` counts for Windows. A `cli` gets no place in a Windows list; it is only recorded on repos that are listed for another platform. Repos that ship nothing else reach the catalogue through the backend's live search.
- `windowsPackage` is written only when every file it depends on has a verdict; otherwise `db_writer` leaves `repos.windows_package` as it is.
- Package-only repos go to Postgres, not to the JSON files (`repos_with_installer`): old clients read those, and they can't save a ZIP. The "keep the old file" thresholds count only what goes into the file.
- `windows_package_rank` must match `windowsPackageRank` in the backend's `util/AssetPlatform.kt`.
- Needs the backend's V24 migration. Deploy the backend first.

### Content Filtering

`BLOCKED_TOPICS` set (~40 terms) excludes repos with NSFW/inappropriate content. Checked against both repo topics (set intersection) and description (substring match) during candidate collection, before any API calls are wasted on verification.

### Cache Protection

- Cache files are valid for 23 hours (`CACHE_VALIDITY_HOURS`)
- Stale caches with fewer than the minimum threshold repos are refetched (30 for trending/most-popular, 10 for new-releases)
- **Never saves 0 repos** — if a fetch returns 0, existing cache is preserved
- **Never overwrites good data with poor results** — if fetch returns fewer than threshold but cache has more, cache is kept
- `FORCE_REFRESH` env var bypasses cache loading entirely

### Saving to Postgres

- `save_to_postgres` writes one list (its repos and their ranking) in one transaction, with a savepoint per repo
- `repos.full_name` is unique but rows are keyed by GitHub id, so a recreated or renamed repo can meet its own name under another id. That repo is left out of the ranking and logged with both ids. `db_writer` never deletes or renames the stored row; it calls the backend's `POST /v1/repo/{owner}/{name}/refresh`, which asks GitHub and repairs it
- Any other error rolls the whole list back, and so does a list without a single saved repo. Those lists are printed as `NOT SAVED to Postgres` after each category and at the end of the run

### Fork Inclusion

All search queries include `fork:true` to discover forked repositories with platform installers.

## Key Constants

| Constant | Value | Notes |
|---|---|---|
| `RATE_LIMIT_FLOOR` | 50 | Global minimum — stop verifying below this |
| `CACHE_VALIDITY_HOURS` | 23 | Cache TTL |
| `MAX_CONCURRENT_REQUESTS` | 25 | HTTP concurrency (core API) |
| `MAX_SEARCH_CONCURRENT` | 5 | Search API concurrency |
| `SEARCH_RATE_LIMIT` | 28 | Max search calls per 60s window (GitHub allows 30) |
| `SEARCH_RATE_WINDOW` | 60 | Sliding window in seconds |
| `RELEASE_CHECK_BATCH` | 40 | Repos verified per batch |
| `REQUEST_TIMEOUT` | 20 | Per-request timeout (seconds) |
| `MAX_RETRIES` | 3 | Per-request retry limit |
| `MIN_STARS` (most-popular) | 5000 | Minimum stars |
| `MAX_RELEASE_AGE_DAYS` (new-releases) | 14 | Max release age |

## Commands

```bash
# Run with 3 dedicated tokens (recommended — each from a different GitHub account)
GH_TOKEN_TRENDING=ghp_a GH_TOKEN_NEW_RELEASES=ghp_b GH_TOKEN_MOST_POPULAR=ghp_c python scripts/fetch_all_categories.py

# Run with single fallback token
GITHUB_TOKEN=ghp_xxx python scripts/fetch_all_categories.py

# Force refresh (ignore all caches)
FORCE_REFRESH=true GITHUB_TOKEN=ghp_xxx python scripts/fetch_all_categories.py

# Validate release dates
GITHUB_TOKEN=ghp_xxx python scripts/validate_releases.py [platform]

# Install deps
pip install -r scripts/requirements.txt

# Lint (the ruff version is pinned in pyproject.toml)
pip install ruff==0.17.2 && ruff check

# Offline smoke run of every script with warnings as errors (also needs psycopg2-binary)
python -W error -X warn_default_encoding tests/smoke.py
```

## Output JSON Format

Each `{platform}.json`:
```json
{
  "category": "trending",
  "platform": "android",
  "lastUpdated": "2026-03-08T...",
  "totalCount": 150,
  "repositories": [{ "id", "name", "fullName", "owner", "description", "stargazersCount", "forksCount", "language", "topics", "latestReleaseDate", ... }]
}
```

## Workflow Details

**Jobs:**
1. `check-rate-limit` — Checks all 3 tokens, reports dedicated vs fallback, gates on >1000 remaining
2. `fetch-and-update` — Runs the script, validates JSON, commits and pushes (retries push up to 3 times with rebase)
3. `notify-on-failure` — Auto-creates a GitHub issue labeled `automation, category-fetch, bug`

**Workflow inputs:**
- `force_refresh` (boolean) — Skip all caches when triggered manually

**Timeout:** 45 minutes

## GitLab Apps

- Only named projects are looked up, 15 per GraphQL request and without a token. Don't add a search or a crawl: GitLab's API terms don't allow collecting projects in bulk
- `id` is negative, the app's own id for repos outside GitHub (`RepoIdCodec.encode` in komi-store). It needs 63 bits, so JavaScript can't read it exactly
- The same installer rules as for GitHub apply (`platform_availability`), over the 50 newest releases. GitLab has no pre-release flag and no download counts, so every release counts and `downloadCount` is 0
- Links that end in a file name but open a web page (`/-/blob/`, `/file/` addresses of job artifacts) don't count, and links in the release text count only when GitLab hosts the file
- A project that moved, vanished or stopped shipping files drops out of the JSON with a warning in the run. When more than a fifth of the list is broken at once, the old files stay

## Development Notes

- Python 3.11 in Actions. The VPS cron's Python version is unrecorded; 3.9 is the known floor, so ruff targets `py39` and code must still run on 3.9
- Linted with ruff (rules and pinned version in `pyproject.toml`); no type-checking
- `tests/smoke.py` runs every script with HTTP and Postgres stubbed and writes only to a temp dir; the `Lint` workflow runs it under `-W error` on 3.9 and 3.14 on every PR, next to `ruff check`
- Each category creates its own `GitHubClient` — release cache is per-client, shared across platforms within the same category
- Platforms are processed sequentially within each category (search API pacing handled by sliding window rate limiter)
- Typical runtime: 10-20 minutes with 3 dedicated tokens
- The `_check_assets()` helper inside `get_latest_stable_release()` detects installers for ALL platforms in one pass, so cross-platform repos benefit all platforms from a single release check
