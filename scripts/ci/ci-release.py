#!/usr/bin/env python3
"""Trusted publication to the two update lanes.

Two lanes share one publisher and the workflow run counter, and never share a
channel:

  stable  a pushed vX.Y.Z tag on a commit already on main: release with its
          release notes on the `update-channel` branch, then the GitHub Release
          (modes preflight, image, publish, channel, github-release)
  test    a main push: a prerelease `<X.Y.Z>-test.<run>` without notes on the
          `update-channel-test` branch (modes test-preflight, test-image,
          test-publish, test-channel)

Each lane runs only after every required gate of the same run succeeded, and
each mode refuses an event that is not its lane's. Secrets remain outside the
build context.
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[2]
BRANCH = "update-channel"
# The test lane's channel branch. A separate branch, not a directory of the
# formal one: its locator, blob compare-and-swap, commit stream and size are
# independent of the formal channel, and the owner can delete it to start the
# test domain over without touching a formal release.
TEST_BRANCH = "update-channel-test"
# The channel branch is created from this one on first publication. GitHub has
# no "empty branch" concept, so the branch has to start somewhere, and main is
# the only ref this run has already proved it is building.
GITHUB_BASE_BRANCH = "main"
OUTPUT = ROOT / ".local-artifacts/release-ci"

# One publication destination (GitHub) and one image registry (Docker Hub).
# The repository and image path are public, so they are named here rather than
# carried as configuration: a secret would mask them in the log for no gain.
# The registry speaks OCI with a Bearer token minted by its auth realm; the
# docker CLI does the same exchange from a static login entry.
GITHUB_TOKEN_ENV = "BANSOKO_RELEASE_GITHUB_TOKEN"
# Two Docker Hub repositories, one job each: the release repository
# (`wangkayu/bansoko`, published by ci-dockerhub-publish.sh) carries what a
# user pulls (`X.Y.Z`, `latest`, `test`, and the short-lived test builds behind
# it), while the single-arch build this publisher pushes, inspects and records
# in the manifest goes to the build repository. Keeping them apart is what lets
# the release repository's tag list stay user-facing without deleting anything
# a published manifest points at.
BUILD_IMAGE_PATH = "wangkayu/bansoko-builds"
BUILD_IMAGE_REPOSITORY = "docker.io/" + BUILD_IMAGE_PATH
HUB_REGISTRY_HOST = "index.docker.io"
HUB_AUTH_URL = "https://auth.docker.io/token"
# The key `docker login` writes for Docker Hub; the docker CLI exchanges it
# for a registry token exactly like hub_token() below.
HUB_DOCKER_AUTH_KEY = "https://index.docker.io/v1/"
HUB_USER = "wangkayu"
HUB_TOKEN_ENV = "DOCKERHUB_TOKEN"


def fail(message) -> "NoReturn":
    raise RuntimeError(message)


def refused(action, status, body=None):
    """fail() for one refused HTTP call, naming the server's own reason.

    GitHub answers a JSON `message`; a proxy page or truncated body contributes
    nothing rather than hiding the status behind a parse error, and the excerpt
    stays bounded so a verbose error cannot flood the log.
    """
    detail = ""
    try:
        message = json.loads(body).get("message")
        if isinstance(message, str) and message.strip():
            detail = ": " + message.strip()[:200]
    except (ValueError, TypeError, AttributeError):
        pass
    fail(action + " refused: HTTP " + str(status) + detail)


def required(name):
    value = os.environ.get(name, "")
    if not value:
        fail("missing " + name)
    return value


def github_api_base():
    return "https://api.github.com"


def github_raw_base():
    # The update client refuses a cross-host redirect and a query string. A
    # github.com/<o>/<r>/raw/... URL is a 302 to raw.githubusercontent.com, so
    # the channel is published and consumed at the final host directly.
    return "https://raw.githubusercontent.com"


def github_repository():
    """The GitHub repository this run publishes to.

    GitHub's identity is the repository the workflow runs in, which Actions
    already provides, so the channel files can never be aimed at a path other
    than the one this run was started for.
    """
    value = required("GITHUB_REPOSITORY")
    parts = value.split("/")
    if len(parts) != 2 or not all(parts) or any(
        character.isspace() for character in value
    ):
        fail("invalid GITHUB_REPOSITORY (owner/repo)")
    return value


def github_raw_url(name="", branch=BRANCH):
    path = "/" + github_repository() + "/" + branch
    return github_raw_base() + (path + "/" + name if name else path)


def github_content_url(prefix=""):
    return (
        github_api_base()
        + "/repos/"
        + github_repository()
        + "/contents/" + prefix + "channel-v1.json"
    )


def github_file_url(version, name, branch=BRANCH):
    """One immutable release file, addressed on the channel branch.

    GitHub release assets are not usable for this: their download URL is a 302
    to release-assets.githubusercontent.com carrying a signed query string with
    roughly an hour of validity, and the update client refuses both the host
    change and the query. A file on the channel branch is fetched from
    raw.githubusercontent.com with no redirect and no query, and immutability
    comes from the same place it always comes from: identical bytes for one
    release_sequence, a signature over the manifest, and a client that only
    accepts a larger sequence.
    """
    return github_raw_url(version + "/" + name, branch)


def hub_token():
    """One registry Bearer token, minted from the static Hub credential.

    index.docker.io answers only tokens issued by its auth realm, so every
    registry call starts here. The scope is exactly the build image repository:
    the token cannot read or write any other repository even if it leaks.
    """
    query = urllib.parse.urlencode(
        {"service": "registry.docker.io", "scope": "repository:" + BUILD_IMAGE_PATH + ":pull,push"}
    )
    auth = base64.b64encode(
        (HUB_USER + ":" + required(HUB_TOKEN_ENV)).encode()
    ).decode()
    req = urllib.request.Request(
        HUB_AUTH_URL + "?" + query, headers={"Authorization": "Basic " + auth}
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=120) as response:
            token = decode_json(response.read()).get("token", "")
    except urllib.error.HTTPError as error:
        refused("registry auth", error.code, error.read())
    except (urllib.error.URLError, TimeoutError):
        fail("registry auth network failure")
    if not token:
        fail("registry auth returned no token")
    return token


def run(*args, env=None):
    return subprocess.check_output(args, cwd=ROOT, env=env).decode().strip()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, token, method="GET", data=None, hosts=None):
    """One HTTPS call, to an allowlisted host only.

    `hosts` defaults to the GitHub API host. The registry calls build their own
    requests (Bearer token, Accept header), so nothing else can be aimed at a
    host the deployment did not choose.
    """
    parsed = urllib.parse.urlsplit(url)
    if hosts is None:
        hosts = (urllib.parse.urlsplit(github_api_base()).netloc,)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in hosts
        or parsed.username
        or parsed.fragment
    ):
        fail("unsafe release URL")
    headers = {"Authorization": "token " + token}
    if isinstance(data, dict):
        data = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    elif data is not None:
        headers["Content-Type"] = "application/octet-stream"
    req = urllib.request.Request(url, headers=headers, method=method, data=data)
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=120
        ) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError):
        fail("release HTTP network failure")


RELEASE_TAG = re.compile(
    r"refs/tags/v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"
)
# The discovery channel the formal lane writes. The channel gate accepts
# exactly one rename, from the retired automatic "test" channel the formal
# branch carried before the first tag, to this one.
DISCOVERY_CHANNEL = "stable"
MANIFEST_CHANNEL = "stable"
NOTES_DIR = ROOT / "release-notes"
VERSION_FILE = ROOT / "VERSION"
GITHUB_NOTES = "github-release-notes.md"

# One entry per lane: where it publishes, the discovery channel its locator
# names and the manifest channel its manifest names. The Go gates know
# the same lanes by name (`--lane`) and refuse the other lane's identity.
LANES = {
    "stable": {"branch": BRANCH, "discovery": DISCOVERY_CHANNEL, "manifest": MANIFEST_CHANNEL},
    "test": {"branch": TEST_BRANCH, "discovery": "test", "manifest": "test"},
}


def lane_of(ident):
    """The lane an identity belongs to; identities built before lanes are stable."""
    name = ident.get("lane", "stable")
    if name not in LANES:
        fail("unknown release lane")
    return LANES[name]


def branch_of(ident):
    return lane_of(ident)["branch"]


def identity(lane="stable"):
    if lane not in LANES:
        fail("unknown release lane")
    if os.environ.get("GITHUB_EVENT_NAME") != "push":
        fail("only a pushed main commit or release tag can publish")
    ref = os.environ.get("GITHUB_REF", "")
    tag = RELEASE_TAG.fullmatch(ref)
    if lane == "stable" and not tag:
        fail("only a pushed vX.Y.Z tag can publish a formal release")
    if lane == "test" and ref != "refs/heads/main":
        fail("only a main push can publish a test build")
    if os.environ.get("BANSOKO_RELEASE_REF_PROTECTED") != "true":
        fail("protected ref proof required")
    sha = required("GITHUB_SHA")
    n = required("GITHUB_RUN_NUMBER")
    run_id = required("GITHUB_RUN_ID")
    if (
        not re.fullmatch(r"[a-f0-9]{40}", sha)
        or not re.fullmatch(r"[1-9][0-9]*", n)
        or int(n) > MAX_SEQUENCE
        or not run_id.isdecimal()
    ):
        fail("invalid immutable event identity")
    if run("git", "rev-parse", "HEAD") != sha or run("git", "status", "--porcelain"):
        fail("release source must be exact clean event SHA")
    needs = decode_json(required("BANSOKO_REQUIRED_RESULTS"))
    gates = {
        name: value.get("result")
        for name, value in needs.items()
        if isinstance(value, dict)
    }
    expected = {
        "contract-boundary",
        "go-unit-static",
        "frontend-quality",
        "postgres-integration-shard-1",
        "postgres-integration-shard-2",
        "postgres-integration-shard-3",
        "qb-real-chain",
        "fixture-browser",
    }
    if set(gates) != expected or any(x != "success" for x in gates.values()):
        fail("required gate missing or not successful")
    if lane == "stable":
        version = tag.group(1)
    else:
        # `<X.Y.Z>-test.<run>`: a prerelease of the next formal version,
        # derived in Go from VERSION and release-notes/versions.txt so the
        # gates and this publisher read one rule.
        version = release_tool(
            "test-version",
            "--version-file",
            str(VERSION_FILE),
            "--notes-dir",
            str(NOTES_DIR),
            "--run",
            n,
        )
        if not re.fullmatch(
            r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-test\." + n, version
        ):
            fail("derived test version does not name this run")
    return {
        "sha": sha,
        "run_id": run_id,
        # The run number is the workflow-wide monotonic counter shared by both
        # lanes, so every publication carries a larger sequence than every
        # earlier one of either lane; the channel gate additionally
        # requires the version to advance within the lane.
        "sequence": int(n),
        "version": version,
        "release_id": "v" + version,
        "lane": lane,
    }


LEGACY_SERIES = "bansoko-ci-v1"
UPSTREAM_REPOSITORY = "wangkayu/bansoko"


def release_series():
    repo = os.environ.get("GITHUB_REPOSITORY", UPSTREAM_REPOSITORY).lower()
    series = "gh:" + repo + ":v1"
    if len(series) > 128 or not re.fullmatch(r"gh:[a-z0-9][a-z0-9-]*/[a-z0-9._-]+:v1", series):
        fail("invalid GitHub repository for release series")
    return series


MAX_SEQUENCE = (1 << 63) - 1


def release_identity(ident):
    return dict(series=release_series(), lane=ident["lane"], release_sequence=ident["sequence"],
                release_id=ident["release_id"], version=ident["version"], source_commit=ident["sha"])


def frozen_identity(lane):
    frozen = decode_json(required("BANSOKO_CI_RELEASE_IDENTITY"))
    ref = "refs/tags/" + frozen["release_id"] if lane == "stable" else "refs/heads/main"
    sequence, version = frozen["release_sequence"], frozen["version"]
    expected_version = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    if lane == "test":
        expected_version += r"-test\." + str(sequence)
    if (os.environ.get("GITHUB_EVENT_NAME") != "push" or os.environ.get("GITHUB_REF") != ref
            or frozen["lane"] != lane or frozen["series"] != release_series()
            or type(sequence) is not int or not 0 < sequence <= MAX_SEQUENCE
            or str(sequence) != required("GITHUB_RUN_NUMBER") or not re.fullmatch(expected_version, version)
            or frozen["release_id"] != "v" + version
            or frozen["source_commit"] != required("GITHUB_SHA")
            or not re.fullmatch(r"[a-f0-9]{40}", frozen["source_commit"])
            or run("git", "rev-parse", "HEAD") != frozen["source_commit"]
            or run("git", "status", "--porcelain")):
        fail("frozen release identity differs from the checked-out event")
    ident = dict(sha=frozen["source_commit"], run_id=required("GITHUB_RUN_ID"),
                 sequence=sequence, version=version, release_id=frozen["release_id"], lane=lane)
    if frozen != release_identity(ident):
        fail("unexpected frozen identity fields")
    return ident


def verify_binary_identity(raw, ident, architecture, *, container=False):
    actual = decode_json(raw)
    expected = release_identity(ident)
    expected["build_id"] = expected.pop("release_id")
    expected["commit"] = expected.pop("source_commit")
    expected = {**expected, "platform": "linux", "architecture": architecture, "dirty": False}
    if container and actual.get("container_anchor") != "docker-v1":
        fail("image binary does not attest the immutable container anchor")
    if any(actual.get(key) != value for key, value in expected.items()):
        fail("binary identity differs from frozen release for linux/" + architecture)
    return actual


def read_image_version(ref, architecture):
    return run("docker", "run", "--rm", "--platform", "linux/" + architecture,
               "--entrypoint", "/app/bansoko-server", ref, "version", "--json")


def legacy_oci_moving_identity(labels):
    """Identify a pre-version-command image using only strict OCI evidence."""
    if labels.get("org.opencontainers.image.source") != "https://github.com/" + UPSTREAM_REPOSITORY:
        fail("cannot prove pre-version-command moving tag identity")
    commit = labels.get("org.opencontainers.image.revision") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        fail("pre-version-command moving tag has no full source commit")
    oci_version = labels.get("org.opencontainers.image.version") or ""
    stable = r"[0-9]+\.[0-9]+\.[0-9]+"
    if re.fullmatch(stable, oci_version):
        version, lane = oci_version, "stable"
    else:
        test = re.fullmatch(r"(" + stable + r"(?:-dev)?)-([0-9a-f]{9})", oci_version)
        if test is None or test.group(2) != commit[:9]:
            fail("pre-version-command moving tag version is not a proven stable or historical test identity")
        version, lane = test.group(1), "test"
    return {"version": version, "commit": commit, "lane": "unordered", "legacy_lane": lane}

def read_moving_image_identity(pinned, architecture):
    try:
        raw = read_image_version(pinned, architecture)
    except subprocess.CalledProcessError:
        # Images predating the version command cannot emit JSON (or the older
        # four-line text). Their OCI labels may still prove identity strictly;
        # the new immutable image has already passed its own binary and boot
        # checks before this moving-tag read is attempted.
        raw = None
    config = decode_json(run("docker", "image", "inspect", "--format", "{{json .}}", pinned))
    if (config.get("Os"), config.get("Architecture")) != ("linux", architecture):
        fail("moving tag image config is on the wrong platform")
    labels = config["Config"].get("Labels") or {}
    if raw is None:
        actual = legacy_oci_moving_identity(labels)
    else:
        try:
            actual = json.loads(raw)
        except json.JSONDecodeError:
            # This is the four-line version command shipped before ordered builds.
            legacy = re.fullmatch(
                r"bansoko (\S+) \(commit ([0-9a-f]{40})\)\n"
                r"target schema version: [a-z0-9_.-]+\nembedded frontend: (?:true|false)\n"
                r"platform: linux/" + re.escape(architecture), raw,
            )
            if legacy is None or labels.get("org.opencontainers.image.source") != "https://github.com/" + UPSTREAM_REPOSITORY:
                fail("cannot prove pre-sequence moving tag identity")
            version, commit = legacy.groups()
            oci_version = labels.get("org.opencontainers.image.version")
            if oci_version == version:
                lane = "stable"
            elif oci_version == version + "-" + commit[:9]:
                lane = "test"
            else:
                fail("pre-sequence moving tag version differs from its pinned OCI config")
            actual = {"version": version, "commit": commit, "lane": "unordered", "legacy_lane": lane}
        else:
            if not isinstance(actual, dict) or (actual.get("platform"), actual.get("architecture")) != ("linux", architecture):
                fail("moving tag binary is on the wrong platform")
            if actual.get("version") != labels.get("org.opencontainers.image.version"):
                fail("moving tag binary version differs from its pinned OCI config")
    if (not actual.get("version") or actual.get("commit") != labels.get("org.opencontainers.image.revision")
            or not re.fullmatch(r"[0-9a-f]{40}", actual.get("commit") or "")):
        fail("moving tag binary identity differs from its pinned OCI config")
    return actual


def guard_moving_identity(actual, ident):
    sequence = actual.get("release_sequence")
    expected = release_identity(ident)
    upstream = expected["series"] == "gh:" + UPSTREAM_REPOSITORY + ":v1"
    if sequence is None and actual.get("lane") == "unordered" and not actual.get("series"):
        version = actual.get("version", "")
        stable = r"[0-9]+\.[0-9]+\.[0-9]+"
        legacy_lane = actual.get("legacy_lane")
        if legacy_lane == "test":
            pattern = stable + r"(?:-dev)?"
        elif legacy_lane == "stable" or ident["lane"] == "stable":
            pattern = stable
        else:
            pattern = stable + r"-test\.[1-9][0-9]*"
        if upstream and (legacy_lane is None or legacy_lane == ident["lane"]) and re.fullmatch(pattern, version):
            return  # One-time switch from a proven pre-sequence image.
        fail("moving tag has no compatible pre-sequence identity")
    series = actual.get("series")
    if actual.get("lane") != expected["lane"] or (series != expected["series"] and not (upstream and series == LEGACY_SERIES)):
        fail("moving tag is on a different series or lane")
    if type(sequence) is not int or not 0 < sequence <= MAX_SEQUENCE or sequence > ident["sequence"]:
        fail("moving tag sequence would regress")
    if sequence == ident["sequence"] and (actual.get("version"), actual.get("build_id"), actual.get("commit")) != (
            ident["version"], ident["release_id"], ident["sha"]):
        fail("moving tag already has a different identity at this sequence")


def release_tool(*args):
    return run("go", "run", "./cmd/bansoko-release", *args)


def release_notes(ident, mode, output):
    """Extract this version's notes; missing or invalid notes fail closed."""
    release_tool(
        "release-notes",
        mode,
        "--dir",
        str(NOTES_DIR),
        "--version",
        ident["version"],
        "--output",
        str(output),
    )


def published_channel(token, temp, branch=BRANCH, prefix=""):
    """The currently published channel, read through the API.

    The API answers the committed bytes immediately, unlike the raw host's
    five-minute cache, so a just-advanced channel cannot be mistaken for the
    older one. Only explicit absence (404) means "no channel yet"; any other
    failure refuses.
    """
    status, body = request(github_content_url(prefix) + "?ref=" + branch, token)
    if status == 404:
        return None
    if status != 200:
        refused("published channel read", status, body)
    path = temp / "published-channel.json"
    path.write_bytes(github_content_bytes(decode_json(body), token))
    return path


def preflight(ident):
    """Refuse before any effect: notes must exist and the version must advance.

    A test build carries no notes (the manifest rule: only a formal X.Y.Z
    carries them), so only the version gate against its own channel runs.
    """
    with tempfile.TemporaryDirectory(prefix="bansoko-preflight-") as temp:
        temp = Path(temp)
        if ident.get("lane", "stable") == "stable":
            release_notes(ident, "manifest", temp / "release-notes.json")
        token = required(GITHUB_TOKEN_ENV)
        require_public_github(token)
        for prefix in ("", "arm64/"):
            published = published_channel(token, temp, branch_of(ident), prefix)
            release_tool(
                "version-gate",
                "--published",
                str(published) if published else "",
                "--version",
                ident["version"],
                "--sequence",
                str(ident["sequence"]),
                "--source-commit",
                ident["sha"],
                "--lane",
                ident.get("lane", "stable"),
            )
    print("release preflight passed", ident["release_id"])


def native_asset_names(version):
    return [
        f"bansoko-{version}-{platform}.tar.gz"
        for platform in ("linux-amd64", "linux-arm64", "darwin-arm64")
    ] + ["SHA256SUMS.txt"]


def build_native_assets(ident, destination):
    env = dict(
        os.environ,
        BANSOKO_RELEASE_VERSION=ident["version"],
        BANSOKO_RELEASE_ID=ident["release_id"],
        BANSOKO_RELEASE_SERIES=release_series(),
        BANSOKO_RELEASE_CHANNEL=ident["lane"],
        BANSOKO_RELEASE_SEQUENCE=str(ident["sequence"]),
        BANSOKO_NATIVE_OUTPUT_DIR=str(destination),
        SOURCE_DATE_EPOCH=run("git", "show", "-s", "--format=%ct", ident["sha"]),
    )
    subprocess.run(["bash", "scripts/ci/build-native-release.sh"], cwd=ROOT, env=env, check=True)
    return [destination / name for name in native_asset_names(ident["version"])]


def github_release(ident):
    """Create the GitHub Release for the tag with the same notes text.

    Uses the runner's preinstalled GitHub CLI; --verify-tag refuses to create a
    tag that does not already exist. A rerun finds the release and accepts it
    only when its text is the one this run would write.
    """
    # gh reads GH_TOKEN itself; requiring it here names the missing secret
    # instead of letting gh fall back to an interactive login prompt.
    required("GH_TOKEN")
    notes = OUTPUT / GITHUB_NOTES
    OUTPUT.mkdir(parents=True, exist_ok=True)
    release_notes(ident, "github", notes)
    assets = build_native_assets(ident, OUTPUT / "native")
    tag = ident["release_id"]
    repository = github_repository()
    existing = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repository, "--json", "body,tagName"],
        cwd=ROOT,
        capture_output=True,
    )
    if existing.returncode == 0:
        found = decode_json(existing.stdout)
        if found.get("tagName") != tag or found.get("body", "").strip() != notes.read_text().strip():
            fail("an existing GitHub Release for " + tag + " carries different notes")
        published = decode_json(run("gh", "api", f"repos/{repository}/releases/tags/{tag}"))
        by_name = {asset["name"]: asset for asset in published["assets"]}
        missing = []
        for path in assets:
            asset = by_name.get(path.name)
            if asset is None:
                missing.append(str(path))
            elif asset.get("digest") != "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest():
                fail("immutable GitHub Release asset differs: " + path.name)
        if missing:
            run("gh", "release", "upload", tag, "--repo", repository, *missing)
        print("github release already present with identical notes", tag)
        return
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            tag,
            "--repo",
            repository,
            "--verify-tag",
            "--title",
            tag,
            "--notes-file",
            str(notes),
            *(str(path) for path in assets),
        ],
        cwd=ROOT,
        check=True,
    )
    print("github release created", tag)


def decode_json(value):
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        fail("malformed release JSON")


def inspect_image(ref, ident, scratch):
    for architecture in ("amd64", "arm64"):
        verify_binary_identity(read_image_version(ref, architecture), ident, architecture, container=True)
    run("docker", "pull", "--platform", "linux/amd64", ref)
    info = decode_json(run("docker", "image", "inspect", ref))[0]
    labels = info["Config"].get("Labels", {})
    expected = {
        "org.opencontainers.image.revision": ident["sha"],
        "org.opencontainers.image.version": ident["version"],
        "bansoko.run-id": ident["run_id"],
    }
    if (
        any(labels.get(k) != v for k, v in expected.items())
        or info["Architecture"] != "amd64"
        or info["Os"] != "linux"
    ):
        fail("registry image identity/platform differs")
    cid = run("docker", "create", ref)
    try:
        run("docker", "cp", cid + ":/app/bansoko-server", str(scratch / "bansoko-server"))
    finally:
        run("docker", "rm", cid)
    source = (ROOT / "internal/runtime/bootstrap/main.go").read_text()
    capability_pattern = r"embedded-bootstrap-(?:v[0-9]+|unified)"
    versions = set(re.findall(capability_pattern, source))
    if len(versions) != 1:
        fail("ambiguous bootstrap source capability")
    bootstrap = versions.pop()
    server = (scratch / "bansoko-server").read_bytes()
    if bootstrap.encode() not in server or {
        x.decode() for x in re.findall(capability_pattern.encode(), server)
    } != {bootstrap}:
        fail("image bootstrap bytes differ")
    if ident["sha"].encode() not in server or ident["version"].encode() not in server:
        fail("image server bytes lack frozen build identity")
    return bootstrap


def registry_digest(tag, jwt):
    """Only authenticated absence permits a build; reuse a verified tag on retries.

    The registry's API answers a Bearer token from hub_token(); the returned
    digest is computed over the exact manifest bytes and cross-checked against
    the Docker-Content-Digest header, so a lying proxy cannot split the two.
    """
    url = (
        "https://" + HUB_REGISTRY_HOST + "/v2/" + BUILD_IMAGE_PATH + "/manifests/" + tag
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + jwt,
            "Accept": "application/vnd.oci.image.index.v1+json,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=120
        ) as response:
            body = response.read()
            digest = "sha256:" + hashlib.sha256(body).hexdigest()
            if (
                response.status != 200
                or response.headers.get("Docker-Content-Digest") != digest
            ):
                fail("registry manifest digest mismatch")
            return digest
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        refused("registry read", error.code, error.read())
    except (urllib.error.URLError, TimeoutError):
        fail("registry read network failure")


def image(ident):
    token = required(HUB_TOKEN_ENV)
    # git archive provides only tracked source, never local keys or token files.
    with tempfile.TemporaryDirectory(prefix="bansoko-image-") as temp:
        temp = Path(temp)
        context = temp / "source"
        context.mkdir()
        archive = subprocess.Popen(
            ["git", "archive", ident["sha"]], cwd=ROOT, stdout=subprocess.PIPE
        )
        assert archive.stdout is not None
        subprocess.run(
            ["tar", "-xf", "-", "-C", str(context)], stdin=archive.stdout, check=True
        )
        archive.stdout.close()
        if archive.wait() != 0:
            fail("source archive failed")
        config = temp / "docker"
        config.mkdir(mode=0o700)
        auth = base64.b64encode((HUB_USER + ":" + token).encode()).decode()
        p = config / "config.json"
        p.write_text(json.dumps({"auths": {HUB_DOCKER_AUTH_KEY: {"auth": auth}}}))
        p.chmod(0o600)
        env = dict(os.environ, DOCKER_CONFIG=str(config))
        tag = BUILD_IMAGE_REPOSITORY + ":" + ident["release_id"]
        epoch = run("git", "show", "-s", "--format=%ct", ident["sha"])
        from datetime import datetime, timezone

        timestamp = (
            datetime.fromtimestamp(int(epoch), timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        args = [
            "docker",
            "buildx",
            "build",
            "--platform",
            "linux/amd64,linux/arm64",
            "--push",
            "--provenance=false",
            "--tag",
            tag,
            "--metadata-file",
            str(temp / "metadata.json"),
        ]
        for key, value in {
            "VERSION": ident["version"],
            "SOURCE_COMMIT": ident["sha"],
            "BUILD_ID": ident["release_id"],
            "BUILD_TIME": timestamp,
            "BUILD_DIRTY": "false",
            "RELEASE_SERIES": release_series(),
            "RELEASE_LANE": ident["lane"],
            "RELEASE_SEQUENCE": str(ident["sequence"]),
        }.items():
            args += ["--build-arg", key + "=" + value]
        for key, value in {
            "org.opencontainers.image.revision": ident["sha"],
            "org.opencontainers.image.version": ident["version"],
            "bansoko.run-id": ident["run_id"],
        }.items():
            args += ["--label", key + "=" + value]
        digest = registry_digest(ident["release_id"], hub_token())
        if digest is None:
            subprocess.run(args + [str(context)], env=env, check=True, cwd=ROOT)
            digest = decode_json((temp / "metadata.json").read_text())[
                "containerimage.digest"
            ]
            if registry_digest(ident["release_id"], hub_token()) != digest:
                fail("registry tag readback differs from BuildKit digest")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            fail("image digest artifact invalid")
        old_config = os.environ.get("DOCKER_CONFIG")
        os.environ["DOCKER_CONFIG"] = str(config)
        try:
            bootstrap = inspect_image(BUILD_IMAGE_REPOSITORY + "@" + digest, ident, temp)
        finally:
            if old_config is None:
                os.environ.pop("DOCKER_CONFIG", None)
            else:
                os.environ["DOCKER_CONFIG"] = old_config
        OUTPUT.mkdir(parents=True, exist_ok=True)
        handoff = dict(
            ident,
            image=BUILD_IMAGE_REPOSITORY,
            digest=digest,
            bootstrap=bootstrap,
        )
        (OUTPUT / "image-handoff.json").write_text(json.dumps(handoff, sort_keys=True))
        print("verified image", digest, bootstrap)


def publish(ident):
    handoff = decode_json((OUTPUT / "image-handoff.json").read_text())
    if (
        any(handoff.get(k) != v for k, v in ident.items())
        or handoff.get("image") != BUILD_IMAGE_REPOSITORY
    ):
        fail("cross-run/source image handoff rejected")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", handoff.get("digest", "")):
        fail("image digest artifact invalid")
    with tempfile.TemporaryDirectory(prefix="bansoko-sign-") as temp:
        temp = Path(temp)
        # Auth/readback from the actual registry must occur again before signing.
        config = temp / "config.json"
        config.write_text(
            json.dumps(
                {
                    "auths": {
                        HUB_DOCKER_AUTH_KEY: {
                            "auth": base64.b64encode(
                                (HUB_USER + ":" + required(HUB_TOKEN_ENV)).encode()
                            ).decode()
                        }
                    }
                }
            )
        )
        config.chmod(0o600)
        os.environ["DOCKER_CONFIG"] = str(temp)
        bootstrap = inspect_image(
            BUILD_IMAGE_REPOSITORY + "@" + handoff["digest"], ident, temp
        )
        if bootstrap != handoff["bootstrap"]:
            fail("handoff bootstrap mismatch")
        subprocess.run(
            ["pnpm", "--dir", "frontend", "install", "--frozen-lockfile"],
            cwd=ROOT,
            check=True,
        )
        subprocess.run(["pnpm", "--dir", "frontend", "build"], cwd=ROOT, check=True)
        env = dict(
            os.environ,
            BANSOKO_RELEASE_VERSION=ident["version"],
            BANSOKO_RELEASE_ID=ident["release_id"],
            BANSOKO_RELEASE_SERIES=release_series(),
            BANSOKO_RELEASE_SEQUENCE=str(ident["sequence"]),
            BANSOKO_RELEASE_CHANNEL=lane_of(ident)["manifest"],
            BANSOKO_RELEASE_BOOTSTRAP_MIN_VERSION=bootstrap,
            BANSOKO_BASE_IMAGE_MIN_VERSION="base-v1",
            BANSOKO_RELEASE_IMAGE_BOOTSTRAP_VERSION=bootstrap,
            BANSOKO_RELEASE_IMAGE_DIGEST=handoff["digest"],
            BANSOKO_RELEASE_OUTPUT_DIR=str(OUTPUT),
            SOURCE_DATE_EPOCH=run("git", "show", "-s", "--format=%ct", ident["sha"]),
        )
        subprocess.run(
            ["bash", "scripts/ci/build-release.sh"], cwd=ROOT, env=env, check=True
        )
        repeated = temp / "repeat-bundle"
        repeat_env = dict(env, BANSOKO_RELEASE_OUTPUT_DIR=str(repeated))
        subprocess.run(
            ["bash", "scripts/ci/build-release.sh"],
            cwd=ROOT,
            env=repeat_env,
            check=True,
        )
        for name in [
            "release-manifest.json",
            "embedded-update-v1.tar.gz",
            "sbom.spdx.json",
            "provenance.json",
            "bansoko-server-linux-amd64",
        ]:
            if (OUTPUT / name).read_bytes() != (repeated / name).read_bytes():
                fail("repeat bundle is not byte-identical: " + name)
        env.update(
            BANSOKO_RELEASE_MANIFEST=str(OUTPUT / "release-manifest.json"),
            BANSOKO_RELEASE_ARTIFACT=str(OUTPUT / "bansoko-server-linux-amd64"),
            BANSOKO_RELEASE_EMBEDDED_PAYLOAD=str(OUTPUT / "embedded-update-v1.tar.gz"),
        )
        subprocess.run(
            ["bash", "scripts/ci/check-release.sh"], cwd=ROOT, env=env, check=True
        )
        published_files = [
            "release-manifest.json",
            "embedded-update-v1.tar.gz",
            "sbom.spdx.json",
            "provenance.json",
        ]
        # The legacy package is unchanged. ARM64 has its own immutable namespace.
        image_ref = BUILD_IMAGE_REPOSITORY + "@" + handoff["digest"]
        verify_package_binary(OUTPUT / "embedded-update-v1.tar.gz", image_ref, ident, "amd64")
        arm = OUTPUT / "arm64"
        arm_env = dict(
            env, BANSOKO_RELEASE_OUTPUT_DIR=str(arm), BANSOKO_RELEASE_GOARCH="arm64",
            BANSOKO_RELEASE_IMAGE_PLATFORM="linux/arm64",
            BANSOKO_RELEASE_MANIFEST=str(arm / "release-manifest.json"),
            BANSOKO_RELEASE_ARTIFACT=str(arm / "bansoko-server-linux-arm64"),
            BANSOKO_RELEASE_EMBEDDED_PAYLOAD=str(arm / "embedded-update-v1.tar.gz"),
        )
        for script in ("build-release.sh", "check-release.sh"):
            subprocess.run(["bash", "scripts/ci/" + script], cwd=ROOT, env=arm_env, check=True)
        verify_package_binary(arm / "embedded-update-v1.tar.gz", image_ref, ident, "arm64")
        require_public_github(required(GITHUB_TOKEN_ENV))
        github_publish(ident, published_files)
        github_publish(ident, published_files, prefix="arm64/")
        # The same signature verification the signed files must survive, run
        # over the public copies: the bytes are read back from the raw host and
        # verified, not reused from the local build. These files were written
        # moments ago, so the readback waits out the raw host's five-minute
        # cache rather than treating a stale copy as a broken publication.
        readback = temp / "readback"
        readback.mkdir()
        for name in ["release-manifest.json", "embedded-update-v1.tar.gz"]:
            status, content = public_readback(
                github_file_url(ident["version"], name, branch_of(ident)),
                (OUTPUT / name).read_bytes(),
            )
            if status != 200:
                fail("github public readback failed")
            (readback / name).write_bytes(content)
        subprocess.run(
            [
                "go",
                "run",
                "./cmd/bansoko-release",
                "verify-embedded",
                "--manifest",
                str(readback / "release-manifest.json"),
                "--payload",
                str(readback / "embedded-update-v1.tar.gz"),
            ],
            cwd=ROOT,
            check=True,
        )
        (OUTPUT / "release-summary.json").write_text(
            json.dumps(
                dict(ident, digest=handoff["digest"], readback_verified=True),
                sort_keys=True,
            )
        )
        print("immutable package readback verified", ident["release_id"])


def public_fetch(url):
    """An unauthenticated GET of a raw-host file: exactly what an instance does.

    Only the raw host is allowed, and a redirect is a failure rather than
    something to follow — the whole point of publishing to raw.githubusercontent
    is that this URL answers 200 directly.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != urllib.parse.urlsplit(github_raw_base()).netloc:
        fail("unsafe public readback URL")
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=120) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError):
        fail("public readback network failure")


def public_readback(url, expected, deadline=420):
    """Read a just-written file back from the raw host, waiting out the CDN.

    The raw host fronts a CDN that keeps serving the previous file for its
    `cache-control: max-age=300` after the write, while the API already reports
    the new blob `sha`. Measured on a scratch repository: the commit landed at
    17:00:47Z and the raw host first returned the new document at 17:05:47Z,
    exactly 300 s, and remained on the old one for every request in between. The
    store is correct immediately; only this cache lags, so the readback waits
    rather than failing, and a genuinely wrong byte still fails at the deadline.
    420 s leaves margin over the measured 300 s.
    """
    deadline_at = time.monotonic() + deadline
    while True:
        status, body = public_fetch(url)
        if status == 200 and body == expected:
            return status, body
        if time.monotonic() >= deadline_at:
            return status, body
        time.sleep(15)


def git_blob_sha(content):
    """The object id GitHub reports for a file: sha1 over git's blob header.

    The contents API returns `sha` at every size, but only inlines base64
    `content` below 1 MB — an embedded payload is ~27 MB, so it comes back with
    `"encoding": "none"` and no content at all. Comparing the blob id is the
    size-independent identity, and it is also the compare-and-swap token.
    """
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def github_put_file(version, name, content, token, branch=BRANCH):
    """Write one immutable release file to the channel branch, refusing a rewrite.

    The contents API takes the current blob `sha` as the precondition, so a
    write only lands on the version this call read. An existing file with identical bytes is success
    (a re-run); different bytes for the same version is a refusal, which is
    where immutability comes from.
    """
    hosts = (urllib.parse.urlsplit(github_api_base()).netloc,)
    # The branch is a `ref` parameter, never a path segment: `.../contents/
    # <branch>/<path>` would create an ordinary directory named after the
    # branch, which no raw URL addresses.
    url = github_api_base() + "/repos/" + github_repository() + "/contents/" + version + "/" + name
    status, body = request(url + "?ref=" + branch, token, hosts=hosts)
    options = {
        "branch": branch,
        "content": base64.b64encode(content).decode(),
        "message": "Publish " + version + "/" + name,
    }
    if status == 200:
        if decode_json(body).get("sha") != git_blob_sha(content):
            fail("immutable release file conflict: " + version + "/" + name)
        return
    if status != 404:
        refused("immutable release file read", status, body)
    status, body = request(url, token, "PUT", options, hosts=hosts)
    if status not in (200, 201, 409):
        refused("immutable release file upload", status, body)
    status, body = request(url + "?ref=" + branch, token, hosts=hosts)
    if status != 200 or decode_json(body).get("sha") != git_blob_sha(content):
        fail("immutable release file readback mismatch: " + version + "/" + name)


def require_public_github(token):
    """Refuse to publish unless the channel can be proved publicly readable.

    raw.githubusercontent.com answers only anonymously, and it answers 404 for
    every path in a private repository. The update client always fetches
    anonymously — there is no credential surface — so a channel published into
    a private repository is unreachable by the instances it is published for,
    and the unauthenticated readback this lane requires cannot pass either.
    Unlike the earlier dual-destination arrangement there is no second channel
    to fall back to, so this is a hard failure rather than a skipped half.
    """
    status, body = request(
        github_api_base() + "/repos/" + github_repository(),
        token,
        hosts=(urllib.parse.urlsplit(github_api_base()).netloc,),
    )
    if status != 200:
        refused("github repository read", status, body)
    if decode_json(body).get("private") is not False:
        fail(
            "github destination unavailable: the repository is not public, and "
            "raw.githubusercontent.com answers 404 for every path in a private "
            "one, so the anonymous readback this lane requires cannot pass"
        )


def github_ensure_branch(token, branch=BRANCH):
    """Create the channel branch from main's tip when it does not exist yet.

    The contents API cannot write to a branch that is not there, and the first
    GitHub publication is also the first time this branch appears. An existing
    branch is left alone: if it is unreachable for another reason the write
    below still has to prove itself, so this only ever adds.
    """
    hosts = (urllib.parse.urlsplit(github_api_base()).netloc,)
    repository_url = github_api_base() + "/repos/" + github_repository()
    status, body = request(repository_url + "/branches/" + branch, token, hosts=hosts)
    if status == 200:
        return
    if status != 404:
        refused("channel branch read", status, body)
    status, body = request(
        repository_url + "/git/ref/heads/" + GITHUB_BASE_BRANCH, token, hosts=hosts
    )
    if status != 200:
        fail("channel base branch ref unavailable: HTTP " + str(status))
    sha = decode_json(body).get("object", {}).get("sha", "")
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        fail("channel base branch ref names no commit")
    status, body = request(
        repository_url + "/git/refs",
        token,
        "POST",
        {"ref": "refs/heads/" + branch, "sha": sha},
        hosts=hosts,
    )
    if status not in (201, 422):
        # 422 is a concurrent creation of the same branch, which is the state
        # this call wanted; anything else leaves the branch absent.
        refused("channel branch create", status, body)


def github_publish(ident, files, prefix=""):
    """Upload this version's immutable files and prove they are publicly readable."""
    token = required(GITHUB_TOKEN_ENV)
    branch = branch_of(ident)
    github_ensure_branch(token, branch)
    for name in files:
        github_put_file(prefix + ident["version"], name, (OUTPUT / prefix / name).read_bytes(), token, branch)
    # Read every file back from the raw host, unauthenticated: that is the
    # address an instance actually fetches, so a readback through the API would
    # prove less than this does.
    for name in files:
        expected = (OUTPUT / prefix / name).read_bytes()
        code, body = public_readback(github_file_url(prefix + ident["version"], name, branch), expected)
        if code != 200 or body != expected:
            fail("public readback failed: " + name)
    print("github release files published and publicly read back", ident["release_id"])


def channel_files(ident, temp, prefix=""):
    """Fetch this version's signed files and prove they name this event.

    The files are read from the public raw host — the address an instance
    actually fetches — not reused from the local build.
    """
    for name in ["release-manifest.json", "embedded-update-v1.tar.gz"]:
        status, body = public_fetch(github_file_url(prefix + ident["version"], name, branch_of(ident)))
        if status != 200:
            fail("channel github readback refused")
        (temp / name).write_bytes(body)
    manifest = decode_json((temp / "release-manifest.json").read_bytes())
    if any(
        manifest.get(field) != value
        for field, value in {
            "source_commit": ident["sha"],
            "release_id": ident["release_id"],
            "version": ident["version"],
            "release_sequence": ident["sequence"],
        }.items()
    ):
        fail("channel package identity differs from event")
    expected_arch = "arm64" if prefix else "amd64"
    segment = manifest.get("embedded_update", {})
    if (segment.get("platform"), segment.get("architecture")) != ("linux", expected_arch):
        fail("channel package does not target linux/" + expected_arch)


def channel(ident, prefix=""):
    with tempfile.TemporaryDirectory(prefix="bansoko-channel-") as temp:
        temp = Path(temp)
        channel_files(ident, temp, prefix)
        manifest_url = github_file_url(
            prefix + ident["version"], "release-manifest.json", branch_of(ident)
        )
        candidate = temp / "candidate.json"
        run(
            "go",
            "run",
            "./cmd/bansoko-release",
            "channel-write",
            "--manifest",
            str(temp / "release-manifest.json"),
            "--payload",
            str(temp / "embedded-update-v1.tar.gz"),
            "--manifest-url",
            manifest_url,
            "--channel",
            lane_of(ident)["discovery"],
            "--expect-release-sequence",
            str(ident["sequence"]),
            "--output",
            str(candidate),
        )
        require_public_github(required(GITHUB_TOKEN_ENV))
        github_channel(candidate, ident, temp, prefix)


def advance_channels(ident):
    channel(ident, "arm64/")
    channel(ident)


def github_content_bytes(info, token):
    """The committed bytes behind a contents-API entry, at any size.

    Below 1 MB the entry carries base64 `content`; above it the entry carries
    `"encoding": "none"` and no content at all. The git blob API answers at
    every size, so it is the fallback rather than a size assumption.
    """
    content = info.get("content") or ""
    if info.get("encoding") == "base64" and content:
        return base64.b64decode(content)
    status, body = request(
        github_api_base() + "/repos/" + github_repository() + "/git/blobs/" + info["sha"],
        token,
        hosts=(urllib.parse.urlsplit(github_api_base()).netloc,),
    )
    if status != 200:
        refused("github blob read", status, body)
    return base64.b64decode(decode_json(body)["content"])


def github_channel(candidate, ident, temp, prefix=""):
    """Advance the channel branch blob with the blob sha as its precondition.

    The read returns the sha the write must still find. The readback afterwards
    is unauthenticated against the raw host, because that is the URL an
    instance uses.
    """
    token = required(GITHUB_TOKEN_ENV)
    hosts = (urllib.parse.urlsplit(github_api_base()).netloc,)
    branch = branch_of(ident)
    url = github_content_url(prefix)
    status, body = request(url + "?ref=" + branch, token, hosts=hosts)
    options = {
        "branch": branch,
        "content": base64.b64encode(candidate.read_bytes()).decode(),
        "message": "Advance channel to " + ident["release_id"],
    }
    published = temp / "github-published.json"
    if status == 200:
        info = decode_json(body)
        published.write_bytes(github_content_bytes(info, token))
        options["sha"] = info["sha"]
        if published.read_bytes() == candidate.read_bytes():
            expected = candidate.read_bytes()
            code, raw = public_readback(github_raw_url(prefix + "channel-v1.json", branch), expected)
            if code != 200 or raw != expected:
                fail("identical github channel raw readback mismatch")
            print("github channel already identical and raw readback verified")
            return
    elif status == 404:
        branch_status, branch_body = request(
            github_api_base() + "/repos/" + github_repository() + "/branches/" + branch,
            token,
            hosts=hosts,
        )
        if branch_status != 200:
            refused("github channel branch read", branch_status, branch_body)
    else:
        refused("github channel read", status, body)
    run(
        "go",
        "run",
        "./cmd/bansoko-release",
        "channel-gate",
        "--published",
        str(published) if published.exists() else "",
        "--candidate",
        str(candidate),
        "--lane",
        ident.get("lane", "stable"),
    )
    # PUT creates the file when it is absent and updates it when `sha` names the
    # blob that was just read; the contents API has no POST form (a POST there
    # answers 404), so the method is always PUT and `sha` carries the
    # compare-and-swap.
    status, body = request(url, token, "PUT", options, hosts=hosts)
    if status not in (200, 201):
        refused("github channel conditional write", status, body)
    expected = candidate.read_bytes()
    code, raw = public_readback(github_raw_url(prefix + "channel-v1.json", branch), expected)
    if code != 200 or raw != expected:
        fail("github channel raw readback mismatch")
    (temp / "github-raw.json").write_bytes(raw)
    run(
        "go",
        "run",
        "./cmd/bansoko-release",
        "channel-verify",
        "--document",
        str(temp / "github-raw.json"),
    )
    print("github channel conditional write/readback verified", ident["release_id"])


STABLE_MODES = {
    "freeze": lambda _: None,
    "preflight": preflight,
    "image": image,
    "publish": publish,
    "channel": advance_channels,
    "github-release": github_release,
}
# The test lane has no GitHub Release: a test build is not a release.
TEST_MODES = {
    "test-freeze": lambda _: None,
    "test-preflight": preflight,
    "test-image": image,
    "test-publish": publish,
    "test-channel": advance_channels,
}


def dispatch(mode):
    """Bind a mode to its lane before any identity is read."""
    if mode in STABLE_MODES:
        return "stable", STABLE_MODES[mode]
    if mode in TEST_MODES:
        return "test", TEST_MODES[mode]
    fail("unknown release mode")


def identity_output(lane):
    payload = json.dumps(release_identity(identity(lane)), separators=(",", ":"))
    with open(required("GITHUB_OUTPUT"), "a") as output:
        print("identity=" + payload, file=output)


def verify_package_binary(path, ref, ident, arch):
    with tempfile.TemporaryDirectory(prefix="bansoko-payload-readback-") as temp:
        subprocess.run(["tar", "-xzf", str(path), "-C", temp, "bansoko-server"], check=True)
        exe = Path(temp) / "bansoko-server"
        raw = run("docker", "run", "--rm", "--platform", "linux/" + arch,
                  "--mount", f"type=bind,src={exe},dst=/release-server,readonly",
                  "--entrypoint", "/release-server", ref, "version", "--json")
        verify_binary_identity(raw, ident, arch)


if __name__ == "__main__":
    try:
        mode = sys.argv[1] if len(sys.argv) > 1 else ""
        lane, step = dispatch(mode)
        if mode in ("freeze", "test-freeze"):
            identity_output(lane)
        else:
            step(frozen_identity(lane))
    except (
        RuntimeError,
        ValueError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
    ) as error:
        # Never dump requests, credentials or arbitrary server response bodies.
        print(
            "ERROR: release refused:",
            type(error).__name__,
            str(error)
            if isinstance(error, RuntimeError)
            else "operation failed; inspect non-secret build log",
            file=sys.stderr,
        )
        sys.exit(1)
