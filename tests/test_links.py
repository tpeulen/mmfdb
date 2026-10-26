"""mmfdb:// link targets: parsing, the SHA-256 cache, prefetch on both transports,
the cache-only resolver ptolib calls, and a real server end to end (no external network)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import sys
import threading
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest

from mmfdb import links
from mmfdb.config import configure_runtime, reset_runtime_config
from mmfdb.repository import MFDatabase
from mmfdb.security.bootstrap import bootstrap_local_admin
from mmfdb.webadmin import create_app

PAYLOAD = b"photons of an MMFDB object" * 100
SHA = hashlib.sha256(PAYLOAD).hexdigest()


class FakeTransport:
    """A server in memory: artifacts -> objects, objects with content."""

    base_url = "fake://server"

    def __init__(self, objects=None, artifacts=None):
        self.objects = objects or {}
        self.artifacts = artifacts or {}
        self.calls = []

    async def rpc(self, method, params):
        self.calls.append((method, dict(params)))
        if method == links.RPC_ARTIFACT:
            uuid = self.artifacts.get(params["artifact_id"])
            if uuid is None:
                raise links.LinkError("artifacts.get: Artifact not found")
            return {"artifact": {"artifact_id": params["artifact_id"], "object_uuid": uuid}}
        if method == links.RPC_OBJECT_INFO:
            data = self.objects[params["object_uuid"]]
            return {"ok": True, "object": {"object_uuid": params["object_uuid"],
                                           "content_sha256": hashlib.sha256(data).hexdigest(),
                                           "size_bytes": len(data)}}
        if method == links.RPC_OBJECT_LIST:
            hits = [{"object_uuid": u} for u, d in self.objects.items()
                    if hashlib.sha256(d).hexdigest() == params["content_sha256"]]
            return {"ok": True, "objects": hits[: params.get("limit", 100)]}
        raise links.LinkError(f"{method}: Method not found")

    async def download(self, object_uuid):
        self.calls.append(("download", object_uuid))
        return self.objects[object_uuid]


class Info:
    def __init__(self, path, sha256, uri=""):
        self.path, self.sha256, self.uri = path, sha256, uri


@pytest.fixture
def cache(tmp_path):
    return links.LinkCache(tmp_path / "cache")


def test_link_uris_parse_and_refuse():
    t = links.parse_link_uri("mmfdb://artifact/42")
    assert (t.kind, t.ident, t.server) == ("artifact", "42", "")
    t = links.parse_link_uri("MMFDB://object/abc-1?server=db.example.org:8443")
    assert (t.kind, t.ident, t.server) == ("object", "abc-1", "https://db.example.org:8443")
    assert links.parse_link_uri("mmfdb://object/x?server=localhost:8080").server == "http://localhost:8080"
    assert links.parse_link_uri("mmfdb://object/x?server=https://h/base").server == "https://h/base"
    for bad in ("https://x/y", "mmfdb://sample/1", "mmfdb://artifact/", "mmfdb://artifact/a/b"):
        with pytest.raises(links.LinkError):
            links.parse_link_uri(bad)


def test_the_cache_is_keyed_by_sha256_verified_and_private(tmp_path, cache):
    path = cache.put_bytes(PAYLOAD, SHA)
    assert path == tmp_path / "cache" / SHA[:2] / SHA and path.read_bytes() == PAYLOAD
    assert cache.get(SHA) == path
    with pytest.raises(links.LinkError):
        cache.put_bytes(b"something else", SHA)
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(tmp_path / "cache").st_mode) == 0o700


def test_the_resolver_reads_only_the_cache(tmp_path, cache):
    resolver = links.CacheOnlyResolver(cache)
    with pytest.raises(links.LinkNotFetched, match="not fetched yet: mmfdb://object/u1"):
        resolver(Info("mmfdb://object/u1", SHA), "mmfdb://object/u1")
    cache.put_bytes(PAYLOAD, SHA)
    assert Path(resolver(Info("mmfdb://object/u1", SHA), "mmfdb://object/u1")).read_bytes() == PAYLOAD


def test_prefetch_follows_an_artifact_to_its_object_and_checks_the_hash(cache):
    server = FakeTransport({"u1": PAYLOAD}, {"42": "u1"})
    [result] = links.prefetch([("mmfdb://artifact/42", SHA)], transport=server, cache=cache,
                              local_store=False)
    assert result.ok and Path(result.path).read_bytes() == PAYLOAD and result.source == "fake://server"
    assert [c[0] for c in server.calls] == [links.RPC_ARTIFACT, links.RPC_OBJECT_INFO, "download"]
    # Cached now: a second prefetch touches no server.
    server.calls.clear()
    [again] = links.prefetch(Info("mmfdb://artifact/42", SHA), transport=server, cache=cache)
    assert again.source == "cache" and not server.calls


def test_a_server_object_that_is_not_the_linked_file_is_refused(cache):
    server = FakeTransport({"u1": b"other bytes"}, {"42": "u1"})
    [result] = links.prefetch([("mmfdb://artifact/42", SHA)], transport=server, cache=cache,
                              local_store=False)
    assert not result.ok and "SHA-256 differs" in result.error


def test_content_addressed_fallback_finds_the_bytes_under_any_object(cache):
    server = FakeTransport({"copy": PAYLOAD}, {})   # the artifact is gone, the bytes are not
    [result] = links.prefetch([("mmfdb://artifact/gone", SHA)], transport=server, cache=cache,
                              local_store=False)
    assert result.ok, result.error
    assert (links.RPC_OBJECT_LIST, {"content_sha256": SHA, "limit": 1}) in server.calls


def test_the_local_object_store_serves_a_known_hash_without_a_server(tmp_path, cache):
    database = tmp_path / "local.db"
    configure_runtime(database_path=database, settings_dir=tmp_path)
    try:
        with MFDatabase(str(database)) as db:
            stored = db.put_object(data=PAYLOAD, filename="m.ptu")
        assert stored["content_sha256"] == SHA
        [result] = links.prefetch([("mmfdb://artifact/anything", SHA)], cache=cache)
        assert result.ok and result.source == "local store", result.error
    finally:
        reset_runtime_config()


def test_register_hands_the_resolver_to_a_ptolib_like_registry():
    import types

    registered = {}
    module = types.ModuleType("fake_ptolib")
    module.register_link_resolver = lambda scheme, fn: registered.__setitem__(scheme, fn)
    assert links.register(module) == ["fake_ptolib"]
    assert registered["mmfdb"] is links.resolve


def test_the_pyodide_transport_uses_the_session_cookie_and_csrf(cache):
    """No browser here: a fake fetch with pyfetch's shape records every request."""
    seen = []

    class Response:
        def __init__(self, status, payload=None, data=b""):
            self.status, self._payload, self._data = status, payload, data

        async def json(self):
            return self._payload

        async def bytes(self):
            return self._data

    async def fetch(url, **options):
        seen.append((url, options))
        if url.endswith("/session/csrf"):
            return Response(200, {"ok": True, "csrf": "c-123"})
        if url.endswith("/rpc"):
            request = json.loads(options["body"])
            if request["method"] == links.RPC_OBJECT_INFO:
                result = {"ok": True, "object": {"content_sha256": SHA}}
            else:
                result = {"artifact": {"object_uuid": "u1"}}
            return Response(200, {"jsonrpc": "2.0", "id": request["id"], "result": result})
        if url.endswith("/objects/u1"):
            return Response(200, data=PAYLOAD)
        return Response(404, {})

    transport = links.PyodideTransport("https://db.example.org", fetch=fetch)
    [result] = asyncio.run(links.prefetch_async([("mmfdb://artifact/42", SHA)], transport=transport,
                                                cache=cache, local_store=False))
    assert result.ok, result.error
    assert all(options.get("credentials") == "include" for _, options in seen)
    rpc_calls = [options for url, options in seen if url.endswith("/rpc")]
    assert rpc_calls and all(o["headers"]["X-CSRF-Token"] == "c-123" for o in rpc_calls)
    assert not any("Authorization" in (o.get("headers") or {}) for _, o in seen)  # never a token


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def test_a_real_server_end_to_end_with_the_desktop_transport(tmp_path, cache):
    database = tmp_path / "server.db"
    configure_runtime(database_path=database, settings_dir=tmp_path)
    try:
        with MFDatabase(database) as db:
            bootstrap_local_admin(db.conn, user_id="admin", password="Admin123!", commit=True)
        server = make_server("127.0.0.1", 0, create_app(), handler_class=_Quiet)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            from mmfdb.client import HttpJsonRpcClient

            client = HttpJsonRpcClient(base, 10_000)
            token = client.call("mmfdb.security.auth.login",
                                {"user_id": "admin", "password": "Admin123!"})["result"]["token"]
            source = tmp_path / "m.ptu"
            source.write_bytes(PAYLOAD)
            with open(source, "rb") as stream:
                uploaded = client.upload_object(stream, length=len(PAYLOAD), filename="m.ptu",
                                                mime_type=None, metadata=None, token=token)
            object_uuid = (uploaded.get("object") or uploaded)["object_uuid"]
            transport = links.DesktopTransport(base, token)
            [result] = links.prefetch([(f"mmfdb://object/{object_uuid}", SHA)], transport=transport,
                                      cache=cache, local_store=False)
            assert result.ok, result.error
            assert Path(result.path).read_bytes() == PAYLOAD
            assert links.CacheOnlyResolver(cache)(Info("x", SHA), f"mmfdb://object/{object_uuid}")
        finally:
            server.shutdown()
            server.server_close()
    finally:
        reset_runtime_config()


def test_through_ptolib_when_it_is_importable(tmp_path, cache):
    """The pure-Python ptolib reads an mmfdb:// link through the registered resolver."""
    ptolib_python = Path(os.environ.get("PTOLIB_PYTHON", Path.home() / "dev" / "ptolib" / "python"))
    if (ptolib_python / "ptolib").is_dir() and str(ptolib_python) not in sys.path:
        sys.path.insert(0, str(ptolib_python))
    pto = pytest.importorskip("ptolib.pto")
    if not hasattr(pto, "register_link_resolver"):
        pytest.skip("ptolib without remote link targets")
    cache.put_bytes(PAYLOAD, SHA)
    pto.register_link_resolver("mmfdb", links.CacheOnlyResolver(cache))
    try:
        with pto.PtoWriter(tmp_path / "proj.pto") as w:
            uid = w.add_uri_link("mmfdb://artifact/42", len(PAYLOAD), SHA).uid
            gone = w.add_uri_link("mmfdb://artifact/43", len(PAYLOAD), "0" * 64).uid
        with pto.PtoReader(tmp_path / "proj.pto") as r:
            assert r.read(uid) == PAYLOAD
            with pytest.raises(pto.LinkError, match="not fetched yet"):
                r.resolve_link(gone)
    finally:
        pto.unregister_link_resolver("mmfdb")
