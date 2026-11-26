"""MCP server exposing deployed-version lookup and snapshot browsing tools.

SNAPSHOT_CONTENT picks what the agent can read:
- pack (default): support packs (documents only) with get_pack, list_docs, read_doc,
  search_docs. Source snapshots are never served.
- source: code snapshots with get_snapshot, list_files, read_file, search_code.
"""

from __future__ import annotations

import dataclasses
import functools
import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

from mcp.server.mcpserver import MCPServer

from snapshotkit import files, lookup
from snapshotkit.clusters import ClusterReader, load_cluster_configs
from snapshotkit.lookup import build_readers
from snapshotkit.snapshots import DEFAULT_MAX_BYTES, SnapshotCache, SnapshotNotFound
from snapshotkit.store import DEFAULT_BUCKETS, S3Store

FIND_DESCRIPTION = (
    "Find which image digest is running for a workload in production. If more than one "
    "digest is returned, a rollout is in progress: tell the user. If a cluster is listed "
    "under errors, say its version could not be checked."
)
GET_SNAPSHOT_DESCRIPTION = (
    "Fetch the source code snapshot for an image digest returned by find_deployed_version. "
    "If there is no snapshot, tell the user 'No snapshot available for this version.' and "
    "do not answer from another version's code."
)
LIST_FILES_DESCRIPTION = "List files in a fetched snapshot, optionally within a subdirectory."
READ_FILE_DESCRIPTION = "Read a text file from a fetched snapshot."
SEARCH_CODE_DESCRIPTION = (
    "Search a fetched snapshot with a regular expression, optionally limited by a glob."
)

PACK_MSG = "No support pack available for this version."
GET_PACK_DESCRIPTION = (
    "Fetch the support pack for an image digest returned by find_deployed_version: the "
    "error catalog, API spec, config reference, release notes, runbooks and SBOM published "
    "for that release. It contains no source code. If there is no pack, tell the user "
    f"'{PACK_MSG}' and do not answer from another version's documents."
)
LIST_DOCS_DESCRIPTION = "List documents in a fetched support pack, optionally within a subdirectory."
READ_DOC_DESCRIPTION = "Read a document from a fetched support pack."
SEARCH_DOCS_DESCRIPTION = (
    "Search a fetched support pack with a regular expression, optionally limited by a glob."
)

_KNOWN_ERRORS = (
    SnapshotNotFound,
    files.PathOutsideSnapshot,
    files.NotAFileInSnapshot,
    ValueError,
)


def _safe(fn: Callable[..., dict], not_found: str | None = None) -> Callable[..., dict]:
    """Handlers return a dict and never raise."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> dict:
        try:
            return fn(*args, **kwargs)
        except SnapshotNotFound as e:
            return {"error": not_found or str(e)}
        except _KNOWN_ERRORS as e:
            return {"error": str(e)}
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            return {"error": "internal error"}

    return wrapper


def make_handlers(
    readers: dict[str, ClusterReader],
    allowed_namespaces: dict[str, list[str]],
    cache: SnapshotCache,
) -> SimpleNamespace:
    @_safe
    def find_deployed_version(namespace: str, workload: str, cluster: str | None = None) -> dict:
        result = lookup.find_deployed_version(
            readers, allowed_namespaces, namespace, workload, cluster
        )
        return {
            "versions": [dataclasses.asdict(v) for v in result.versions],
            "errors": result.errors,
        }

    @_safe
    def get_snapshot(ref: str) -> dict:
        info = cache.get_snapshot(ref)
        return {
            "snapshot_id": info.snapshot_id,
            "project": info.project,
            "manifest": info.manifest,
        }

    @_safe
    def list_files(snapshot_id: str, subdir: str = "") -> dict:
        return files.list_files(cache.path_for(snapshot_id), subdir)

    @_safe
    def read_file(snapshot_id: str, path: str) -> dict:
        return files.read_file(cache.path_for(snapshot_id), path)

    @_safe
    def search_code(snapshot_id: str, pattern: str, glob: str | None = None) -> dict:
        return files.search_code(cache.path_for(snapshot_id), pattern, glob)

    if cache.content == "source":
        return SimpleNamespace(
            find_deployed_version=find_deployed_version,
            get_snapshot=get_snapshot,
            list_files=list_files,
            read_file=read_file,
            search_code=search_code,
        )

    def get_pack(ref: str) -> dict:
        info = cache.get_snapshot(ref)
        return {"pack_id": info.snapshot_id, "project": info.project, "manifest": info.manifest}

    def list_docs(pack_id: str, subdir: str = "") -> dict:
        return files.list_files(cache.path_for(pack_id), subdir)

    def read_doc(pack_id: str, path: str) -> dict:
        return files.read_file(cache.path_for(pack_id), path)

    def search_docs(pack_id: str, pattern: str, glob: str | None = None) -> dict:
        return files.search_code(cache.path_for(pack_id), pattern, glob)

    return SimpleNamespace(
        find_deployed_version=find_deployed_version,
        get_pack=_safe(get_pack, PACK_MSG),
        list_docs=_safe(list_docs, PACK_MSG),
        read_doc=_safe(read_doc, PACK_MSG),
        search_docs=_safe(search_docs, PACK_MSG),
    )


def build_server(
    readers: dict[str, ClusterReader],
    allowed_namespaces: dict[str, list[str]],
    cache: SnapshotCache,
    host: str = "0.0.0.0",
    port: int = 8080,
) -> MCPServer:
    h = make_handlers(readers, allowed_namespaces, cache)
    source = cache.content == "source"
    server = MCPServer("code-snapshots" if source else "support-packs")
    # mcp 2.x takes host/port when running, not at construction; keep them for main().
    server.bind_host, server.bind_port = host, port
    server.tool(description=FIND_DESCRIPTION)(h.find_deployed_version)
    if source:
        server.tool(description=GET_SNAPSHOT_DESCRIPTION)(h.get_snapshot)
        server.tool(description=LIST_FILES_DESCRIPTION)(h.list_files)
        server.tool(description=READ_FILE_DESCRIPTION)(h.read_file)
        server.tool(description=SEARCH_CODE_DESCRIPTION)(h.search_code)
    else:
        server.tool(description=GET_PACK_DESCRIPTION)(h.get_pack)
        server.tool(description=LIST_DOCS_DESCRIPTION)(h.list_docs)
        server.tool(description=READ_DOC_DESCRIPTION)(h.read_doc)
        server.tool(description=SEARCH_DOCS_DESCRIPTION)(h.search_docs)
    return server


def content_from_env() -> str:
    """SNAPSHOT_CONTENT: pack (default) or source."""
    content = os.environ.get("SNAPSHOT_CONTENT") or "pack"
    if content not in DEFAULT_BUCKETS:
        raise ValueError(f"SNAPSHOT_CONTENT must be pack or source, not {content!r}")
    return content


def cache_from_env(store, content: str = "pack") -> SnapshotCache:
    """SNAPSHOT_CACHE_DIR (default /cache), SNAPSHOT_CACHE_MAX_BYTES (default 4 GiB)."""
    max_bytes = os.environ.get("SNAPSHOT_CACHE_MAX_BYTES")
    return SnapshotCache(
        store,
        Path(os.environ.get("SNAPSHOT_CACHE_DIR", "/cache")),
        max_bytes=int(max_bytes) if max_bytes else DEFAULT_MAX_BYTES,
        content=content,
    )


def main() -> None:
    content = content_from_env()
    configs = load_cluster_configs(Path(os.environ["SNAPSHOT_TOOL_CLUSTERS"]))
    readers, allowed = build_readers(configs)
    store = S3Store.from_env(default_bucket=DEFAULT_BUCKETS[content])
    cache = cache_from_env(store, content)
    server = build_server(readers, allowed, cache)
    server.run(transport="streamable-http", host=server.bind_host, port=server.bind_port)


if __name__ == "__main__":
    main()
