#!/usr/bin/env python3
"""Independent refusal tests invoke the real publisher, not a duplicated policy."""

import base64
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "release", Path(__file__).with_name("ci-release.py")
)
assert spec and spec.loader
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.gates = {
            x: {"result": "success"}
            for x in [
                "contract-boundary",
                "go-unit-static",
                "frontend-quality",
                "postgres-integration-shard-1",
                "postgres-integration-shard-2",
                "postgres-integration-shard-3",
                "qb-real-chain",
                "fixture-browser",
            ]
        }
        # The one repository identity the publisher still reads from the
        # environment is the repository the workflow runs in; the image
        # repository is a pinned constant, not configuration.
        self.destination = {"GITHUB_REPOSITORY": "gh-owner/gh-repo"}
        destination = patch.dict(os.environ, self.destination)
        destination.start()
        self.addCleanup(destination.stop)
        self.env = {
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/tags/v0.1.0",
            "GITHUB_SHA": self.sha,
            "GITHUB_RUN_ID": "71",
            "GITHUB_RUN_NUMBER": "53",
            "BANSOKO_RELEASE_REF_PROTECTED": "true",
            "BANSOKO_REQUIRED_RESULTS": json.dumps(self.gates),
            **self.destination,
        }

    def test_single_destination_constants_are_pinned(self):
        # One destination (GitHub) and one registry (Docker Hub), named in the
        # open: the repository and image path are public values, and carrying
        # them as secrets would only mask them in the log for no gain. The
        # published manifest names the image path the digest was pulled from, so
        # drift here breaks the pull on every deployed instance at once — the
        # pin is the contract.
        self.assertEqual(release.GITHUB_TOKEN_ENV, "BANSOKO_RELEASE_GITHUB_TOKEN")
        # The build repository is where this publisher pushes, inspects and
        # records the single-arch image; the release repository stays the one
        # users pull from. A manifest digest that names the wrong repository
        # cannot be pulled by any deployment.
        self.assertEqual(release.BUILD_IMAGE_REPOSITORY, "docker.io/wangkayu/bansoko-builds")
        self.assertEqual(release.BUILD_IMAGE_PATH, "wangkayu/bansoko-builds")
        self.assertTrue(
            release.BUILD_IMAGE_REPOSITORY.endswith("/" + release.BUILD_IMAGE_PATH)
        )
        self.assertEqual(release.HUB_REGISTRY_HOST, "index.docker.io")
        self.assertEqual(release.HUB_AUTH_URL, "https://auth.docker.io/token")
        # The docker CLI exchanges this static-login key for a registry token
        # exactly like hub_token(); the two halves must never drift.
        self.assertEqual(release.HUB_DOCKER_AUTH_KEY, "https://index.docker.io/v1/")
        self.assertEqual(release.HUB_USER, "wangkayu")
        self.assertEqual(release.HUB_TOKEN_ENV, "DOCKERHUB_TOKEN")

    def test_refused_names_the_servers_own_reason(self):
        # A refusal quotes the server's message when the body carries one, and
        # a body that is not JSON contributes nothing instead of hiding the
        # status behind a parse error.
        with self.assertRaises(RuntimeError) as caught:
            release.refused("github blob read", 403, json.dumps(
                {"message": "Resource not accessible by integration"}
            ).encode())
        self.assertEqual(
            str(caught.exception),
            "github blob read refused: HTTP 403: "
            "Resource not accessible by integration",
        )
        with self.assertRaises(RuntimeError) as caught:
            release.refused("github blob read", 502, b"<html>Bad Gateway</html>")
        self.assertEqual(str(caught.exception), "github blob read refused: HTTP 502")
        with self.assertRaises(RuntimeError) as caught:
            release.refused("registry read", 500, None)
        self.assertEqual(str(caught.exception), "registry read refused: HTTP 500")
        with self.assertRaises(RuntimeError) as caught:
            release.refused("github blob read", 403, json.dumps(
                {"message": "x" * 400}
            ).encode())
        self.assertTrue(str(caught.exception).endswith("x" * 200))
        self.assertFalse(str(caught.exception).endswith("x" * 201))

    def test_github_repository_is_validated(self):
        # The channel is addressed with the repository the workflow runs in; a
        # malformed value must be refused, never guessed around.
        self.assertEqual(release.github_repository(), "gh-owner/gh-repo")
        for value in [
            "",
            "owner",
            "owner/repo/extra",
            "own er/repo",
            "owner//repo",
            "/repo",
            "owner/",
        ]:
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"GITHUB_REPOSITORY": value}),
                self.assertRaises(RuntimeError),
            ):
                release.github_repository()
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaises(RuntimeError),
        ):
            release.github_repository()

    def test_event_identity_and_each_gate(self):
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(release, "run", side_effect=[self.sha, ""]),
        ):
            ident = release.identity()
            self.assertEqual(ident["release_id"], "v0.1.0")
            self.assertEqual(ident["version"], "0.1.0")
        for name in self.gates:
            for state in ["failure", "skipped", "cancelled", "missing"]:
                gates = dict(self.gates, **{name: {"result": state}})
                with (
                    self.subTest(name=name, state=state),
                    patch.dict(
                        os.environ,
                        dict(self.env, BANSOKO_REQUIRED_RESULTS=json.dumps(gates)),
                        clear=True,
                    ),
                    patch.object(release, "run", side_effect=[self.sha, ""]),
                    self.assertRaises(RuntimeError),
                ):
                    release.identity()
        # The formal lane publishes only from a plain vX.Y.Z tag; a main push
        # belongs to the test lane.
        refs = [
            "refs/heads/main",
            "refs/heads/v0.1.0",
            "refs/tags/0.1.0",
            "refs/tags/v0.1",
            "refs/tags/v0.1.0-rc.1",
            "refs/tags/v0.1.0+build",
            "refs/tags/v01.0.0",
            "refs/tags/v0.1.0/x",
            "",
        ]
        for key, value in [("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_EVENT_NAME", "workflow_dispatch")] + [
            ("GITHUB_REF", ref) for ref in refs
        ] + [
            ("BANSOKO_RELEASE_REF_PROTECTED", "false"),
            ("GITHUB_SHA", "invalid"),
        ]:
            with (
                self.subTest(key=key, value=value),
                patch.dict(os.environ, dict(self.env, **{key: value}), clear=True),
                patch.object(release, "run", side_effect=[self.sha, ""]),
                self.assertRaises(RuntimeError),
            ):
                release.identity()
        with (
            patch.dict(os.environ, dict(self.env, GITHUB_REF="refs/tags/v12.3.40"), clear=True),
            patch.object(release, "run", side_effect=[self.sha, ""]),
        ):
            ident = release.identity()
            self.assertEqual((ident["version"], ident["release_id"], ident["sequence"]), ("12.3.40", "v12.3.40", 53))
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(release, "run", return_value="b" * 40),
            self.assertRaises(RuntimeError),
        ):
            release.identity()

    def test_hub_token_is_scoped_and_fails_closed(self):
        # index.docker.io answers only Bearer tokens minted by its auth realm,
        # and the mint must be scoped to exactly this image repository: the
        # token cannot touch another namespace even if it leaks. No network may
        # happen without the static credential.
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(release.urllib.request, "build_opener") as opener,
        ):
            with self.assertRaises(RuntimeError):
                release.hub_token()
            opener.assert_not_called()
        with (
            patch.dict(os.environ, {"DOCKERHUB_TOKEN": "hub-static"}),
            patch.object(release.urllib.request, "build_opener") as opener,
        ):
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps({"token": "jwt"}).encode()
            self.assertEqual(release.hub_token(), "jwt")
            req = opener.return_value.open.call_args.args[0]
            self.assertTrue(req.full_url.startswith(release.HUB_AUTH_URL + "?"))
            self.assertIn("service=registry.docker.io", req.full_url)
            self.assertIn(
                "scope=repository%3Awangkayu%2Fbansoko-builds%3Apull%2Cpush",
                req.full_url,
            )
            self.assertEqual(
                req.get_header("Authorization"),
                "Basic " + base64.b64encode(b"wangkayu:hub-static").decode(),
            )
            # An empty token is a refusal, not a None handed to Bearer.
            response.read.return_value = json.dumps({"token": ""}).encode()
            with self.assertRaises(RuntimeError):
                release.hub_token()
            error = urllib.error.HTTPError(
                release.HUB_AUTH_URL, 401, "refused", Message(), None
            )
            opener.return_value.open.side_effect = error
            with self.assertRaises(RuntimeError):
                release.hub_token()

    def test_registry_authenticated_absence_and_refusals(self):
        for code in [401, 403, 500, 302, 404]:
            error = urllib.error.HTTPError(
                "https://index.docker.io/", code, "refused", Message(), None
            )
            with patch.object(release.urllib.request, "build_opener") as opener:
                opener.return_value.open.side_effect = error
                if code == 404:
                    self.assertIsNone(
                        release.registry_digest("v0.1.0", "sentinel")
                    )
                else:
                    with self.assertRaises(RuntimeError):
                        release.registry_digest("v0.1.0", "sentinel")
        body = b"registry-manifest"
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        with patch.object(release.urllib.request, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = body
            response.headers = {"Docker-Content-Digest": digest}
            self.assertEqual(
                release.registry_digest("v0.1.0", "sentinel"), digest
            )
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(
                req.full_url,
                "https://" + release.HUB_REGISTRY_HOST
                + "/v2/" + release.BUILD_IMAGE_PATH + "/manifests/v0.1.0",
            )
            self.assertEqual(req.get_header("Authorization"), "Bearer sentinel")
            self.assertIn(
                "application/vnd.oci.image.index.v1+json", req.get_header("Accept")
            )
            response.headers = {"Docker-Content-Digest": "sha256:" + "0" * 64}
            with self.assertRaises(RuntimeError):
                release.registry_digest("v0.1.0", "sentinel")

    def test_cross_run_handoff_refuses_before_effects(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            (p / "image-handoff.json").write_text(
                json.dumps({"sha": self.sha, "run_id": "old"})
            )
            with (
                patch.object(release, "OUTPUT", p),
                patch.object(release, "inspect_image") as inspect,
                patch.object(release, "request") as request,
            ):
                with self.assertRaises(RuntimeError):
                    release.publish({"sha": self.sha, "run_id": "71"})
                inspect.assert_not_called()
                request.assert_not_called()

    def test_handoff_naming_a_foreign_image_is_refused_before_effects(self):
        # The manifest may only ever name the Hub repository. A handoff left
        # over from the retired dual-destination arrangement — or any other
        # registry — must stop the run before a byte is published.
        ident = {
            "sha": self.sha,
            "run_id": "71",
            "sequence": 53,
            "version": "0.1.0",
            "release_id": "v0.1.0",
        }
        handoff = dict(
            ident,
            image="registry.example.test/owner/bansoko",
            digest="sha256:" + "1" * 64,
        )
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            (p / "image-handoff.json").write_text(json.dumps(handoff))
            with (
                patch.object(release, "OUTPUT", p),
                patch.object(release, "inspect_image") as inspect,
                patch.object(release, "request") as request,
            ):
                with self.assertRaises(RuntimeError):
                    release.publish(ident)
                inspect.assert_not_called()
                request.assert_not_called()

    def test_unsafe_url_has_no_request(self):
        for url in [
            "http://example.test/x",
            "https://outside.invalid/x",
            "https://secret@example.test/x",
            "https://example.test/x#secret",
        ]:
            with patch.object(release.urllib.request, "build_opener") as opener:
                with self.assertRaises(RuntimeError):
                    release.request(url, "sentinel")
                opener.assert_not_called()

    def test_the_baked_lane_is_the_branch_the_publisher_writes(self):
        # The image names a lane; the client turns that lane into this
        # repository's channel branch (internal/update/application/lane.go,
        # pinned by image_defaults_test.go). The publisher writes the stable
        # branch from the same lane name, so the two must name one branch:
        # drift would publish every release outside the branch instances read.
        dockerfile = (release.ROOT / "Dockerfile").read_text()
        baked = [
            line.split("=", 1)[1].rstrip("\\").strip()
            for line in dockerfile.splitlines()
            if line.lstrip().startswith("BANSOKO_UPDATE_LANE=")
        ]
        self.assertEqual(len(baked), 1, "the image must bake exactly one update lane")
        self.assertEqual(baked[0], "stable")
        self.assertEqual(release.lane_of({"lane": baked[0]})["branch"], release.BRANCH)
        self.assertNotIn("BANSOKO_UPDATE_CHANNEL_URL", dockerfile)

    def test_github_addresses_avoid_the_redirect_and_query(self):
        # The image bakes github.com/<o>/<r>/raw/..., which is a cross-host 302,
        # and release assets, which are a 302 with a signed query. The update
        # client refuses both, so the published address must be neither.
        raw = release.github_raw_url("channel-v1.json")
        self.assertEqual(
            raw,
            "https://raw.githubusercontent.com/gh-owner/gh-repo/update-channel/channel-v1.json",
        )
        asset = release.github_file_url("0.1.0", "release-manifest.json")
        self.assertEqual(
            asset,
            "https://raw.githubusercontent.com/gh-owner/gh-repo/update-channel/"
            "0.1.0/release-manifest.json",
        )
        for url in (raw, asset):
            parsed = release.urllib.parse.urlsplit(url)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "raw.githubusercontent.com")
            # The client's fences: no query, no userinfo, no fragment.
            self.assertEqual(parsed.query, "")
            self.assertEqual(parsed.username, None)
            self.assertEqual(parsed.fragment, "")

    def test_request_host_allowlist_is_explicit(self):
        # The default allowlist is exactly the GitHub API host: a raw-host,
        # registry or arbitrary URL never goes out through request() (those
        # callers build their own requests), and a declared host still refuses
        # a near miss.
        with patch.object(release.urllib.request, "build_opener") as opener:
            release.request("https://api.github.com/x", "sentinel")
            self.assertTrue(opener.return_value.open.called)
        for url in [
            "https://raw.githubusercontent.com/o/r/f",
            "https://index.docker.io/v2/wangkayu/bansoko/manifests/x",
            "https://evil.example.test/x",
        ]:
            with patch.object(release.urllib.request, "build_opener") as opener:
                with self.assertRaises(RuntimeError):
                    release.request(url, "sentinel")
                opener.assert_not_called()
            with patch.object(release.urllib.request, "build_opener") as opener:
                with self.assertRaises(RuntimeError):
                    # A declared host is not a licence to drop the other fences.
                    release.request(
                        "https://api.github.com/x#frag",
                        "sentinel",
                        hosts=("api.github.com",),
                    )
                opener.assert_not_called()

    def test_public_readback_refuses_a_redirect(self):
        # A 302 here would mean the published address is not the one an instance
        # can use, which is the whole reason the channel moved to raw.
        with patch.object(
            release.urllib.request, "build_opener"
        ) as opener:
            with self.assertRaises(RuntimeError):
                release.public_fetch("https://github.com/owner/repo/raw/x.json")
            opener.assert_not_called()

    def test_readback_waits_out_the_raw_host_cache(self):
        # Measured: raw serves `cache-control: max-age=300`, and 160 s after a
        # commit it still returned the previous document while the API already
        # reported the new blob sha. A stale 200 is therefore not a broken
        # publication; it is the CDN, and the readback must wait for it.
        calls = []
        def fetch(url):
            calls.append(url)
            return (200, b"old") if len(calls) < 3 else (200, b"new")
        with (
            patch.object(release, "public_fetch", side_effect=fetch),
            patch.object(release.time, "sleep"),
        ):
            status, body = release.public_readback("https://raw.githubusercontent.com/o/r/b/f", b"new")
        self.assertEqual((status, body), (200, b"new"))
        self.assertEqual(len(calls), 3, "a stale 200 must be retried, not accepted")
        # A wrong byte still fails once the deadline passes: the wait is bounded.
        with (
            patch.object(release, "public_fetch", return_value=(200, b"wrong")),
            patch.object(release.time, "sleep"),
            patch.object(release.time, "monotonic", side_effect=[0, 0, 10_000]),
        ):
            status, body = release.public_readback("https://raw.githubusercontent.com/o/r/b/f", b"new")
        self.assertEqual(body, b"wrong")
        # And a fetch that never reaches 200 terminates rather than looping.
        with (
            patch.object(release, "public_fetch", return_value=(404, b"")),
            patch.object(release.time, "sleep"),
            patch.object(release.time, "monotonic", side_effect=[0, 0, 10_000]),
        ):
            status, _ = release.public_readback("https://raw.githubusercontent.com/o/r/b/f", b"new")
        self.assertEqual(status, 404)

    def test_channel_branch_is_created_only_when_absent(self):
        hosts = ("api.github.com",)
        existing = [(200, b"{}")]
        with patch.object(release, "request", side_effect=existing) as request:
            release.github_ensure_branch("sentinel")
            # An existing branch is never re-created or moved.
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[0], "https://api.github.com/repos/gh-owner/gh-repo/branches/update-channel")
        created = [
            (404, b""),
            (200, json.dumps({"object": {"sha": self.sha}}).encode()),
            (201, b"{}"),
        ]
        with patch.object(release, "request", side_effect=created) as request:
            release.github_ensure_branch("sentinel")
            create = request.call_args_list[2]
            self.assertEqual(create.args[2], "POST")
            self.assertEqual(create.args[3]["ref"], "refs/heads/update-channel")
            self.assertEqual(create.args[3]["sha"], self.sha)
            # The API host is still declared, not inferred from the call site.
            self.assertEqual(create.kwargs["hosts"], hosts)
        # A refused creation must not fall through to a publish that would then
        # fail on a missing branch with a misleading error.
        with (
            patch.object(
                release,
                "request",
                side_effect=[
                    (404, b""),
                    (200, json.dumps({"object": {"sha": self.sha}}).encode()),
                    (403, b""),
                ],
            ),
            self.assertRaises(RuntimeError),
        ):
            release.github_ensure_branch("sentinel")
        # A base ref with no commit cannot start a branch.
        with (
            patch.object(release, "request", side_effect=[(404, b""), (200, b"{}")]),
            self.assertRaises(RuntimeError),
        ):
            release.github_ensure_branch("sentinel")
        # An unreadable branch state is a refusal, not an assumption of absence.
        with (
            patch.object(release, "request", side_effect=[(403, b"")]),
            self.assertRaises(RuntimeError),
        ):
            release.github_ensure_branch("sentinel")

    def test_channel_bytes_are_read_at_any_size(self):
        # The channel document is small today, but a reader that assumes inline
        # base64 stops working the moment it crosses 1 MB — the same defect that
        # broke the payload readback. Above that size the blob API answers.
        payload = b'{"sequence":7}'
        info = {"sha": "a" * 40, "encoding": "base64",
                "content": base64.b64encode(payload).decode()}
        with patch.object(release, "request") as request:
            self.assertEqual(release.github_content_bytes(info, "sentinel"), payload)
            request.assert_not_called()
        info = {"sha": "b" * 40, "encoding": "none", "content": ""}
        with patch.object(
            release,
            "request",
            return_value=(200, json.dumps({"content": base64.b64encode(payload).decode()}).encode()),
        ) as request:
            self.assertEqual(release.github_content_bytes(info, "sentinel"), payload)
            self.assertIn("/git/blobs/" + "b" * 40, request.call_args.args[0])
        with (
            patch.object(release, "request", return_value=(403, b"")),
            self.assertRaises(RuntimeError),
        ):
            release.github_content_bytes(info, "sentinel")

    def test_immutable_files_are_compared_by_blob_sha_not_inline_content(self):
        # Above 1 MB the contents API returns `"encoding": "none"` with an empty
        # `content`, and the embedded payload is ~27 MB, so a comparison against
        # inline base64 would fail on every real publication. `sha` is the git
        # blob id and is present at every size.
        payload = b"x" * 2_000_000
        blob = release.git_blob_sha(payload)
        existing = (200, json.dumps({"sha": blob, "encoding": "none", "content": ""}).encode())
        with patch.object(release, "request", side_effect=[existing]) as request:
            release.github_put_file("0.1.0", "embedded-update-v1.tar.gz", payload, "sentinel")
            # Identical bytes are a successful re-run: no write at all.
            self.assertEqual(request.call_count, 1)
        # The read the sha is compared against must be pinned to the branch.
        self.assertIn("?ref=update-channel", request.call_args.args[0])
        # Different bytes for the same version is the immutability refusal.
        with (
            patch.object(
                release,
                "request",
                side_effect=[(200, json.dumps({"sha": "f" * 40}).encode())],
            ),
            self.assertRaises(RuntimeError),
        ):
            release.github_put_file("0.1.0", "embedded-update-v1.tar.gz", payload, "sentinel")

    def test_immutable_write_is_proved_by_the_readback_after_it(self):
        # A refused or ambiguous PUT must never be reported as published. The
        # readback after the write is what makes a lying status harmless: 409 is
        # a concurrent write only if the readback shows these exact bytes.
        payload = b"immutable-payload"
        blob = release.git_blob_sha(payload)
        proven = (200, json.dumps({"sha": blob}).encode())
        with patch.object(
            release, "request", side_effect=[(404, b""), (201, b""), proven]
        ) as request:
            release.github_put_file("0.1.0", "release-manifest.json", payload, "sentinel")
            self.assertEqual(request.call_count, 3)
        with patch.object(
            release, "request", side_effect=[(404, b""), (409, b""), proven]
        ):
            release.github_put_file("0.1.0", "release-manifest.json", payload, "sentinel")
        with (
            patch.object(
                release,
                "request",
                side_effect=[(404, b""), (409, b""), (200, json.dumps({"sha": "f" * 40}).encode())],
            ),
            self.assertRaises(RuntimeError),
        ):
            release.github_put_file("0.1.0", "release-manifest.json", payload, "sentinel")
        with (
            patch.object(release, "request", side_effect=[(404, b""), (503, b"")]),
            self.assertRaises(RuntimeError),
        ):
            release.github_put_file("0.1.0", "release-manifest.json", payload, "sentinel")

    def test_git_blob_sha_matches_gits_object_id(self):
        # Anchor the identity against a value git itself computes, so the helper
        # cannot drift into "some hash of the bytes".
        self.assertEqual(
            release.git_blob_sha(b"hello\n"),
            "ce013625030ba8dba906f756967f9e9ca394464a",
        )
        self.assertEqual(release.git_blob_sha(b""), "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")

    def test_channel_creation_uses_put_because_the_contents_api_has_no_post(self):
        # A POST to /contents/{path} answers 404 on GitHub: creating a file is a
        # PUT without `sha`. The first GitHub publication is also the first time
        # channel-v1.json exists, so this is the path every fresh repository
        # takes.
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            candidate = temp / "candidate.json"
            candidate.write_bytes(b'{"signed":true}')
            with (
                patch.object(
                    release,
                    "request",
                    # channel read 404 (absent) → branch probe 200 → the PUT
                    side_effect=[(404, b""), (200, b"{}"), (201, b"{}")],
                ) as request,
                patch.object(release, "public_fetch", side_effect=[(200, candidate.read_bytes())]),
                patch.object(release, "run"),
                patch.dict(os.environ, {"BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel"}),
            ):
                release.github_channel(candidate, {"release_id": "test.53"}, temp)
            write = [call for call in request.call_args_list if call.args[2:3] == ("PUT",)]
            self.assertEqual(len(write), 1, "channel creation must be a PUT")
            self.assertNotIn("sha", write[0].args[3])

    def test_github_channel_swaps_the_blob_with_the_read_sha(self):
        # The channel advance is a compare-and-swap: the write carries the sha
        # the read returned, so a concurrent advance between read and write is
        # refused by the API instead of silently landing on a stale base.
        ident = {"release_id": "v0.1.0"}
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            candidate = temp / "candidate.json"
            candidate.write_bytes(b'{"sequence":53}')
            old = b'{"sequence":52}'
            info = {
                "sha": "c" * 40,
                "encoding": "base64",
                "content": base64.b64encode(old).decode(),
            }
            with (
                patch.object(
                    release,
                    "request",
                    side_effect=[(200, json.dumps(info).encode()), (200, b"{}")],
                ) as request,
                patch.object(release, "public_fetch", side_effect=[(200, candidate.read_bytes())]),
                patch.object(release, "run"),
                patch.dict(os.environ, {"BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel"}),
            ):
                release.github_channel(candidate, ident, temp)
            put = [call for call in request.call_args_list if call.args[2:3] == ("PUT",)]
            self.assertEqual(len(put), 1)
            self.assertEqual(put[0].args[3]["sha"], "c" * 40)
            self.assertEqual(put[0].args[3]["branch"], "update-channel")

    def test_github_channel_identical_advance_proves_the_raw_host_and_stops(self):
        # A re-run that would write the same document must not consume the
        # compare-and-swap: it proves the raw host already serves these bytes
        # and stops without a write. The raw host lagging behind is still a
        # failure once the deadline passes — the fast path is proof, not intent.
        ident = {"release_id": "v0.1.0"}
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            candidate = temp / "candidate.json"
            candidate.write_bytes(b'{"sequence":53}')
            info = {
                "sha": release.git_blob_sha(candidate.read_bytes()),
                "encoding": "base64",
                "content": base64.b64encode(candidate.read_bytes()).decode(),
            }
            with (
                patch.object(
                    release, "request", side_effect=[(200, json.dumps(info).encode())]
                ) as request,
                patch.object(release, "public_fetch", side_effect=[(200, candidate.read_bytes())]),
                patch.object(release, "run"),
                patch.dict(os.environ, {"BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel"}),
            ):
                release.github_channel(candidate, ident, temp)
            self.assertEqual(request.call_count, 1, "identical bytes must not write")
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            candidate = temp / "candidate.json"
            candidate.write_bytes(b'{"sequence":53}')
            with (
                patch.object(
                    release, "request", side_effect=[(200, json.dumps(info).encode())]
                ),
                patch.object(release, "public_fetch", return_value=(200, b'{"sequence":52}')),
                patch.object(release.time, "sleep"),
                patch.object(release.time, "monotonic", side_effect=[0, 0, 10_000]),
                patch.dict(os.environ, {"BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel"}),
                self.assertRaises(RuntimeError),
            ):
                release.github_channel(candidate, ident, temp)

    def test_require_public_github_fail_closed(self):
        # There is no second channel to fall back to: raw.githubusercontent
        # answers 404 for every path in a private repository, and instances
        # fetch anonymously, so a private repository is unreachable by
        # construction. The absence of the flag is also a refusal, not an
        # assumption of public.
        with patch.object(
            release, "request", return_value=(200, json.dumps({"private": True}).encode())
        ) as request:
            with self.assertRaises(RuntimeError):
                release.require_public_github("sentinel")
            self.assertIn("/repos/gh-owner/gh-repo", request.call_args.args[0])
        with patch.object(
            release, "request", return_value=(200, json.dumps({"private": False}).encode())
        ):
            release.require_public_github("sentinel")
        for body in [b"{}", json.dumps({"private": None}).encode()]:
            with (
                self.subTest(body=body),
                patch.object(release, "request", return_value=(200, body)),
                self.assertRaises(RuntimeError),
            ):
                release.require_public_github("sentinel")
        with (
            patch.object(release, "request", return_value=(403, b"")),
            self.assertRaises(RuntimeError),
        ):
            release.require_public_github("sentinel")

    def test_channel_refuses_a_private_repository_before_any_write(self):
        # The public check is the last gate before the write, and it must stay
        # ahead of it: a private repository never sees a channel attempt.
        ident = {
            "sha": self.sha,
            "run_id": "71",
            "sequence": 53,
            "version": "0.1.0",
            "release_id": "v0.1.0",
        }
        manifest = json.dumps(
            {
                "source_commit": ident["sha"],
                "release_id": ident["release_id"],
                "version": ident["version"],
                "release_sequence": ident["sequence"],
                "embedded_update": {"platform": "linux", "architecture": "amd64"},
            }
        ).encode()

        def command(*args, **kwargs):
            if "channel-write" in args:
                Path(args[args.index("--output") + 1]).write_bytes(b'{"signed":true}')
            return ""

        with (
            patch.object(
                release,
                "public_fetch",
                side_effect=[(200, manifest), (200, b"payload")],
            ),
            patch.object(release, "run", side_effect=command),
            patch.object(
                release, "require_public_github", side_effect=RuntimeError("private")
            ) as guard,
            patch.object(release, "github_channel") as write,
            patch.dict(os.environ, {"BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel"}),
            self.assertRaises(RuntimeError),
        ):
            release.channel(ident)
        guard.assert_called_once()
        write.assert_not_called()

    def test_the_channel_names_the_formal_stable_channel(self):
        ident = {"sha": self.sha, "run_id": "71", "sequence": 53, "version": "0.1.0", "release_id": "v0.1.0"}
        seen = []

        def command(*args, **kwargs):
            seen.append(args)
            if "channel-write" in args:
                Path(args[args.index("--output") + 1]).write_bytes(b'{"signed":true}')
            return ""

        with (
            patch.object(release, "channel_files"),
            patch.object(release, "run", side_effect=command),
            patch.object(release, "require_public_github"),
            patch.object(release, "github_channel"),
            patch.dict(os.environ, {"BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel"}),
        ):
            release.channel(ident)
        write = next(args for args in seen if "channel-write" in args)
        self.assertEqual(write[write.index("--channel") + 1], "stable")
        self.assertEqual(write[write.index("--expect-release-sequence") + 1], "53")


class TestLaneTests(unittest.TestCase):
    """A main push publishes a prerelease to its own channel branch."""

    def setUp(self):
        self.sha = "a" * 40
        self.gates = {
            x: {"result": "success"}
            for x in [
                "contract-boundary",
                "go-unit-static",
                "frontend-quality",
                "postgres-integration-shard-1",
                "postgres-integration-shard-2",
                "postgres-integration-shard-3",
                "qb-real-chain",
                "fixture-browser",
            ]
        }
        self.env = {
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": self.sha,
            "GITHUB_RUN_ID": "71",
            "GITHUB_RUN_NUMBER": "130",
            "BANSOKO_RELEASE_REF_PROTECTED": "true",
            "BANSOKO_REQUIRED_RESULTS": json.dumps(self.gates),
            "GITHUB_REPOSITORY": "gh-owner/gh-repo",
            "BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel",
        }
        self.ident = {
            "sha": self.sha,
            "run_id": "71",
            "sequence": 130,
            "version": "0.1.0-test.130",
            "release_id": "v0.1.0-test.130",
            "lane": "test",
        }

    def test_lanes_are_pinned_and_apart(self):
        self.assertEqual(release.TEST_BRANCH, "update-channel-test")
        self.assertNotEqual(release.TEST_BRANCH, release.BRANCH)
        self.assertEqual(
            release.LANES["stable"],
            {"branch": "update-channel", "discovery": "stable", "manifest": "stable"},
        )
        self.assertEqual(
            release.LANES["test"],
            {"branch": "update-channel-test", "discovery": "test", "manifest": "test"},
        )
        # An identity built before lanes existed is the formal one.
        self.assertEqual(release.branch_of({}), "update-channel")
        with self.assertRaises(RuntimeError):
            release.lane_of({"lane": "beta"})

    def test_modes_bind_their_lane_before_any_identity(self):
        for mode in ["preflight", "image", "publish", "channel", "github-release"]:
            self.assertEqual(release.dispatch(mode)[0], "stable")
        for mode in ["test-preflight", "test-image", "test-publish", "test-channel"]:
            self.assertEqual(release.dispatch(mode)[0], "test")
        # A test build is not a release: no GitHub Release mode on the lane.
        for mode in ["test-github-release", "", "release"]:
            with self.subTest(mode=mode), self.assertRaises(RuntimeError):
                release.dispatch(mode)

    def test_identity_derives_the_test_version_from_the_run(self):
        seen = []

        def command(*args, **kwargs):
            seen.append(args)
            if args[:2] == ("git", "rev-parse"):
                return self.sha
            if "test-version" in args:
                return "0.1.0-test.130"
            return ""

        with patch.dict(os.environ, self.env, clear=True), patch.object(release, "run", side_effect=command):
            ident = release.identity("test")
        self.assertEqual(ident, self.ident)
        derive = next(args for args in seen if "test-version" in args)
        self.assertEqual(derive[derive.index("--run") + 1], "130")
        self.assertTrue(derive[derive.index("--version-file") + 1].endswith("VERSION"))
        self.assertTrue(derive[derive.index("--notes-dir") + 1].endswith("release-notes"))

    def test_identity_refusals(self):
        def command(version):
            def run(*args, **kwargs):
                if args[:2] == ("git", "rev-parse"):
                    return self.sha
                if "test-version" in args:
                    return version
                return ""

            return run

        # A derived version that does not name this run is refused.
        for version in ["0.1.0-test.129", "0.1.0", "0.1.0-test.1300", ""]:
            with (
                self.subTest(version=version),
                patch.dict(os.environ, self.env, clear=True),
                patch.object(release, "run", side_effect=command(version)),
                self.assertRaises(RuntimeError),
            ):
                release.identity("test")
        # Only a protected main push is the test lane; a tag is the formal one.
        for key, value in [
            ("GITHUB_REF", "refs/tags/v0.1.0"),
            ("GITHUB_REF", "refs/heads/feature"),
            ("GITHUB_REF", "refs/heads/main/x"),
            ("GITHUB_EVENT_NAME", "pull_request"),
            ("BANSOKO_RELEASE_REF_PROTECTED", "false"),
        ]:
            with (
                self.subTest(key=key, value=value),
                patch.dict(os.environ, dict(self.env, **{key: value}), clear=True),
                patch.object(release, "run", side_effect=command("0.1.0-test.130")),
                self.assertRaises(RuntimeError),
            ):
                release.identity("test")
        # A main push never reaches the formal lane.
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(release, "run", side_effect=command("0.1.0-test.130")),
            self.assertRaises(RuntimeError),
        ):
            release.identity("stable")
        failed = dict(self.gates, **{"fixture-browser": {"result": "failure"}})
        with (
            patch.dict(os.environ, dict(self.env, BANSOKO_REQUIRED_RESULTS=json.dumps(failed)), clear=True),
            patch.object(release, "run", side_effect=command("0.1.0-test.130")),
            self.assertRaises(RuntimeError),
        ):
            release.identity("test")

    def test_addresses_name_the_test_branch(self):
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "gh-owner/gh-repo"}):
            self.assertEqual(
                release.github_file_url("0.1.0-test.130", "release-manifest.json", release.branch_of(self.ident)),
                "https://raw.githubusercontent.com/gh-owner/gh-repo/update-channel-test/0.1.0-test.130/release-manifest.json",
            )
            self.assertEqual(
                release.github_raw_url("channel-v1.json", release.TEST_BRANCH),
                "https://raw.githubusercontent.com/gh-owner/gh-repo/update-channel-test/channel-v1.json",
            )
            # The default stays on the formal branch.
            self.assertIn("/update-channel/", release.github_raw_url("channel-v1.json"))

    def test_preflight_reads_only_the_test_channel_and_has_no_notes(self):
        commands = []

        def command(*args, **kwargs):
            commands.append(args)
            return ""

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(release, "run", side_effect=command),
            patch.object(release, "require_public_github"),
            patch.object(release, "request", return_value=(404, b"")) as request,
        ):
            release.preflight(self.ident)
        self.assertEqual(
            [call.args[0].split("/contents/", 1)[1] for call in request.call_args_list],
            ["channel-v1.json?ref=update-channel-test", "arm64/channel-v1.json?ref=update-channel-test"],
        )
        self.assertEqual([args[3] for args in commands], ["version-gate", "version-gate"])
        gate = commands[-1]
        self.assertEqual(gate[gate.index("--lane") + 1], "test")
        self.assertEqual(gate[gate.index("--version") + 1], "0.1.0-test.130")
        self.assertEqual(gate[gate.index("--sequence") + 1], "130")

    def test_branch_creation_and_writes_target_the_test_branch(self):
        calls = []

        def answer(url, token, method="GET", data=None, hosts=None):
            calls.append((method, url, data))
            if url.endswith("/branches/update-channel-test"):
                return 404, b""
            if url.endswith("/git/ref/heads/main"):
                return 200, json.dumps({"object": {"sha": "c" * 40}}).encode()
            return 201, b"{}"

        with patch.dict(os.environ, self.env, clear=True), patch.object(release, "request", side_effect=answer):
            release.github_ensure_branch("sentinel", release.TEST_BRANCH)
        create = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(create), 1)
        self.assertEqual(create[0][2]["ref"], "refs/heads/update-channel-test")

        content = b"payload"
        written = []

        def put(url, token, method="GET", data=None, hosts=None):
            written.append((method, url, data))
            if method == "PUT":
                return 201, b"{}"
            if len(written) == 1:
                return 404, b""
            return 200, json.dumps({"sha": release.git_blob_sha(content)}).encode()

        with patch.dict(os.environ, self.env, clear=True), patch.object(release, "request", side_effect=put):
            release.github_put_file("0.1.0-test.130", "payload.tar.zst", content, "sentinel", release.TEST_BRANCH)
        for method, url, data in written:
            if method == "PUT":
                self.assertEqual(data["branch"], "update-channel-test")
            else:
                self.assertTrue(url.endswith("?ref=update-channel-test"), url)

    def test_the_channel_names_the_test_channel_and_is_gated_on_its_lane(self):
        seen = []

        def command(*args, **kwargs):
            seen.append(args)
            if "channel-write" in args:
                Path(args[args.index("--output") + 1]).write_bytes(b'{"signed":true}')
            return ""

        with (
            patch.object(release, "channel_files"),
            patch.object(release, "run", side_effect=command),
            patch.object(release, "require_public_github"),
            patch.object(release, "github_channel") as write_channel,
            patch.dict(os.environ, dict(self.env), clear=True),
        ):
            release.channel(self.ident)
        candidate = next(args for args in seen if "channel-write" in args)
        self.assertEqual(candidate[candidate.index("--channel") + 1], "test")
        self.assertEqual(candidate[candidate.index("--expect-release-sequence") + 1], "130")
        self.assertIn(
            "/update-channel-test/0.1.0-test.130/",
            candidate[candidate.index("--manifest-url") + 1],
        )
        write_channel.assert_called_once()

    def test_the_channel_swap_and_its_gate_stay_on_the_test_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            candidate = temp / "candidate.json"
            candidate.write_bytes(b'{"sequence":130}')
            info = {
                "sha": "c" * 40,
                "encoding": "base64",
                "content": base64.b64encode(b'{"sequence":129}').decode(),
            }
            with (
                patch.object(
                    release,
                    "request",
                    side_effect=[(200, json.dumps(info).encode()), (200, b"{}")],
                ) as request,
                patch.object(release, "public_fetch", side_effect=[(200, candidate.read_bytes())]) as fetch,
                patch.object(release, "run") as tool,
                patch.dict(os.environ, self.env, clear=True),
            ):
                release.github_channel(candidate, self.ident, temp)
            self.assertTrue(request.call_args_list[0].args[0].endswith("?ref=update-channel-test"))
            put = [call for call in request.call_args_list if call.args[2:3] == ("PUT",)]
            self.assertEqual(len(put), 1)
            self.assertEqual(put[0].args[3]["branch"], "update-channel-test")
            self.assertIn("/update-channel-test/channel-v1.json", fetch.call_args[0][0])
            gate = next(call.args for call in tool.call_args_list if "channel-gate" in call.args)
            self.assertEqual(gate[gate.index("--lane") + 1], "test")


class FormalReleaseTests(unittest.TestCase):
    def setUp(self):
        self.ident = {"sha": "a" * 40, "run_id": "71", "sequence": 53, "version": "0.2.0", "release_id": "v0.2.0"}
        destination = patch.dict(
            os.environ,
            {"GITHUB_REPOSITORY": "gh-owner/gh-repo", "BANSOKO_RELEASE_GITHUB_TOKEN": "sentinel", "GH_TOKEN": "sentinel"},
        )
        destination.start()
        self.addCleanup(destination.stop)

    def test_preflight_refuses_missing_notes_before_any_request(self):
        with (
            patch.object(release, "run", side_effect=release.subprocess.CalledProcessError(1, "notes")),
            patch.object(release, "request") as request,
            self.assertRaises(release.subprocess.SubprocessError),
        ):
            release.preflight(self.ident)
        request.assert_not_called()

    def test_preflight_gates_the_version_against_the_published_channel(self):
        commands = []

        def command(*args, **kwargs):
            commands.append(args)
            if "version-gate" in args:
                published = args[args.index("--published") + 1]
                self.assertTrue(published.endswith("published-channel.json"))
                self.assertEqual(Path(published).read_bytes(), b'{"channel":"stable"}')
                self.assertEqual(args[args.index("--version") + 1], "0.2.0")
            return ""

        info = {"sha": "f" * 40, "encoding": "base64", "content": base64.b64encode(b'{"channel":"stable"}').decode()}
        with (
            patch.object(release, "run", side_effect=command),
            patch.object(release, "require_public_github"),
            patch.object(release, "request", return_value=(200, json.dumps(info).encode())) as request,
        ):
            release.preflight(self.ident)
        self.assertEqual(
            [call.args[0].split("/contents/", 1)[1] for call in request.call_args_list],
            ["channel-v1.json?ref=update-channel", "arm64/channel-v1.json?ref=update-channel"],
        )
        self.assertEqual([args[3] for args in commands], ["release-notes", "version-gate", "version-gate"])

    def test_preflight_first_publication_and_read_failures(self):
        commands = []

        def command(*args, **kwargs):
            commands.append(args)
            return ""

        with (
            patch.object(release, "run", side_effect=command),
            patch.object(release, "require_public_github"),
            patch.object(release, "request", return_value=(404, b"")),
        ):
            release.preflight(self.ident)
        gate = commands[-1]
        self.assertEqual(gate[gate.index("--published") + 1], "")
        for status in [401, 403, 500]:
            with (
                self.subTest(status=status),
                patch.object(release, "run", side_effect=command),
                patch.object(release, "require_public_github"),
                patch.object(release, "request", return_value=(status, b"")),
                self.assertRaises(RuntimeError),
            ):
                release.preflight(self.ident)

    def test_preflight_propagates_a_refused_version(self):
        def command(*args, **kwargs):
            if "version-gate" in args:
                raise release.subprocess.CalledProcessError(1, "version-gate")
            return ""

        with (
            patch.object(release, "run", side_effect=command),
            patch.object(release, "require_public_github"),
            patch.object(release, "request", return_value=(404, b"")),
            self.assertRaises(release.subprocess.SubprocessError),
        ):
            release.preflight(self.ident)

    def _github_release(self, view):
        calls = []

        def notes(*args, **kwargs):
            Path(args[args.index("--output") + 1]).write_text("# 简体中文\n\n## 修复\n- 一项\n")
            return ""

        def gh(args, **kwargs):
            calls.append(args)
            if args[:3] == ["gh", "release", "view"]:
                return release.subprocess.CompletedProcess(args, view[0], stdout=view[1], stderr=b"")
            return release.subprocess.CompletedProcess(args, 0)

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            assets = [output / name for name in release.native_asset_names(self.ident["version"])]
            for asset in assets:
                asset.write_bytes(asset.name.encode())
            published = {"assets": [
                {"name": asset.name, "digest": "sha256:" + release.hashlib.sha256(asset.read_bytes()).hexdigest()}
                for asset in assets
            ]}

            def command(*args, **kwargs):
                if args[:2] == ("gh", "api"):
                    return json.dumps(published)
                return notes(*args, **kwargs)

            with (
                patch.object(release, "OUTPUT", output),
                patch.object(release, "build_native_assets", return_value=assets),
                patch.object(release, "run", side_effect=command),
                patch.object(release.subprocess, "run", side_effect=gh),
            ):
                release.github_release(self.ident)
        return calls

    def test_github_release_is_created_from_the_verified_tag_with_the_notes_file(self):
        calls = self._github_release((1, b""))
        create = calls[-1]
        self.assertEqual(create[:4], ["gh", "release", "create", "v0.2.0"])
        self.assertIn("--verify-tag", create)
        self.assertTrue(create[create.index("--notes-file") + 1].endswith(release.GITHUB_NOTES))
        self.assertEqual(create[create.index("--repo") + 1], "gh-owner/gh-repo")
        self.assertEqual([Path(path).name for path in create[-4:]], release.native_asset_names("0.2.0"))

    def test_github_release_rerun_accepts_only_identical_notes(self):
        same = json.dumps({"tagName": "v0.2.0", "body": "# 简体中文\n\n## 修复\n- 一项"}).encode()
        calls = self._github_release((0, same))
        self.assertFalse(any(args[:3] == ["gh", "release", "create"] for args in calls))
        different = json.dumps({"tagName": "v0.2.0", "body": "edited"}).encode()
        with self.assertRaises(RuntimeError):
            self._github_release((0, different))

    def test_github_release_requires_its_token(self):
        with patch.dict(os.environ, {"GH_TOKEN": ""}), self.assertRaises(RuntimeError):
            release.github_release(self.ident)


class FrozenIdentityTests(unittest.TestCase):
    def test_binary_readback_requires_exact_identity_on_each_platform(self):
        ident = {"lane": "test", "version": "0.1.0-test.42", "release_id": "v0.1.0-test.42", "sha": "a" * 40, "sequence": 42}
        for arch in ("amd64", "arm64"):
            actual = {**release.release_identity(ident), "platform": "linux", "architecture": arch, "dirty": False}
            actual["build_id"] = actual.pop("release_id")
            actual["commit"] = actual.pop("source_commit")
            release.verify_binary_identity(json.dumps(actual), ident, arch)
            for wrong in ({"release_sequence": 41}, {"commit": "b" * 40}, {"architecture": "unknown"}, {"dirty": True}):
                with self.subTest(arch=arch, wrong=wrong), self.assertRaises(RuntimeError):
                    release.verify_binary_identity(json.dumps({**actual, **wrong}), ident, arch)

    def test_moving_tag_only_advances_or_repeats_the_same_release(self):
        ident = {"lane": "stable", "version": "0.1.0", "release_id": "v0.1.0", "sha": "a" * 40, "sequence": 42}
        actual = {"series": release.release_series(), "lane": "stable", "release_sequence": 42,
                  "version": ident["version"], "build_id": ident["release_id"], "commit": ident["sha"]}
        for earlier in ({**actual, "release_sequence": 41}, actual):
            release.guard_moving_identity(earlier, ident)
        for wrong in ({"release_sequence": 43}, {"release_sequence": 0}, {"lane": "test"},
                      {"series": "gh:other/bansoko:v1"}, {"commit": "b" * 40}, {"version": "0.2.0"}):
            with self.subTest(wrong=wrong), self.assertRaises(RuntimeError):
                release.guard_moving_identity({**actual, **wrong}, ident)

    def test_multiline_legacy_image_matches_pinned_config(self):
        commit = "a" * 40
        ident = {"lane": "stable", "version": "0.3.0", "release_id": "v0.3.0", "sha": "b" * 40, "sequence": 42}
        raw = (f"bansoko 0.2.3 (commit {commit})\n"
               "target schema version: 001_baseline\nembedded frontend: false\nplatform: linux/arm64")
        labels = {"org.opencontainers.image.version": "0.2.3", "org.opencontainers.image.revision": commit,
                  "org.opencontainers.image.source": "https://github.com/" + release.UPSTREAM_REPOSITORY}
        for revision in (commit, "c" * 40):
            image = {"Os": "linux", "Architecture": "arm64",
                     "Config": {"Labels": {**labels, "org.opencontainers.image.revision": revision}}}
            with patch.object(release, "read_image_version", return_value=raw), patch.object(release, "run", return_value=json.dumps(image)):
                if revision == commit:
                    release.guard_moving_identity(release.read_moving_image_identity("repo@sha256:digest", "arm64"), ident)
                else:
                    with self.assertRaises(RuntimeError):
                        release.read_moving_image_identity("repo@sha256:digest", "arm64")


    def test_pre_version_command_image_uses_strict_oci_fallback(self):
        commit = "e481e9ba9" + "f" * 31
        ident = {"lane": "stable", "version": "0.3.1", "release_id": "v0.3.1", "sha": "b" * 40, "sequence": 42}
        for arch in ("amd64", "arm64"):
            image = {"Os": "linux", "Architecture": arch, "Config": {"Labels": {
                "org.opencontainers.image.version": "0.2.3",
                "org.opencontainers.image.revision": commit,
                "org.opencontainers.image.source": "https://github.com/" + release.UPSTREAM_REPOSITORY,
            }}}
            with (self.subTest(arch=arch),
                  patch.object(release, "read_image_version", side_effect=release.subprocess.CalledProcessError(1, "docker")),
                  patch.object(release, "run", return_value=json.dumps(image))):
                actual = release.read_moving_image_identity("repo@sha256:digest", arch)
                self.assertEqual(actual, {"version": "0.2.3", "commit": commit, "lane": "unordered", "legacy_lane": "stable"})
                release.guard_moving_identity(actual, ident)

    def test_pre_version_command_historical_test_tag_uses_oci_suffix(self):
        commit = "123456789" + "a" * 31
        ident = {"lane": "test", "version": "0.3.1-test.42", "release_id": "v0.3.1-test.42",
                 "sha": "b" * 40, "sequence": 42}
        image = {"Os": "linux", "Architecture": "amd64", "Config": {"Labels": {
            "org.opencontainers.image.version": "0.2.1-dev-" + commit[:9],
            "org.opencontainers.image.revision": commit,
            "org.opencontainers.image.source": "https://github.com/" + release.UPSTREAM_REPOSITORY,
        }}}
        with (patch.object(release, "read_image_version", side_effect=release.subprocess.CalledProcessError(1, "docker")),
              patch.object(release, "run", return_value=json.dumps(image))):
            actual = release.read_moving_image_identity("repo@sha256:digest", "amd64")
            self.assertEqual(actual["version"], "0.2.1-dev")
            self.assertEqual(actual["legacy_lane"], "test")
            release.guard_moving_identity(actual, ident)

    def test_pre_version_command_oci_fallback_stays_fail_closed(self):
        commit = "e481e9ba9" + "f" * 31
        labels = {"org.opencontainers.image.version": "0.2.3",
                  "org.opencontainers.image.revision": commit,
                  "org.opencontainers.image.source": "https://github.com/" + release.UPSTREAM_REPOSITORY}
        for wrong in (
            {"org.opencontainers.image.source": "https://example.invalid/repo"},
            {"org.opencontainers.image.revision": "short"},
            {"org.opencontainers.image.version": "latest"},
            {"org.opencontainers.image.version": "0.2.3-abcdef123"},
            {"org.opencontainers.image.version": None},
        ):
            image = {"Os": "linux", "Architecture": "amd64", "Config": {"Labels": {**labels, **wrong}}}
            with (self.subTest(wrong=wrong),
                  patch.object(release, "read_image_version", side_effect=release.subprocess.CalledProcessError(1, "docker")),
                  patch.object(release, "run", return_value=json.dumps(image)),
                  self.assertRaises(RuntimeError)):
                release.read_moving_image_identity("repo@sha256:digest", "amd64")

    def test_historical_test_tag_uses_runtime_version_and_oci_commit_suffix(self):
        commit = "123456789" + "a" * 31
        ident = {"lane": "test", "version": "0.3.0-test.42", "release_id": "v0.3.0-test.42",
                 "sha": "b" * 40, "sequence": 42}
        for arch in ("amd64", "arm64"):
            for runtime_version, version, revision, valid in (
                ("0.2.3", "0.2.3-123456789", commit, True),
                ("0.2.1-dev", "0.2.1-dev-123456789", commit, True),
                ("0.2.3", "0.2.3-123456789", "c" * 40, False),
                ("0.2.3", "0.2.4-123456789", commit, False),
                ("0.2.3", "0.2.3-123456788", commit, False),
            ):
                raw = (f"bansoko {runtime_version} (commit {commit})\n"
                       f"target schema version: 001_baseline\nembedded frontend: false\nplatform: linux/{arch}")
                image = {"Os": "linux", "Architecture": arch, "Config": {"Labels": {
                    "org.opencontainers.image.version": version, "org.opencontainers.image.revision": revision,
                    "org.opencontainers.image.source": "https://github.com/" + release.UPSTREAM_REPOSITORY,
                }}}
                with (self.subTest(arch=arch, runtime_version=runtime_version, version=version, revision=revision),
                      patch.object(release, "read_image_version", return_value=raw),
                      patch.object(release, "run", return_value=json.dumps(image))):
                    if valid:
                        release.guard_moving_identity(release.read_moving_image_identity("repo@sha256:digest", arch), ident)
                    else:
                        with self.assertRaises(RuntimeError):
                            release.read_moving_image_identity("repo@sha256:digest", arch)


if __name__ == "__main__":
    unittest.main()
