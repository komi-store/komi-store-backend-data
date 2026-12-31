"""
Look up the apps named in gitlab-apps.txt on GitLab and publish them as
cached-data/gitlab/<platform>.json, in the same shape as the other categories.

GitLab's API terms rule out collecting projects in bulk, so this never searches:
it asks only for the listed projects, a few requests a run, without a token.

    python scripts/fetch_gitlab_apps.py           # write the files, warn about broken lines
    python scripts/fetch_gitlab_apps.py --check   # write nothing, fail on a broken line
"""

import http.client
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from fetch_all_categories import PLATFORMS, RepoCandidate, platform_availability

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")
LIST_FILE = os.path.join(REPO_ROOT, "gitlab-apps.txt")
OUT_DIR = os.path.join(REPO_ROOT, "cached-data", "gitlab")

GITLAB = "https://gitlab.com"
PATHS_PER_REQUEST = 15  # more would make the answers too big, with 50 releases each
TIMEOUT_S = 60
ATTEMPTS = 3
RETRY_WAIT_S = 20
MAX_BROKEN_SHARE = 0.2

QUERY = """
query($paths: [String!]) {
  projects(fullPaths: $paths, first: 50) {
    nodes {
      id path fullPath webUrl description avatarUrl starCount forksCount openIssuesCount
      archived createdAt lastActivityAt topics
      languages { name }
      repository { rootRef }
      namespace { avatarUrl }
      releases(first: 50, sort: RELEASED_AT_DESC) {
        nodes {
          tagName releasedAt upcomingRelease description
          assets { links(first: 100) { nodes { name url directAssetUrl } } }
        }
      }
    }
  }
}
"""

# Many projects only link their files in the release text: [App.apk](/uploads/<hash>/App.apk).
# A file on another site may be anything, such as a runtime the app needs, so only GitLab's own count.
TEXT_LINK_RE = re.compile(r"""(?:https://gitlab\.com|(?<=[("'<]))/(?!/)[^\s<>"')]+""")
# These addresses end in a file name but open a web page about the file.
WEB_PAGE_RE = re.compile(r"/-/(?:blob|jobs/(?:\d+/artifacts|artifacts/[^/]+)/file)/")


def read_list():
    """The listed (path, platforms, note) entries. Platforms are only named when the others' files aren't the app."""
    apps = []
    with open(LIST_FILE, encoding="utf-8") as f:
        for line in f:
            entry, _, note = line.partition("#")
            if entry.strip():
                path, *platforms = entry.split()
                apps.append((path, platforms, note.strip()))
    return apps


def fetch_projects(paths):
    body = json.dumps({"query": QUERY, "variables": {"paths": paths}}).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "gitlab-app-list/1.0"}
    req = urllib.request.Request(f"{GITLAB}/api/graphql", data=body, headers=headers)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                answer = json.loads(resp.read().decode("utf-8"))
            projects = (answer.get("data") or {}).get("projects")
            if answer.get("errors") or not projects:
                raise ValueError(answer.get("errors") or "empty answer")
            return projects["nodes"]
        except (OSError, ValueError, http.client.HTTPException) as e:
            if attempt == ATTEMPTS:
                raise
            print(f"GitLab did not answer ({e}), trying again in {RETRY_WAIT_S}s")
            time.sleep(RETRY_WAIT_S)


def app_repo_id(gitlab_id):
    """The app's id for a repo outside GitHub (RepoIdCodec.encode): negative, so it can't be taken for a GitHub repo."""
    host_hash = 0
    for char in "gitlab.com":
        host_hash = (host_hash * 31 + ord(char)) & 0xFFFFFFFF
    return -(((host_hash & 0x7FFFFF) << 40) | (gitlab_id & 0xFFFFFFFFFF))


def file_names(release):
    """Every name a file of this release goes by: a link's name often leaves out the file type."""
    names = []
    urls = [url for url in TEXT_LINK_RE.findall(release["description"] or "") if not WEB_PAGE_RE.search(url)]
    for link in release["assets"]["links"]["nodes"]:
        if not WEB_PAGE_RE.search(link["url"]):
            names.append(link["name"])
            urls += [link["url"], link["directAssetUrl"] or ""]
    return names + [urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]) for url in urls]


def to_summary(project, platforms=(), note=""):
    releases = [
        {
            "tag": release["tagName"],
            "published_at": release["releasedAt"],
            "assets": [{"name": name} for name in file_names(release)],
        }
        for release in (project["releases"] or {"nodes": []})["nodes"]
        if release["releasedAt"] and not release["upcomingRelease"]
    ]
    available = {
        platform: release
        for platform, release in platform_availability(releases).items()
        if not platforms or platform in platforms
    }
    if not available:
        return None
    gitlab_id = int(project["id"].rsplit("/", 1)[-1])
    avatar = project["avatarUrl"] or (project["namespace"] or {}).get("avatarUrl") or ""
    return RepoCandidate(
        id=app_repo_id(gitlab_id),
        name=project["path"],
        full_name=project["fullPath"],
        owner_login=project["fullPath"].rsplit("/", 1)[0],
        owner_avatar=urllib.parse.urljoin(GITLAB, avatar) if avatar else "",
        description=project["description"] or note,
        default_branch=(project["repository"] or {}).get("rootRef") or "main",
        html_url=project["webUrl"],
        stars=project["starCount"],
        forks=project["forksCount"],
        language=project["languages"][0]["name"] if project["languages"] else None,
        topics=project["topics"] or [],
        releases_url=f"{GITLAB}/api/v4/projects/{gitlab_id}/releases",
        updated_at=project["lastActivityAt"],
        created_at=project["createdAt"],
        pushed_at=project["lastActivityAt"],
        open_issues=project["openIssuesCount"] or 0,
        archived=project["archived"],
        latest_release_date=max(release["published_at"] for release in available.values()),
        platform_releases={
            platform: {"tag": release["tag"], "publishedAt": release["published_at"]}
            for platform, release in available.items()
        },
    ).to_summary("gitlab")


def save(platform, repos):
    payload = {
        "category": "gitlab",
        "platform": platform,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "totalCount": len(repos),
        "repositories": repos,
    }
    with open(os.path.join(OUT_DIR, f"{platform}.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"gitlab/{platform}.json: {len(repos)} apps")


def main(check_only=False):
    listed = read_list()
    projects = {}
    for start in range(0, len(listed), PATHS_PER_REQUEST):
        for project in fetch_projects([path for path, _, _ in listed[start:start + PATHS_PER_REQUEST]]):
            projects[project["fullPath"].lower()] = project

    problems = []
    repos = []
    seen = set()
    for path, platforms, note in listed:
        key = path.lower()  # GitLab ignores case too
        if key in seen:
            problems.append(f"{path} is listed twice")
            continue
        seen.add(key)
        if key not in projects:
            problems.append(f"{path} is not on GitLab (moved, deleted or private)")
            continue
        repo = to_summary(projects[key], platforms, note)
        if not repo:
            wanted = platforms or ["Android", "Windows", "macOS or Linux"]
            problems.append(f"{path} has no release with an app file for {', '.join(wanted)}")
            continue
        repos.append(repo)
        if not repo["description"]:
            problems.append(f"{path} has no description on GitLab, so its line needs one after a #")

    for problem in problems:
        print(f"::{'error' if check_only else 'warning'} file=gitlab-apps.txt::{problem}")
    print(f"{len(seen)} listed, {len(repos)} usable")
    if check_only:
        return 1 if problems else 0
    if len(repos) < len(seen) * (1 - MAX_BROKEN_SHARE):
        print("Too many apps are broken at once, keeping the old files", file=sys.stderr)
        return 1

    os.makedirs(OUT_DIR, exist_ok=True)
    repos.sort(key=lambda repo: (-repo["stargazersCount"], repo["fullName"]))
    for platform in PLATFORMS:
        save(platform, [repo for repo in repos if platform in repo["platformReleases"]])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(check_only="--check" in sys.argv[1:]))
    except (OSError, ValueError, http.client.HTTPException) as error:
        print(f"GitLab lookup failed, keeping the old files: {error}", file=sys.stderr)
        sys.exit(1)
