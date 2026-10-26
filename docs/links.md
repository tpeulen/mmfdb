# Linked objects: `mmfdb://` targets

A ptolib container may *link* to a file instead of carrying it, and the link's
target may be an MMFDB object: `mmfdb://artifact/<artifact_id>` or
`mmfdb://object/<object_uuid>`, optionally `?server=<host[:port]>` (or a full
`https://` base URL) for a server other than the configured one. ptolib records
the object's size and SHA-256 and fetches nothing itself; {mod}`mmfdb.links`
is the resolver it calls for the `mmfdb` scheme.

## Two phases, every host

1. `mmfdb.links.prefetch(items)` fetches the targets into a local cache keyed
   by SHA-256. Items are URIs, `(uri, sha256)` pairs or link records (ptolib's
   `LinkInfo`). It returns one `PrefetchResult` per item (`path`, `source`,
   `error`) and never raises for a single item. On the desktop it runs to
   completion; in the browser (Pyodide, `sys.platform == "emscripten"`) it
   returns a coroutine to `await` -- the page's main thread cannot block on the
   network.
2. `mmfdb.links.register()` hands `mmfdb.links.resolve` to ptolib's (and
   tttrlib's) `register_link_resolver`. That resolver only reads the cache:
   an object not prefetched raises `LinkNotFetched` ("not fetched yet: <uri>").
   ptolib then checks size and SHA-256 like any linked file.

A link that recorded a SHA-256 is content-addressed: the bytes may come from
the cache, from the local object store (desktop), from the artifact's object on
the server, or from any object on the server with that content
(`mmfdb.objects.list` with `content_sha256`). A server object whose SHA-256
differs from the link is refused.

## Credentials

Never in the URI and never in the container. The desktop transport
(`DesktopTransport`, http.client) sends the user's bearer token from the
in-process session registry, then the OS credential store, for the configured
user and server. The browser transport (`PyodideTransport`, `pyodide.http.pyfetch`)
sends `credentials="include"`: the server's HttpOnly session cookie
authenticates and the page never handles a token; JSON-RPC carries the CSRF
token from `/session/csrf`. The server must allow the page's origin (see
{doc}`webadmin`, "Web clients on another origin").

## The cache

`<MMFDB settings dir>/link-cache` (honours `MMFDB_SETTINGS_DIR`; created
private, `0700`), or `$MMFDB_LINK_CACHE`, or `mmfdb.links.set_cache_root(path)`
-- the browser host mounts a persistent file system (IDBFS) at the root it sets.
Every entry is verified against its SHA-256 when it enters the cache.
