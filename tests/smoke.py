"""
Network-free smoke run of every script in scripts/, meant for warnings-as-errors:

    python -W error -X warn_default_encoding tests/smoke.py

HTTP (aiohttp, urllib, requests) and Postgres (psycopg2.connect) are stubbed with
canned responses, and every file the scripts write lands in a temporary directory,
so it needs no tokens, no database and never touches cached-data/ in the repo.
"""

import asyncio
import contextlib
import importlib
import io
import json
import os
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

import aiohttp
import psycopg2
import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


SEARCH_ITEM = {
    "id": 1,
    "name": "app",
    "full_name": "octo/app",
    "owner": {"login": "octo", "avatar_url": "https://example.test/a.png"},
    "description": "A cross-platform android and desktop app",
    "default_branch": "main",
    "html_url": "https://github.com/octo/app",
    "stargazers_count": 9000,
    "forks_count": 10,
    "language": "Kotlin",
    "topics": ["android", "linux"],
    "releases_url": "https://api.github.com/repos/octo/app/releases{/id}",
    "updated_at": _iso(NOW),
    "created_at": _iso(NOW - timedelta(days=400)),
    "pushed_at": _iso(NOW),
    "open_issues_count": 3,
    "archived": False,
}

# The old release only ships an Alpine package, which must not count as Android.
RELEASES = [
    {
        "tag_name": "v2",
        "draft": False,
        "prerelease": False,
        "published_at": _iso(NOW - timedelta(days=2)),
        "assets": [{"name": n, "download_count": 5} for n in ("app.apk", "setup.exe", "app.dmg", "app.AppImage")],
    },
    {
        "tag_name": "v1",
        "draft": False,
        "prerelease": False,
        "published_at": _iso(NOW - timedelta(days=900)),
        "assets": [{"name": "app_linux_amd64.apk", "download_count": 1}],
    },
]

# No .exe or .msi: Windows support depends on what the backend found in the ZIPs.
ZIPPED_ITEM = {**SEARCH_ITEM, "id": 2, "name": "zipped", "full_name": "octo/zipped"}


def _zip_asset(asset_id, name):
    return {"id": asset_id, "name": name, "size": 1000, "download_count": 1,
            "browser_download_url": f"https://github.com/octo/zipped/releases/download/v/{name}"}


def _zip_release(tag, age_days, *assets):
    return {"tag_name": tag, "draft": False, "prerelease": False,
            "published_at": _iso(NOW - timedelta(days=age_days)), "assets": list(assets)}


ZIPPED_RELEASES = [
    _zip_release("v3", 1, _zip_asset(103, "zipped-win64.zip")),
    _zip_release("v2", 5, _zip_asset(102, "zipped-win64.zip"), _zip_asset(112, "zipped.dmg")),
]
# 103 is new, so v2 still stands for the repo.
KNOWN_VERDICTS = [(102, "app"), (104, "cli"), (105, "none")]

REPO_ROW = {
    "id": 1,
    "full_name": "octo/app",
    "owner": "octo",
    "name": "app",
    "owner_avatar_url": "https://example.test/a.png",
    "description": "d",
    "default_branch": "main",
    "html_url": "https://github.com/octo/app",
    "stars": 9000,
    "forks": 10,
    "language": "Kotlin",
    "topics": ["android"],
    "latest_release_date": NOW,
    "latest_release_tag": "v2",
    "download_count": 21,
    "has_installers_android": True,
    "has_installers_windows": True,
    "has_installers_macos": True,
    "has_installers_linux": True,
    "platform_releases": json.dumps({"android": {"tag": "v2", "publishedAt": _iso(NOW)}}),
    "windows_package": json.dumps({"kind": "app", "tag": "v2", "publishedAt": _iso(NOW)}),
    "trending_score": 1.0,
    "popularity_score": 2,
    "search_score": 3.0,
}


def canned_body(url):
    if "/search/" in url:
        return {"total_count": 2, "items": [SEARCH_ITEM, ZIPPED_ITEM]}
    if url.endswith("/rate_limit"):
        return {"resources": {"core": {"remaining": 5000, "limit": 5000}, "search": {"remaining": 30, "limit": 30}}}
    if "/octo/zipped/releases" in url:
        return ZIPPED_RELEASES
    if "/releases" in url:
        return RELEASES
    if "/v1/feed" in url:
        return {"rotation": "r1", "items": [{"id": 1}], "hasMore": False}
    if "/indexes" in url:
        return {"taskUid": 1}
    raise AssertionError(f"unexpected request: {url}")


RATE_HEADERS = {"X-RateLimit-Remaining": "4000", "X-RateLimit-Reset": "0"}


class FakeAiohttpResponse:
    status = 200

    def __init__(self, url):
        self.url = url
        self.headers = RATE_HEADERS

    async def json(self):
        return canned_body(self.url)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeUrlopenResponse:
    status = 200

    def __init__(self, url):
        self.url = url
        self.headers = RATE_HEADERS

    def read(self):
        return json.dumps(canned_body(self.url)).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeRequestsResponse:
    status_code = 200

    def json(self):
        return {"published_at": "2026-01-01T00:00:00Z", "tag_name": "v1", "prerelease": True, "draft": False}


class FakeCursor:
    rowcount = 1

    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def fetchall(self):
        if "windows_package_checks" in self.log[-1][0]:
            return KNOWN_VERDICTS
        return [dict(REPO_ROW)]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self, log):
        self.log = log

    def cursor(self, cursor_factory=None):
        return FakeCursor(self.log)

    def commit(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def check_windows_packages(fac):
    # Same cases as the backend's AssetPlatformTest.
    ranks = {
        "App_1.0_x64.msix": 0,
        "App.msixbundle": 0,
        "ropy-windows-x86_64.zip": 1,
        "App-win64.ZIP": 1,
        "tool_1.2_win_arm64.zip": 1,
        "snapshot_2026-09-01_12-00.zip": 2,
        "Release.zip": 2,
        "app-linux-x64.zip": None,
        "app-darwin-arm64.zip": None,
        "App-macOS.zip": None,
        "app-android.zip": None,
        "source.zip": None,
        "app-windows-symbols.zip": None,
        "App-win64.7z": None,
        "setup.exe": None,
        "app.appx": None,
    }
    for name, rank in ranks.items():
        assert fac.windows_package_rank(name) == rank, name

    def find(*releases):
        return fac.PackageChecks(dict(KNOWN_VERDICTS)).find(list(releases))

    app, cli, nothing, queued = (_zip_asset(i, f"tool-{i}-win64.zip") for i in (102, 104, 105, 106))
    assert find(_zip_release("v1", 1, cli, app))[0]["kind"] == "app"
    assert find(_zip_release("v1", 1, cli))[0]["kind"] == "cli"
    assert find(_zip_release("v1", 1, nothing)) == (None, True)
    assert find(_zip_release("v1", 1, queued)) == (None, False)
    # The unread file may hold the window app.
    assert find(_zip_release("v1", 1, cli, queued)) == (None, False)
    assert find(_zip_release("v2", 1, cli, queued), _zip_release("v1", 2, app))[0]["tag"] == "v1"
    assert find(_zip_release("v2", 1), _zip_release("v1", 900, app)) == (None, True), "a year-old build counted"


def main():
    sql_log = []
    urls = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        return FakeUrlopenResponse(req.full_url)

    def fake_session_get(self, url, params=None):
        return FakeAiohttpResponse(url)

    env = {"GITHUB_TOKEN": "dummy", "FORCE_REFRESH": "true", "CAPTURE_DAILY_SNAPSHOT": "1"}
    with contextlib.ExitStack() as stack:
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(mock.patch.dict(os.environ, env))
        stack.enter_context(mock.patch.object(sys, "path", [os.path.join(REPO_ROOT, "scripts"), *sys.path]))
        stack.enter_context(mock.patch.object(urllib.request, "urlopen", fake_urlopen))
        stack.enter_context(mock.patch.object(aiohttp.ClientSession, "get", fake_session_get))
        stack.enter_context(mock.patch.object(psycopg2, "connect", lambda *a, **k: FakeConnection(sql_log)))
        stack.enter_context(mock.patch.object(requests, "get", lambda *a, **k: FakeRequestsResponse()))
        stack.enter_context(mock.patch("time.sleep", lambda seconds: None))

        db_writer = importlib.import_module("db_writer")
        db_writer.DATABASE_URL = "postgresql://smoke.test/db"
        fac = importlib.import_module("fetch_all_categories")
        fac.CACHE_DIR = os.path.join(tmp, "cached-data")
        # The real limiter pauses ~60s per 28 searches; the stubbed searches don't need pacing.
        fac.SEARCH_RATE_LIMIT = 10_000
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(fac.main())
        written = [f for _, _, files in os.walk(fac.CACHE_DIR) for f in files]
        assert len(written) == 32, written
        with open(os.path.join(fac.CACHE_DIR, "new-releases", "linux.json"), encoding="utf-8") as f:
            repo = json.load(f)["repositories"][0]
        assert sorted(repo["platformReleases"]) == ["android", "linux", "macos", "windows"], repo
        assert any("repo_daily_snapshot" in sql for sql, _ in sql_log), "daily snapshot was not written"

        queued = [params[0] for sql, params in sql_log if "INSERT INTO windows_package_checks" in sql]
        assert queued == [103], queued
        rows = {params["id"]: params for sql, params in sql_log if "INSERT INTO repos (" in sql}
        assert json.loads(rows[2]["windows_package"])["tag"] == "v2", rows[2]
        assert rows[1]["windows_package"] is None and rows[1]["windows_package_settled"], rows[1]
        listed = {params[0] for sql, params in sql_log if "INTO repo_categories" in sql and params[2] == "windows"}
        assert listed == {1, 2}, listed
        with open(os.path.join(fac.CACHE_DIR, "trending", "windows.json"), encoding="utf-8") as f:
            assert [r["id"] for r in json.load(f)["repositories"]] == [1], "a ZIP-only repo went into the JSON"
        zipped = {"id": 2, "hasInstallersWindows": False, "windowsPackage": {"kind": "app"}}
        assert fac.repos_with_installer("windows", [zipped]) == []
        assert fac.repos_with_installer("macos", [zipped]) == [{"id": 2, "hasInstallersWindows": False}]
        for platform, ids in (("windows", [1]), ("macos", [1, 2])):
            with open(os.path.join(fac.CACHE_DIR, "trending", f"{platform}.json"), encoding="utf-8") as f:
                repos = json.load(f)["repositories"]
            assert sorted(r["id"] for r in repos) == ids, "an app version that cannot save a ZIP would see it"
            assert not any("windowsPackage" in r for r in repos)
        check_windows_packages(fac)
        print(f"fetch_all_categories: {len(written)} cache files, {len(sql_log)} SQL statements")

        feed = importlib.import_module("fetch_feed_cache")
        feed.OUT_DIR = os.path.join(tmp, "cached-data", "feed")
        with contextlib.redirect_stdout(io.StringIO()):
            assert feed.main() == 0
        assert len(os.listdir(feed.OUT_DIR)) == len(feed.PLATFORMS)
        print(f"fetch_feed_cache: {len(feed.PLATFORMS)} feed files")

        meili = importlib.import_module("meili_sync")
        with contextlib.redirect_stdout(io.StringIO()):
            meili.configure_index()
            meili.bulk_sync()
        assert any(u.endswith("/indexes/repos/documents") for u in urls), urls
        print("meili_sync: index configured, documents pushed")

        backfill = importlib.import_module("backfill_downloads")
        backfill.DATABASE_URL = "postgresql://smoke.test/db"
        backfill.MEILI_URL = "http://meili.smoke.test"
        with contextlib.redirect_stdout(io.StringIO()):
            backfill.backfill()
        assert backfill._updated == 1
        print("backfill_downloads: 1 repo updated")

        validate = importlib.import_module("validate_releases")
        stack.enter_context(mock.patch.object(sys, "argv", ["validate_releases.py", "android"]))
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                validate.main()
        finally:
            os.chdir(cwd)
        assert "MISMATCH" in out.getvalue(), out.getvalue()
        print("validate_releases: checked the new-releases fixture")


if __name__ == "__main__":
    main()
