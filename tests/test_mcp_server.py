import asyncio
import json

import pytest
from fakes import FakeClusterReader

from snapshotkit import files, mcp_server
from snapshotkit.clusters import PodContainer
from snapshotkit.mcp_server import build_server, make_handlers
from snapshotkit.snapshots import SnapshotCache
from snapshotkit.store import InMemoryStore, digest_index_key, manifest_key, snapshot_key
from snapshotkit.tarball import Entry, write_normalized_targz

DIGEST = "sha256:" + "a" * 64
SNAP_ID = "sha256-" + "a" * 64
MSG = "No snapshot available for this version."


@pytest.fixture
def cache_root(tmp_path):
    return tmp_path / "cache"


@pytest.fixture
def cache(tmp_path, cache_root):
    store = InMemoryStore()
    tar = tmp_path / "s.tar.gz"
    write_normalized_targz([Entry("src/app.py", 0o644, b"print(1)\n")], tar)
    store.put(snapshot_key("proj", DIGEST), tar.read_bytes())
    store.put(manifest_key("proj", DIGEST), json.dumps({"project": "proj"}).encode())
    store.put(
        digest_index_key(DIGEST),
        json.dumps({"project": "proj", "snapshot_digest": DIGEST}).encode(),
    )
    return SnapshotCache(store, cache_root, content="source")


@pytest.fixture
def readers():
    pods = {("prod", "web"): [PodContainer("web-1", "web", "reg/app:1", f"docker-pullable://reg/app@{DIGEST}")]}
    return {"c1": FakeClusterReader(pods=pods)}, {"c1": ["prod"]}


@pytest.fixture
def handlers(readers, cache):
    return make_handlers(*readers, cache)


def test_tools_registered(readers, cache):
    server = build_server(*readers, cache)
    assert server.name == "code-snapshots"
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {"find_deployed_version", "get_snapshot", "list_files", "read_file", "search_code"}
    assert tools["find_deployed_version"].description == mcp_server.FIND_DESCRIPTION
    assert tools["find_deployed_version"].description.startswith(
        "Find which image digest is running for a workload in production. If more than one digest"
    )
    assert tools["get_snapshot"].description == (
        "Fetch the source code snapshot for an image digest returned by find_deployed_version. "
        "If there is no snapshot, tell the user 'No snapshot available for this version.' and "
        "do not answer from another version's code."
    )


def test_find_deployed_version_returns_dicts(handlers):
    out = handlers.find_deployed_version("prod", "web")
    assert out["errors"] == {}
    assert out["versions"][0]["digest"] == DIGEST
    json.dumps(out)


def test_get_snapshot_not_found_message(handlers):
    assert handlers.get_snapshot("sha256:" + "f" * 64) == {"error": MSG}


def test_get_snapshot_hides_path(handlers, cache_root):
    out = handlers.get_snapshot(DIGEST)
    assert out["snapshot_id"] == SNAP_ID and out["project"] == "proj"
    assert out["manifest"] == {"project": "proj"}
    assert str(cache_root) not in json.dumps(out)
    assert "path" not in out


def test_file_tools_work_after_fetch(handlers):
    handlers.get_snapshot(DIGEST)
    assert handlers.list_files(SNAP_ID)["files"] == ["src/app.py"]
    assert handlers.read_file(SNAP_ID, "src/app.py")["content"] == "print(1)\n"
    assert handlers.search_code(SNAP_ID, "print")["matches"]


def test_file_tools_fetch_a_published_snapshot_not_in_the_cache(handlers):
    # e.g. the pod restarted, or another replica answered get_snapshot
    assert handlers.read_file(SNAP_ID, "src/app.py")["content"] == "print(1)\n"


def test_file_tools_on_unknown_snapshot_say_no_snapshot(handlers):
    unknown = "sha256-" + "c" * 64
    assert handlers.read_file(unknown, "src/app.py") == {"error": MSG}
    assert handlers.list_files(unknown) == {"error": MSG}
    assert handlers.search_code(unknown, "x") == {"error": MSG}


def test_errors_are_returned_not_raised(handlers):
    handlers.get_snapshot(DIGEST)
    out = handlers.read_file(SNAP_ID, "../../etc/passwd")
    assert "error" in out and "etc/passwd" not in out.get("content", "")
    assert handlers.read_file(SNAP_ID, "src") == {"error": "not a file in this snapshot: src"}
    bad = handlers.search_code(SNAP_ID, "(")
    assert bad["error"].startswith("invalid pattern:")


def test_unexpected_errors_are_opaque(readers, cache, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(files, "list_files", boom)
    h = make_handlers(*readers, cache)
    h.get_snapshot(DIGEST)
    assert h.list_files(SNAP_ID) == {"error": "internal error"}
    assert "secret detail" in capsys.readouterr().err


def test_tool_input_schemas(readers, cache):
    server = build_server(*readers, cache)
    schemas = {t.name: t.input_schema for t in asyncio.run(server.list_tools())}
    expected = {
        "find_deployed_version": ({"namespace", "workload", "cluster"}, {"namespace", "workload"}),
        "get_snapshot": ({"ref"}, {"ref"}),
        "list_files": ({"snapshot_id", "subdir"}, {"snapshot_id"}),
        "read_file": ({"snapshot_id", "path"}, {"snapshot_id", "path"}),
        "search_code": ({"snapshot_id", "pattern", "glob"}, {"snapshot_id", "pattern"}),
    }
    for name, (props, required) in expected.items():
        assert set(schemas[name]["properties"]) == props, name
        assert set(schemas[name].get("required", [])) == required, name


def test_call_tool_round_trip(readers, cache):
    from mcp.client import Client

    server = build_server(*readers, cache)

    async def run():
        async with Client(server) as c:
            snap = await c.call_tool("get_snapshot", {"ref": DIGEST})
            read = await c.call_tool("read_file", {"snapshot_id": SNAP_ID, "path": "src/app.py"})
            return snap, read

    snap, read = asyncio.run(run())
    assert json.loads(snap.content[0].text)["snapshot_id"] == SNAP_ID
    assert json.loads(read.content[0].text)["content"] == "print(1)\n"


def test_cache_budget_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SNAPSHOT_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.delenv("SNAPSHOT_CACHE_MAX_BYTES", raising=False)
    cache = mcp_server.cache_from_env(InMemoryStore())
    assert cache.max_bytes == 4 * 1024**3 and cache.root == tmp_path / "c"
    monkeypatch.setenv("SNAPSHOT_CACHE_MAX_BYTES", "12345")
    assert mcp_server.cache_from_env(InMemoryStore()).max_bytes == 12345


# ---------- pack mode (the default) ----------

PACK_MSG = "No support pack available for this version."


@pytest.fixture
def pack_cache(tmp_path):
    store = InMemoryStore()
    tar = tmp_path / "p.tar.gz"
    write_normalized_targz([Entry("docs/errors.md", 0o644, b"E42: disk full\n")], tar)
    store.put(snapshot_key("proj", DIGEST), tar.read_bytes())
    store.put(manifest_key("proj", DIGEST), json.dumps({"project": "proj", "content": "pack"}).encode())
    store.put(
        digest_index_key(DIGEST),
        json.dumps({"project": "proj", "snapshot_digest": DIGEST}).encode(),
    )
    return SnapshotCache(store, tmp_path / "pcache")


def test_pack_tools_registered(readers, pack_cache):
    server = build_server(*readers, pack_cache)
    assert server.name == "support-packs"
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {"find_deployed_version", "get_pack", "list_docs", "read_doc", "search_docs"}
    assert "no source code" in tools["get_pack"].description
    schemas = {n: t.input_schema for n, t in tools.items()}
    assert set(schemas["read_doc"]["required"]) == {"pack_id", "path"}


def test_pack_tools_work(readers, pack_cache):
    h = make_handlers(*readers, pack_cache)
    assert not hasattr(h, "read_file") and not hasattr(h, "search_code")
    out = h.get_pack(DIGEST)
    assert out["pack_id"] == SNAP_ID and out["manifest"]["content"] == "pack"
    assert h.list_docs(SNAP_ID)["files"] == ["docs/errors.md"]
    assert h.read_doc(SNAP_ID, "docs/errors.md")["content"] == "E42: disk full\n"
    assert h.search_docs(SNAP_ID, "E42")["matches"][0]["line"] == 1


def test_pack_tools_not_found_message(readers, pack_cache):
    h = make_handlers(*readers, pack_cache)
    unknown = "sha256-" + "c" * 64
    assert h.get_pack("sha256:" + "f" * 64) == {"error": PACK_MSG}
    assert h.read_doc(unknown, "x.md") == {"error": PACK_MSG}


def test_pack_server_refuses_source_snapshots(readers, cache):
    # the `cache` fixture's store holds a source snapshot (no content field)
    pack_view = SnapshotCache(cache._store, cache.root.parent / "other")
    h = make_handlers(*readers, pack_view)
    assert h.get_pack(DIGEST) == {"error": PACK_MSG}
    assert h.read_doc(SNAP_ID, "src/app.py") == {"error": PACK_MSG}


def test_content_from_env(monkeypatch):
    monkeypatch.delenv("SNAPSHOT_CONTENT", raising=False)
    assert mcp_server.content_from_env() == "pack"
    monkeypatch.setenv("SNAPSHOT_CONTENT", "source")
    assert mcp_server.content_from_env() == "source"
    monkeypatch.setenv("SNAPSHOT_CONTENT", "code")
    with pytest.raises(ValueError):
        mcp_server.content_from_env()
