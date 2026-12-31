"""
Write fetcher output to Postgres (github-store-backend database).

Requires: pip install psycopg2-binary
Env var: DATABASE_URL (e.g. postgresql://githubstore:pass@89.167.115.83:5432/githubstore)

Usage from fetch_all_categories.py:
    from db_writer import save_to_postgres
    save_to_postgres(category, platform, repos)
"""

import json
import os
import sys
import urllib.request
from typing import Optional

try:
    import psycopg2
    import psycopg2.errors
    import psycopg2.extras
except ImportError:
    psycopg2 = None

DATABASE_URL = os.environ.get("DATABASE_URL")
BACKEND = "https://api.github-store.org"


def _get_connection():
    if psycopg2 is None:
        print("  ⚠ psycopg2 not installed — skipping Postgres write", file=sys.stderr)
        return None
    if not DATABASE_URL:
        print("  ⚠ DATABASE_URL not set — skipping Postgres write", file=sys.stderr)
        return None
    return psycopg2.connect(DATABASE_URL)


def save_to_postgres(category: str, platform: str, repos: list[dict]) -> bool:
    """UPSERT repos into Postgres and update category/topic rankings.

    Returns False when the save failed and the list keeps its old content.
    """
    conn = _get_connection()
    if conn is None:
        return True

    names_taken = []
    try:
        with conn:
            with conn.cursor() as cur:
                saved = []
                for repo in repos:
                    if _upsert_unless_name_taken(cur, repo, platform):
                        saved.append(repo)
                    else:
                        names_taken.append(repo["fullName"])
                if not saved:
                    raise RuntimeError("no repo could be saved")

                # Update category or topic rankings
                if category in ("trending", "new-releases", "most-popular"):
                    _update_categories(cur, category, platform, saved)
                else:
                    # Topic bucket (privacy, media, etc.) — strip "topics/" prefix
                    bucket = category.removeprefix("topics/")
                    _update_topic_bucket(cur, bucket, platform, saved)

        print(f"  ✓ Postgres: upserted {len(saved)} repos for {category}/{platform}")
        return True
    except Exception as e:
        print(f"  ✗ Postgres error, {category}/{platform} not saved: {e}", file=sys.stderr)
        return False
    finally:
        conn.close()
        for full_name in names_taken:
            _request_repair(full_name)


def load_package_checks() -> Optional[dict[int, str]]:
    """Verdict per release file the backend has opened.

    Returns None without a database or when the read fails: the run then leaves
    every repo's windows_package as it is.
    """
    conn = None
    try:
        conn = _get_connection()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute("SELECT asset_id, verdict FROM windows_package_checks WHERE verdict IS NOT NULL")
            checks = dict(cur.fetchall())
        print(f"  ✓ Windows packages: {len(checks)} files known")
        return checks
    except Exception as e:
        print(f"  ✗ Windows packages could not be read: {e}", file=sys.stderr)
        return None
    finally:
        if conn is not None:
            conn.close()


def queue_package_checks(assets: list[dict]):
    """Ask the backend's WindowsPackageWorker to open these release files (GitHub asset objects).

    A file it gave up on, say because GitHub was unreachable, gets new attempts.
    """
    conn = None
    try:
        conn = _get_connection()
        if conn is None:
            return
        with conn:
            with conn.cursor() as cur:
                for asset in assets:
                    cur.execute(
                        "INSERT INTO windows_package_checks (asset_id, name, url, size) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (asset_id) DO UPDATE SET name = EXCLUDED.name, url = EXCLUDED.url, attempts = 0 "
                        "WHERE windows_package_checks.verdict IS NULL",
                        (asset["id"], asset["name"], asset["browser_download_url"], asset["size"])
                    )
        print(f"  ✓ Windows packages: {len(assets)} files queued")
    except Exception as e:
        print(f"  ✗ Windows packages could not be queued: {e}", file=sys.stderr)
    finally:
        if conn is not None:
            conn.close()


def _upsert_repo(cur, repo: dict, platform: str):
    """UPSERT a single repo into the repos table."""
    owner = repo.get("owner", {})
    repo_id = repo["id"]

    # The fetcher computes all four flags from the repo's stable releases, so
    # they overwrite the row instead of accumulating: a platform the project
    # stopped shipping clears. The pass's own platform is the fallback for a
    # summary without them.
    platform_flags = {
        "has_installers_android": repo.get("hasInstallersAndroid", platform == "android"),
        "has_installers_windows": repo.get("hasInstallersWindows", platform == "windows"),
        "has_installers_macos": repo.get("hasInstallersMacos", platform == "macos"),
        "has_installers_linux": repo.get("hasInstallersLinux", platform == "linux"),
    }

    cur.execute("""
        INSERT INTO repos (
            id, full_name, owner, name, owner_avatar_url, description,
            default_branch, html_url, stars, forks, open_issues, language,
            topics, latest_release_date, latest_release_tag,
            has_installers_android, has_installers_windows,
            has_installers_macos, has_installers_linux, platform_releases, windows_package,
            download_count, archived, trending_score, popularity_score,
            created_at_gh, updated_at_gh, pushed_at_gh, indexed_at
        ) VALUES (
            %(id)s, %(full_name)s, %(owner)s, %(name)s, %(avatar)s, %(description)s,
            %(default_branch)s, %(html_url)s, %(stars)s, %(forks)s, %(open_issues)s, %(language)s,
            %(topics)s, %(release_date)s, NULL,
            %(android)s, %(windows)s, %(macos)s, %(linux)s, %(platform_releases)s, %(windows_package)s,
            %(download_count)s, %(archived)s, %(trending_score)s, %(popularity_score)s,
            %(created_at)s, %(updated_at)s, %(pushed_at)s, NOW()
        )
        ON CONFLICT (id) DO UPDATE SET
            full_name = EXCLUDED.full_name,
            owner = EXCLUDED.owner,
            name = EXCLUDED.name,
            owner_avatar_url = EXCLUDED.owner_avatar_url,
            description = EXCLUDED.description,
            default_branch = EXCLUDED.default_branch,
            html_url = EXCLUDED.html_url,
            stars = EXCLUDED.stars,
            forks = EXCLUDED.forks,
            open_issues = EXCLUDED.open_issues,
            archived = EXCLUDED.archived,
            language = EXCLUDED.language,
            topics = EXCLUDED.topics,
            latest_release_date = COALESCE(EXCLUDED.latest_release_date, repos.latest_release_date),
            trending_score = COALESCE(EXCLUDED.trending_score, repos.trending_score),
            popularity_score = COALESCE(EXCLUDED.popularity_score, repos.popularity_score),
            updated_at_gh = EXCLUDED.updated_at_gh,
            pushed_at_gh = COALESCE(EXCLUDED.pushed_at_gh, repos.pushed_at_gh),
            indexed_at = NOW(),
            has_installers_android = EXCLUDED.has_installers_android,
            has_installers_windows = EXCLUDED.has_installers_windows,
            has_installers_macos = EXCLUDED.has_installers_macos,
            has_installers_linux = EXCLUDED.has_installers_linux,
            platform_releases = COALESCE(EXCLUDED.platform_releases, repos.platform_releases),
            windows_package = CASE WHEN %(windows_package_settled)s THEN EXCLUDED.windows_package
                                   ELSE repos.windows_package END,
            download_count = GREATEST(EXCLUDED.download_count, repos.download_count)
    """, {
        "id": repo_id,
        "full_name": repo.get("fullName"),
        "owner": owner.get("login"),
        "name": repo.get("name"),
        "avatar": owner.get("avatarUrl"),
        "description": repo.get("description"),
        "default_branch": repo.get("defaultBranch"),
        "html_url": repo.get("htmlUrl"),
        "stars": repo.get("stargazersCount", 0),
        "forks": repo.get("forksCount", 0),
        "open_issues": repo.get("openIssuesCount", 0),
        "language": repo.get("language"),
        "topics": repo.get("topics", []),
        "release_date": repo.get("latestReleaseDate"),
        "download_count": repo.get("downloadCount", 0),
        "archived": repo.get("archived", False),
        "android": platform_flags["has_installers_android"],
        "windows": platform_flags["has_installers_windows"],
        "macos": platform_flags["has_installers_macos"],
        "linux": platform_flags["has_installers_linux"],
        "platform_releases": json.dumps(repo["platformReleases"]) if repo.get("platformReleases") else None,
        "windows_package": json.dumps(repo["windowsPackage"]) if repo.get("windowsPackage") else None,
        "windows_package_settled": "windowsPackage" in repo,
        "trending_score": repo.get("trendingScore"),
        "popularity_score": repo.get("popularityScore"),
        "created_at": repo.get("createdAt"),
        "updated_at": repo.get("updatedAt"),
        "pushed_at": repo.get("pushedAt") or None,
    })


def _upsert_unless_name_taken(cur, repo: dict, platform: str) -> bool:
    """Upsert, or return False when the repo's name is stored under another GitHub id.

    That happens when a repo was deleted and recreated, or renamed and its old
    name reused. The savepoint keeps the rest of the list. The rows stay as they
    are: only the backend asks GitHub which of them is outdated.
    """
    cur.execute("SAVEPOINT repo")
    try:
        _upsert_repo(cur, repo, platform)
    except psycopg2.errors.UniqueViolation as e:
        if e.diag.constraint_name != "repos_full_name_key":
            raise
        cur.execute("ROLLBACK TO SAVEPOINT repo")
        cur.execute("SELECT id FROM repos WHERE full_name = %s", (repo["fullName"],))
        row = cur.fetchone()  # None if the backend repaired the name just now
        print(f"  ⚠ Postgres: left out {repo['fullName']} (id {repo['id']}), "
              f"its name is stored under id {row[0] if row else 'unknown'}")
        return False
    cur.execute("RELEASE SAVEPOINT repo")
    return True


_repairs_requested: set[str] = set()


def _request_repair(full_name: str):
    """Have the backend refresh the repo, which repairs a name stored under an outdated id.

    Once per run and name; the repo is back in its lists the next time they are saved.
    """
    if full_name in _repairs_requested:
        return
    _repairs_requested.add(full_name)
    req = urllib.request.Request(
        f"{BACKEND}/v1/repo/{full_name}/refresh",
        method="POST",
        headers={"User-Agent": "komi-store-fetcher/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30):
            print(f"  ✓ Asked the backend to repair {full_name}")
    except Exception as e:
        print(f"  ✗ Backend could not repair {full_name}: {e}", file=sys.stderr)


def save_daily_snapshot():
    """Append one row per repo to repo_daily_snapshot for today (UTC).

    Catalog-wide INSERT...SELECT straight off the `repos` table — zero extra
    GitHub calls, captures the values the fetch just persisted, and is always
    full-catalog regardless of which run triggers it. This is the velocity
    time-series: GitHub exposes downloads only as a running total, so
    day-over-day differencing of these rows is the ONLY way to compute
    download velocity, and a missed day cannot be backfilled.

    Idempotent per UTC day via ON CONFLICT DO UPDATE (last write of the day
    wins), so re-running the same day refreshes rather than errors. Velocity
    EWMA columns are left NULL; the backend VelocityAggregationWorker fills them.

    Intended to run from the daily 02:00 UTC full fetch. Gated by the
    CAPTURE_DAILY_SNAPSHOT env (default on) so a lighter intra-day run can opt
    out and keep day-over-day deltas comparing full-catalog like-for-like.
    """
    if os.environ.get("CAPTURE_DAILY_SNAPSHOT", "1") not in ("1", "true", "True"):
        print("  ⓘ daily snapshot skipped (CAPTURE_DAILY_SNAPSHOT disabled)")
        return
    conn = _get_connection()
    if conn is None:
        return
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO repo_daily_snapshot
                        (repo_id, snapshot_date, stars, download_count,
                         forks, open_issues, latest_release_date)
                    SELECT id, (NOW() AT TIME ZONE 'UTC')::date, stars, download_count,
                           forks, open_issues, latest_release_date
                    FROM repos
                    ON CONFLICT (repo_id, snapshot_date) DO UPDATE SET
                        stars = EXCLUDED.stars,
                        download_count = EXCLUDED.download_count,
                        forks = EXCLUDED.forks,
                        open_issues = EXCLUDED.open_issues,
                        latest_release_date = EXCLUDED.latest_release_date,
                        captured_at = NOW()
                """)
                count = cur.rowcount
        print(f"  ✓ daily snapshot: {count} repos captured for today (UTC)")
    except Exception as e:
        print(f"  ✗ daily snapshot error: {e}", file=sys.stderr)
    finally:
        conn.close()


def _update_categories(cur, category: str, platform: str, repos: list[dict]):
    """Replace category rankings for this category+platform."""
    # Delete old rankings
    cur.execute(
        "DELETE FROM repo_categories WHERE category = %s AND platform = %s",
        (category, platform)
    )

    # Insert new rankings
    for rank, repo in enumerate(repos, start=1):
        cur.execute(
            "INSERT INTO repo_categories (repo_id, category, platform, rank) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (repo["id"], category, platform, rank)
        )


def _update_topic_bucket(cur, bucket: str, platform: str, repos: list[dict]):
    """Replace topic bucket rankings for this bucket+platform."""
    cur.execute(
        "DELETE FROM repo_topic_buckets WHERE bucket = %s AND platform = %s",
        (bucket, platform)
    )

    for rank, repo in enumerate(repos, start=1):
        cur.execute(
            "INSERT INTO repo_topic_buckets (repo_id, bucket, platform, rank) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (repo["id"], bucket, platform, rank)
        )
