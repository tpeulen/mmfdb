"""MMFDB objects as file-link targets: ``mmfdb://artifact/<id>`` and ``mmfdb://object/<uuid>``.

A container (ptolib) may link to an object of an MMFDB server instead of a
local file. ptolib fetches nothing itself: it asks a resolver registered for the
``mmfdb`` scheme for a local path and checks the size and SHA-256 it recorded.
This module is that resolver, in two phases so the same protocol works on the
desktop and in a browser (Pyodide on the page's main thread, which cannot block
on the network):

1. :func:`prefetch` fetches the linked objects into a local cache keyed by
   SHA-256 -- synchronously on the desktop, as a coroutine to ``await`` under
   Pyodide;
2. :func:`resolve` (what :func:`register` hands to ptolib) only reads that cache
   and raises :class:`LinkNotFetched` -- "not fetched yet: <uri>" -- otherwise.

Credentials never travel in the URI or the container. On the desktop the
bearer token comes from the user's MMFDB session (the in-process session
registry, then the OS credential store); in the browser the server's HttpOnly
session cookie authenticates (``credentials="include"``) and the page never
handles a token. A link that recorded a SHA-256 is content-addressed: the
object may come from the local object store or from any server holding it.

Address form: ``mmfdb://artifact/<artifact_id>`` or ``mmfdb://object/<object_uuid>``,
optionally ``?server=<host[:port]>`` (or a full ``http(s)://`` base URL) to name
a server other than the configured one.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

__all__ = [
    "CacheOnlyResolver", "DesktopTransport", "LinkCache", "LinkError", "LinkNotFetched",
    "LinkTarget", "PrefetchResult", "PyodideTransport", "cache_root", "default_transport",
    "is_web", "parse_link_uri", "prefetch", "prefetch_async", "register", "resolve",
    "set_cache_root", "uris_of",
]

SCHEME = "mmfdb"
#: The server's JSON-RPC methods a prefetch uses.
RPC_ARTIFACT, RPC_OBJECT_INFO, RPC_OBJECT_LIST = (
    "mmfdb.v1.artifacts.get", "mmfdb.objects.get_info", "mmfdb.objects.list")
_KINDS = {"artifact", "object"}


class LinkError(RuntimeError):
    """An MMFDB link target that cannot be fetched or does not match its link."""


class LinkNotFetched(LinkError):
    """The resolver was asked for an object that :func:`prefetch` has not cached."""


def is_web() -> bool:
    """Whether this is the browser build (Pyodide)."""
    return sys.platform == "emscripten"


# -- addresses -----------------------------------------------------------------

@dataclass(frozen=True)
class LinkTarget:
    """A parsed ``mmfdb://`` link target."""

    kind: str          # "artifact" or "object"
    ident: str
    server: str = ""   # a base URL, or "" for the configured server

    @property
    def uri(self) -> str:
        suffix = f"?server={quote(self.server, safe=':/')}" if self.server else ""
        return f"{SCHEME}://{self.kind}/{quote(self.ident, safe='')}{suffix}"


def parse_link_uri(uri: str) -> LinkTarget:
    """Parse ``mmfdb://<artifact|object>/<id>[?server=...]``."""
    parts = urlsplit(str(uri))
    if parts.scheme.lower() != SCHEME:
        raise LinkError(f"not an mmfdb link: {uri}")
    kind = parts.netloc.lower()
    ident = parts.path.lstrip("/")
    if kind not in _KINDS or not ident or "/" in ident:
        raise LinkError(f"an mmfdb link names artifact/<id> or object/<uuid>: {uri}")
    server = (parse_qs(parts.query).get("server") or [""])[0]
    return LinkTarget(kind, ident, _server_url(server) if server else "")


def _server_url(server: str) -> str:
    """A base URL from ``host[:port]`` (HTTPS, plain HTTP only for loopback) or a URL."""
    if "://" in server:
        return server.rstrip("/")
    host = server.split(":", 1)[0].lower()
    local = host in {"localhost", "127.0.0.1", "::1"}
    return f"{'http' if local else 'https'}://{server}"


# -- the cache -----------------------------------------------------------------

_CACHE_ROOT: Path | None = None


def cache_root() -> Path:
    """Where fetched objects live: ``set_cache_root``, ``$MMFDB_LINK_CACHE``, or
    ``<MMFDB settings dir>/link-cache`` (private to the user). In the browser the
    host mounts a persistent file system (IDBFS) at the root it sets here."""
    if _CACHE_ROOT is not None:
        return _CACHE_ROOT
    env = os.environ.get("MMFDB_LINK_CACHE")
    if env:
        return Path(os.path.expanduser(env))
    from mmfdb.config import configured_settings_dir

    return configured_settings_dir() / "link-cache"


def set_cache_root(path: str | os.PathLike[str] | None) -> None:
    """Set (or with ``None`` reset) the cache root for this process."""
    global _CACHE_ROOT
    _CACHE_ROOT = Path(path) if path is not None else None


class LinkCache:
    """Objects by SHA-256: ``<root>/<sha[:2]>/<sha>``; every entry verified on entry."""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self.root = Path(root) if root is not None else cache_root()

    def _ensure_root(self) -> None:
        if not self.root.exists():
            self.root.mkdir(parents=True, exist_ok=True)
            if not is_web():
                os.chmod(self.root, 0o700)

    def path_for(self, sha256: str) -> Path:
        sha = _check_sha(sha256)
        return self.root / sha[:2] / sha

    def get(self, sha256: str) -> Path | None:
        if not sha256:
            return None
        path = self.path_for(sha256)
        return path if path.is_file() else None

    def put_bytes(self, data: bytes, sha256: str) -> Path:
        sha = _check_sha(sha256)
        if hashlib.sha256(data).hexdigest() != sha:
            raise LinkError(f"fetched bytes do not have SHA-256 {sha}")
        return self._commit(lambda handle: handle.write(data), sha)

    def put_file(self, source: Path, sha256: str) -> Path:
        sha = _check_sha(sha256)
        if _sha256_file(source) != sha:
            raise LinkError(f"{source} does not have SHA-256 {sha}")

        def copy(handle):
            with open(source, "rb") as src:
                shutil.copyfileobj(src, handle, 1 << 20)

        return self._commit(copy, sha)

    def _commit(self, write, sha: str) -> Path:
        self._ensure_root()
        target = self.path_for(sha)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".fetch-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                write(handle)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return target


def _check_sha(sha256: str) -> str:
    sha = str(sha256).lower()
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise LinkError(f"not a SHA-256: {sha256!r}")
    return sha


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# -- transports ----------------------------------------------------------------

class DesktopTransport:
    """http.client against one server, a bearer token from the user's session."""

    def __init__(self, base_url: str, token: str, *, allow_insecure_http: bool = False,
                 timeout_ms: int = 60_000) -> None:
        from mmfdb.client import HttpJsonRpcClient

        self.base_url = base_url
        self._client = HttpJsonRpcClient(base_url, timeout_ms, allow_insecure_http=allow_insecure_http)
        self._token = token

    async def rpc(self, method: str, params: dict[str, Any]) -> Any:
        return _unwrap(method, self._client.call(method, {**params, "auth": {"token": self._token}}))

    async def download(self, object_uuid: str) -> bytes:
        return self._client.download_object(object_uuid, token=self._token)


class PyodideTransport:
    """``fetch`` against one server, authenticated by its HttpOnly session cookie.

    The page never sees a token: requests carry ``credentials="include"``, and
    JSON-RPC sends the CSRF token the server hands out at ``/session/csrf`` to
    an allowed origin. ``fetch`` defaults to ``pyodide.http.pyfetch``; tests
    inject a fake with the same shape (``await fetch(url, **options)`` returning
    an object with ``status``, ``await .json()`` and ``await .bytes()``).
    """

    def __init__(self, base_url: str, fetch=None) -> None:
        self.base_url = base_url.rstrip("/")
        self._fetch = fetch
        self._csrf: str | None = None
        self._id = 0

    async def _get_fetch(self):
        if self._fetch is None:
            from pyodide.http import pyfetch  # type: ignore[import-not-found]

            self._fetch = pyfetch
        return self._fetch

    async def _csrf_token(self) -> str:
        if self._csrf is None:
            fetch = await self._get_fetch()
            response = await fetch(f"{self.base_url}/session/csrf", method="GET", credentials="include")
            payload = await response.json()
            if response.status >= 400 or not payload.get("csrf"):
                raise LinkError(f"no MMFDB session at {self.base_url} (log in first)")
            self._csrf = str(payload["csrf"])
        return self._csrf

    async def rpc(self, method: str, params: dict[str, Any]) -> Any:
        fetch = await self._get_fetch()
        csrf = await self._csrf_token()
        self._id += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        response = await fetch(f"{self.base_url}/rpc", method="POST", credentials="include",
                               headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
                               body=body)
        return _unwrap(method, await response.json())

    async def download(self, object_uuid: str) -> bytes:
        fetch = await self._get_fetch()
        response = await fetch(f"{self.base_url}/objects/{quote(object_uuid, safe='')}",
                               method="GET", credentials="include")
        if response.status >= 400:
            raise LinkError(f"object {object_uuid}: HTTP {response.status}")
        return bytes(await response.bytes())


def _unwrap(method: str, envelope: Any) -> Any:
    """The result of a JSON-RPC envelope (or a bare service payload); errors raise."""
    if isinstance(envelope, dict) and "error" in envelope and "result" not in envelope:
        error = envelope["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise LinkError(f"{method}: {message}")
    result = envelope.get("result", envelope) if isinstance(envelope, dict) else envelope
    if isinstance(result, dict) and result.get("ok") is False:
        raise LinkError(f"{method}: {result.get('error') or 'failed'}")
    return result


def default_transport(server: str = ""):
    """The transport for ``server`` (or the configured MMFDB server) on this host."""
    from mmfdb.config import ClientConfig, ConfigError, load_client_config

    try:
        config = load_client_config()
    except ConfigError:
        config = ClientConfig()
    base = server or config.base_url
    if is_web():
        return PyodideTransport(base)
    parts = urlsplit(base)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    token = _desktop_token(parts.hostname or "", port, config.username)
    if not token:
        raise LinkError(f"no MMFDB session for {base} (log in first)")
    return DesktopTransport(base, token, allow_insecure_http=config.allow_insecure_http)


def _desktop_token(host: str, port: int, user_id: str) -> str | None:
    from mmfdb.security.credentials import (
        load_runtime_session_token,
        load_session_token,
    )

    return load_runtime_session_token(host, port, user_id) or load_session_token(host, port, user_id)


# -- prefetch ------------------------------------------------------------------

@dataclass
class PrefetchResult:
    """One item of :func:`prefetch`: the cached path, or why there is none."""

    uri: str
    sha256: str = ""
    path: str = ""
    source: str = ""     # "cache", "local store" or the server's base URL
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.path)


@dataclass
class _Item:
    uri: str
    sha256: str = ""
    extra: dict = field(default_factory=dict)


def _items(items) -> list[_Item]:
    """URIs, ``(uri, sha256)`` pairs, or link records with ``path``/``uri`` and ``sha256``."""
    if isinstance(items, (str, tuple)) or hasattr(items, "sha256"):
        items = [items]
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(_Item(item))
        elif isinstance(item, tuple):
            out.append(_Item(str(item[0]), str(item[1] or "")))
        else:
            path = str(getattr(item, "path", "") or "")
            uri = path if path.lower().startswith(f"{SCHEME}://") else str(getattr(item, "uri", "") or "")
            out.append(_Item(uri, str(getattr(item, "sha256", "") or "")))
    return [i for i in out if i.uri.lower().startswith(f"{SCHEME}://")]


async def prefetch_async(items, *, transport=None, cache: LinkCache | None = None,
                         local_store: bool | None = None) -> list[PrefetchResult]:
    """Fetch ``mmfdb://`` link targets into the cache; never raises per item.

    ``items`` are URIs, ``(uri, sha256)`` pairs or link records (anything with
    ``path``/``uri`` and ``sha256``, e.g. ptolib's ``LinkInfo``). A known
    SHA-256 is looked up in the cache, then (desktop) the local object store,
    then on the server; a server object must have the link's SHA-256.
    """
    cache = cache or LinkCache()
    if local_store is None:
        local_store = not is_web()
    transports: dict[str, Any] = {}
    results = []
    for item in _items(items):
        result = PrefetchResult(item.uri, item.sha256)
        try:
            await _fetch_one(item, result, cache, transports, transport, local_store)
        except Exception as exc:  # noqa: BLE001 - each item reports its own failure
            result.error = str(exc)
        results.append(result)
    return results


async def _fetch_one(item: _Item, result: PrefetchResult, cache: LinkCache, transports: dict,
                     transport, local_store: bool) -> None:
    target = parse_link_uri(item.uri)
    if item.sha256 and (hit := cache.get(item.sha256)) is not None:
        result.path, result.source = str(hit), "cache"
        return
    if item.sha256 and local_store and (local := _local_object(item.sha256)) is not None:
        result.path, result.source = str(cache.put_file(local, item.sha256)), "local store"
        return
    if transport is None:
        if target.server not in transports:
            transports[target.server] = default_transport(target.server)
        server = transports[target.server]
    else:
        server = transport
    object_uuid = target.ident
    if target.kind == "artifact":
        try:
            artifact = (await server.rpc(RPC_ARTIFACT, {"artifact_id": target.ident})).get("artifact") or {}
        except LinkError:
            artifact = {}
        object_uuid = artifact.get("object_uuid") or ""
        if not object_uuid and item.sha256:   # content-addressed: any object with these bytes
            found = await server.rpc(RPC_OBJECT_LIST, {"content_sha256": item.sha256, "limit": 1})
            objects = found.get("objects") or []
            object_uuid = objects[0]["object_uuid"] if objects else ""
        if not object_uuid:
            raise LinkError(f"{item.uri}: no stored object for artifact {target.ident}")
    info = (await server.rpc(RPC_OBJECT_INFO, {"object_uuid": object_uuid})).get("object") or {}
    expected = str(info.get("content_sha256") or "").lower()
    if item.sha256 and expected and expected != item.sha256.lower():
        raise LinkError(f"{item.uri}: the server's object is not the linked file (SHA-256 differs)")
    expected = item.sha256.lower() or expected
    if not expected:
        raise LinkError(f"{item.uri}: no SHA-256 to check the object against")
    if (hit := cache.get(expected)) is not None:
        result.path, result.source, result.sha256 = str(hit), "cache", expected
        return
    data = await server.download(object_uuid)
    result.path = str(cache.put_bytes(data, expected))
    result.source, result.sha256 = getattr(server, "base_url", "server"), expected


def _local_object(sha256: str) -> Path | None:
    """The local object store's file with this content, if any (desktop only)."""
    try:
        from mmfdb.repository import MFDatabase
        from mmfdb.store.database_resolver import resolve_database_path

        database = resolve_database_path()
        if not Path(database).is_file():
            return None
        with MFDatabase(str(database)) as db:
            row = db.conn.execute(
                "SELECT object_uuid FROM mmfdb_object WHERE content_sha256 = ? LIMIT 1",
                (sha256.lower(),)).fetchone()
            return Path(db.get_object_path(row["object_uuid"])) if row else None
    except Exception:  # noqa: BLE001 - no local store is a miss, not an error
        return None


def _run(coro):
    """Drive a coroutine that never suspends (desktop transports are synchronous)."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise RuntimeError("an MMFDB transport suspended; use prefetch_async under an event loop")


def prefetch(items, **kwargs):
    """:func:`prefetch_async`, run to completion on the desktop; under Pyodide
    the coroutine itself (``await mmfdb.links.prefetch(...)``)."""
    coro = prefetch_async(items, **kwargs)
    return coro if is_web() else _run(coro)


# -- the resolver ptolib calls ------------------------------------------------

class CacheOnlyResolver:
    """``resolver(info, uri) -> path``: reads the cache, never the network."""

    def __init__(self, cache: LinkCache | None = None) -> None:
        self.cache = cache

    def __call__(self, info, uri: str) -> str:
        cache = self.cache or LinkCache()
        sha = str(getattr(info, "sha256", "") or "")
        hit = cache.get(sha) if sha else None
        if hit is None:
            raise LinkNotFetched(f"not fetched yet: {uri} (mmfdb.links.prefetch fetches it)")
        return str(hit)


resolve = CacheOnlyResolver()


def register(*modules) -> list[str]:
    """Register the ``mmfdb`` scheme with ptolib's link-resolver registry.

    Each module (``ptolib``, ``ptolib.pto``, ``tttrlib`` -- any with a
    ``register_link_resolver``) gets :data:`resolve`; with no argument, those of
    ptolib and tttrlib that import. Returns the names registered with.
    """
    if not modules:
        found = []
        for name in ("ptolib", "tttrlib"):
            try:
                found.append(__import__(name))
            except ImportError:
                continue
        modules = tuple(found)
    done = []
    for module in modules:
        hook = getattr(module, "register_link_resolver", None)
        if hook is not None:
            hook(SCHEME, resolve)
            done.append(getattr(module, "__name__", str(module)))
    return done


def uris_of(links: Iterable[Any]) -> list[str]:
    """The ``mmfdb://`` targets among link records (``path`` or fallback ``uri``)."""
    return [i.uri for i in _items(list(links))]
