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
from types import SimpleNamespace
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



def gitlab_release(tag, days_old, links, text="", is_upcoming=False):
    links = [{"name": name, "url": url, "directAssetUrl": url} for name, url in links]
    return {
        "tagName": tag,
        "releasedAt": _iso(NOW - timedelta(days=days_old)),
        "upcomingRelease": is_upcoming,
        "description": text,
        "assets": {"links": {"nodes": links}},
    }


def gitlab_project(path, releases):
    return {
        "id": "gid://gitlab/Project/6922885",
        "path": path.rsplit("/", 1)[-1],
        "fullPath": path,
        "webUrl": f"https://gitlab.com/{path}",
        "description": "",
        "avatarUrl": None,
        "starCount": 5,
        "forksCount": 1,
        "openIssuesCount": None,
        "archived": False,
        "createdAt": _iso(NOW - timedelta(days=400)),
        "lastActivityAt": _iso(NOW),
        "topics": [],
        "languages": [],
        "repository": {"rootRef": "main"},
        "namespace": None,
        "releases": {"nodes": releases},
    }


JOB = "https://gitlab.com/octo/app/-/jobs/1/artifacts"
GITLAB_PROJECTS = [
    gitlab_project("octo/tools/app", [
        gitlab_release("v3", -9, [("app.dmg", "https://example.test/app.dmg")], is_upcoming=True),
        gitlab_release("v2", 1, [("Windows setup", f"{JOB}/raw/setup%20v2.exe")],
                       "[Get it](/uploads/0a/app.apk) (//[abc)"),
    ]),
    # A page about a file, an Alpine package and a runtime on another site are not the app's files.
    gitlab_project("octo/pages", [
        gitlab_release("v1", 1, [("app.apk", f"{JOB}/file/app.apk"), ("app_linux_amd64.apk", f"{JOB}/raw/a")],
                       "Needs https://example.test/runtime.exe "
                       "https://gitlab.com/octo/pages/-/jobs/artifacts/v1/file/app.exe?job=b"),
    ]),
]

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
    "trending_score": 1.0,
    "popularity_score": 2,
    "search_score": 3.0,
}


def canned_body(url):
    if "/search/" in url:
        return {"total_count": 1, "items": [SEARCH_ITEM]}
    if url.endswith("/rate_limit"):
        return {"resources": {"core": {"remaining": 5000, "limit": 5000}, "search": {"remaining": 30, "limit": 30}}}
    if "/releases" in url:
        return RELEASES
    if "/v1/feed" in url:
        return {"rotation": "r1", "items": [{"id": 1}], "hasMore": False}
    if url.endswith("/refresh"):
        return {"id": 1}
    if "/indexes" in url:
        return {"taskUid": 1}
    if url == "https://gitlab.com/api/graphql":
        return {"data": {"projects": {"nodes": GITLAB_PROJECTS}}}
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


class NameTaken(psycopg2.errors.UniqueViolation):
    diag = SimpleNamespace(constraint_name="repos_full_name_key")


class OtherKeyTaken(psycopg2.errors.UniqueViolation):
    diag = SimpleNamespace(constraint_name="repos_other_key")


class RejectingConnection:
    """Postgres that raises `errors[full_name]` when that repo is saved, and like the
    real one refuses every statement after an error until a rollback."""

    def __init__(self, errors):
        self.errors = errors
        self.is_aborted = False
        self.ranks = {}
        self.committed_ranks = None

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        if sql.startswith("ROLLBACK TO SAVEPOINT"):
            self.is_aborted = False
        assert not self.is_aborted, f"statement in an aborted transaction: {sql}"
        if "INSERT INTO repos (" in sql and params["full_name"] in self.errors:
            self.is_aborted = True
            raise self.errors[params["full_name"]]
        if "INSERT INTO repo_categories" in sql or "INSERT INTO repo_topic_buckets" in sql:
            self.ranks[params[0]] = params[-1]

    def fetchone(self):
        return (77,)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *exc):
        if exc_type is None:
            self.committed_ranks = self.ranks
        return False


def check_unsaved_repos(fac, urls):
    repos = [{"id": i, "fullName": f"octo/{name}"} for i, name in enumerate(("first", "taken", "last"), start=1)]

    def save(category, errors, repos=repos):
        conn = RejectingConnection(errors)
        out = io.StringIO()
        fac.unsaved_lists.clear()
        with (mock.patch.object(psycopg2, "connect", lambda *a, **k: conn),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(out)):
            fac.save_data(category, "android", repos, _iso(NOW))
            fac.print_unsaved_lists()
        return conn.committed_ranks, out.getvalue()

    taken = {"octo/taken": NameTaken("duplicate key")}
    for category in ("trending", "topics/privacy"):
        ranks, out = save(category, taken)
        assert ranks == {1: 1, 3: 2}, ranks
        assert "octo/taken (id 2), its name is stored under id 77" in out, out
        assert "NOT SAVED" not in out, out
    refreshed = [u for u in urls if u.endswith("/refresh")]
    assert refreshed == ["https://api.github-store.org/v1/repo/octo/taken/refresh"], "one repair per name and run"

    # Anything but a taken name still costs the list, and so does a list without a single saved repo.
    for errors, listed in (
        ({"octo/last": OtherKeyTaken("duplicate key")}, repos),
        ({"octo/last": psycopg2.OperationalError("server closed the connection")}, repos),
        (taken, repos[1:2]),
    ):
        ranks, out = save("trending", errors, listed)
        assert ranks is None, ranks
        assert "NOT SAVED to Postgres, old content kept (1): trending/android" in out, out


def check_gitlab_apps(gitlab, tmp):
    gitlab.OUT_DIR = os.path.join(tmp, "cached-data", "gitlab")
    gitlab.LIST_FILE = os.path.join(tmp, "gitlab-apps.txt")

    def run(lines, check_only=False):
        with open(gitlab.LIST_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(["# comment", "", *lines]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return gitlab.main(check_only=check_only), out.getvalue()

    code, out = run(["octo/tools/app", "octo/pages  # x", "octo/gone  # x", "Octo/tools/app  # x"], check_only=True)
    assert code == 1, out
    for problem in (
        "octo/tools/app has no description",
        "octo/pages has no release with an app file",
        "octo/gone is not on GitLab",
        "Octo/tools/app is listed twice",
    ):
        assert problem in out, out
    code, out = run(["octo/tools/app  # A test app", "octo/pages  # x"])
    assert code == 1, "half of the list is broken, the old files stay"
    assert not os.path.exists(gitlab.OUT_DIR)

    def published():
        result = {}
        for platform in ("android", "windows", "macos", "linux"):
            with open(os.path.join(gitlab.OUT_DIR, f"{platform}.json"), encoding="utf-8") as f:
                result[platform] = json.load(f)["repositories"]
        return result

    code, out = run(["octo/tools/app android  # A test app"])
    assert code == 0 and [p for p, repos in published().items() if repos] == ["android"], out
    code, out = run(["Octo/Tools/app  # A test app"])
    assert code == 0 and [p for p, repos in published().items() if repos] == ["android", "windows"], out
    app = published()["android"][0]
    assert app["owner"] == {"login": "octo/tools", "avatarUrl": ""} and app["name"] == "app", app
    assert app["description"] == "A test app", app
    # What RepoIdCodec.encode("gitlab.com", 6922885) gives in the app.
    assert app["id"] == -((4775310 << 40) + 6922885), app["id"]


class FakeCursor:
    rowcount = 1

    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append(sql)

    def fetchall(self):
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
        assert any("repo_daily_snapshot" in sql for sql in sql_log), "daily snapshot was not written"
        print(f"fetch_all_categories: {len(written)} cache files, {len(sql_log)} SQL statements")

        check_unsaved_repos(fac, urls)
        print("save_to_postgres: a taken name costs one repo, any other error is in the summary")

        feed = importlib.import_module("fetch_feed_cache")
        feed.OUT_DIR = os.path.join(tmp, "cached-data", "feed")
        with contextlib.redirect_stdout(io.StringIO()):
            assert feed.main() == 0
        assert len(os.listdir(feed.OUT_DIR)) == len(feed.PLATFORMS)
        print(f"fetch_feed_cache: {len(feed.PLATFORMS)} feed files")

        check_gitlab_apps(importlib.import_module("fetch_gitlab_apps"), tmp)
        print("fetch_gitlab_apps: only real app files count, broken lines are named")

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
