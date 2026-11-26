import functools

import pytest
from fakes import FakeClusterReader

from snapshotkit import publish
from snapshotkit.clusters import PodContainer
from snapshotkit.mcp_server import make_handlers
from snapshotkit.scan import ScanResult
from snapshotkit.snapshots import SnapshotCache

pytestmark = pytest.mark.integration

DIGEST = "sha256:" + "d" * 64
PACK_DIGEST = "sha256:" + "e" * 64


def clean_scanner(tree, config, report, ignore=None):
    return ScanResult(True, 0, report)


def _env(monkeypatch, s3_settings, s3_bucket):
    monkeypatch.setenv("SNAPSHOT_STORE_ENDPOINT", s3_settings["endpoint_url"])
    monkeypatch.setenv("SNAPSHOT_STORE_BUCKET", s3_bucket)
    monkeypatch.setenv("SNAPSHOT_STORE_ACCESS_KEY", s3_settings["access_key"])
    monkeypatch.setenv("SNAPSHOT_STORE_SECRET_KEY", s3_settings["secret_key"])
    # the real scanner needs the gitleaks binary; use an always-clean fake
    monkeypatch.setattr(
        publish, "publish_snapshot", functools.partial(publish.publish_snapshot, scanner=clean_scanner, scanner_version=lambda: "test")
    )


def _publish(tmp_path, repo, sha, project, digest, *extra):
    gl = tmp_path / "gl.toml"
    gl.write_text("")
    return publish.main([
        "--repo-dir", str(repo), "--commit", sha, "--project", project,
        "--source-platform", "gitlab", "--repo-path", f"g/{project}",
        "--image-repository", f"reg.local/{project}/app", "--image-tag", "1.0",
        "--image-digest", digest, "--gitleaks-config", str(gl),
        "--workdir", str(tmp_path / "work"), *extra,
    ])


def _pods(digest, project):
    return {("prod", "web"): [
        PodContainer("web-1", "web", f"reg.local/{project}/app:1.0", f"docker-pullable://reg.local/{project}/app@{digest}")
    ]}


def test_pack_publish_then_lookup_fetch_and_read(tmp_path, make_repo, s3_store, s3_settings, s3_bucket, monkeypatch):
    repo, sha = make_repo(tmp_path, {
        "support-pack.yml": "include:\n  - docs/support/\n",
        "docs/support/errors.md": "E42: disk full\n",
        "src/app.py": "print('hello')\n",
    })
    _env(monkeypatch, s3_settings, s3_bucket)
    assert _publish(tmp_path, repo, sha, "e2e-pack", PACK_DIGEST) == 0

    cache = SnapshotCache(s3_store, tmp_path / "pcache")
    h = make_handlers({"c1": FakeClusterReader(pods=_pods(PACK_DIGEST, "e2e-pack"))}, {"c1": ["prod"]}, cache)
    digest = h.find_deployed_version("prod", "web")["versions"][0]["digest"]
    pack = h.get_pack(digest)
    assert "error" not in pack and pack["manifest"]["content"] == "pack"
    assert h.list_docs(pack["pack_id"])["files"] == ["docs/support/errors.md"]
    assert h.read_doc(pack["pack_id"], "docs/support/errors.md")["content"] == "E42: disk full\n"


def test_publish_then_lookup_fetch_and_read(tmp_path, make_repo, s3_store, s3_settings, s3_bucket, monkeypatch):
    repo, sha = make_repo(
        tmp_path, {"src/app.py": "print('hello')\n", "README.md": "# app\n"}
    )
    _env(monkeypatch, s3_settings, s3_bucket)
    assert _publish(tmp_path, repo, sha, "e2e", DIGEST, "--content", "source") == 0

    pods = _pods(DIGEST, "e2e")
    cache = SnapshotCache(s3_store, tmp_path / "cache", content="source")
    h = make_handlers({"c1": FakeClusterReader(pods=pods)}, {"c1": ["prod"]}, cache)

    found = h.find_deployed_version("prod", "web")
    assert found["errors"] == {}
    digest = found["versions"][0]["digest"]
    assert digest == DIGEST

    snap = h.get_snapshot(digest)
    assert "error" not in snap and snap["project"] == "e2e"
    assert sha not in str(snap)

    content = h.read_file(snap["snapshot_id"], "src/app.py")
    assert content["content"] == (repo / "src/app.py").read_text()
    listed = h.list_files(snap["snapshot_id"])["files"]
    assert "src/app.py" in listed
    assert not any(p == ".git" or p.startswith(".git/") for p in listed)
