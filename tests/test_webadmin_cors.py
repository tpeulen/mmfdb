"""Cross-origin web clients: an explicit CORS allowlist, configurable session-cookie
attributes, the CSRF token of a cookie session, and cookie reads of /objects."""

from __future__ import annotations

import json

import pytest
from test_webadmin import header, login, request

from mmfdb.config import configure_runtime, reset_runtime_config
from mmfdb.repository import MFDatabase
from mmfdb.security.bootstrap import bootstrap_local_admin
from mmfdb.webadmin import WebAdminApp, create_app

WEB = "https://chisurf.example.org"


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "webadmin.db"
    configure_runtime(database_path=path, settings_dir=tmp_path)
    with MFDatabase(path) as db:
        bootstrap_local_admin(db.conn, user_id="admin", password="Admin123!", commit=True)
    yield path
    reset_runtime_config()


@pytest.fixture
def cross_origin(database):
    return WebAdminApp(cors_origins=[WEB], cookie_samesite="None", cookie_secure=True)


def headers_of(response) -> dict[str, str]:
    return {k.lower(): v for k, v in response["headers"]}


def upload(app, token: str, payload: bytes = b"photons") -> str:
    response = request(app, "/objects", method="POST", bearer=token, body=payload,
                       headers={"X-MMFDB-Filename": "m.ptu"})
    assert response["status"] == "201 Created"
    return json.loads(response["body"])["object"]["object_uuid"]


def test_the_default_stays_same_origin_and_strict(database):
    app = create_app()
    cookie_header = None
    response = request(app, "/login", method="POST", form={"user_id": "admin", "password": "Admin123!"})
    cookie_header = header(response, "Set-Cookie")
    assert "SameSite=Strict" in cookie_header and "HttpOnly" in cookie_header
    cookie, token = login(app)
    object_uuid = upload(app, token)
    got = request(app, f"/objects/{object_uuid}", cookie=cookie, headers={"Origin": WEB})
    assert got["status"] == "200 OK"
    assert "access-control-allow-origin" not in headers_of(got)   # no CORS at all by default
    preflight = request(app, f"/objects/{object_uuid}", method="OPTIONS",
                        headers={"Origin": WEB, "Access-Control-Request-Method": "GET"})
    assert preflight["status"] == "403 Forbidden"


def test_an_allowlisted_origin_reads_objects_with_its_session_cookie(cross_origin):
    response = request(cross_origin, "/login", method="POST",
                       form={"user_id": "admin", "password": "Admin123!"})
    set_cookie = header(response, "Set-Cookie")
    assert "SameSite=None" in set_cookie and "Secure" in set_cookie
    cookie, token = login(cross_origin)
    object_uuid = upload(cross_origin, token, b"remote photons")

    got = request(cross_origin, f"/objects/{object_uuid}", cookie=cookie, headers={"Origin": WEB})
    h = headers_of(got)
    assert got["status"] == "200 OK" and got["body"] == b"remote photons"
    assert h["access-control-allow-origin"] == WEB
    assert h["access-control-allow-credentials"] == "true"
    assert "Origin" in h["vary"]

    other = request(cross_origin, f"/objects/{object_uuid}", cookie=cookie,
                    headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in headers_of(other)   # the browser blocks the read

    preflight = request(cross_origin, f"/objects/{object_uuid}", method="OPTIONS",
                        headers={"Origin": WEB, "Access-Control-Request-Method": "GET",
                                 "Access-Control-Request-Headers": "x-csrf-token"})
    p = headers_of(preflight)
    assert preflight["status"] == "204 No Content"
    assert "GET" in p["access-control-allow-methods"]
    assert "X-CSRF-Token" in p["access-control-allow-headers"]
    assert p["access-control-allow-origin"] == WEB
    # Only the data endpoints are open cross-origin, never the admin pages.
    admin = request(cross_origin, "/users", method="OPTIONS",
                    headers={"Origin": WEB, "Access-Control-Request-Method": "GET"})
    assert admin["status"] == "403 Forbidden"


def test_a_cookie_session_gets_its_csrf_token_for_rpc(cross_origin):
    cookie, _ = login(cross_origin)
    anonymous = request(cross_origin, "/session/csrf", headers={"Origin": WEB})
    assert anonymous["status"] == "401 Unauthorized"
    got = request(cross_origin, "/session/csrf", cookie=cookie, headers={"Origin": WEB})
    csrf = json.loads(got["body"])["csrf"]
    assert headers_of(got)["access-control-allow-origin"] == WEB
    body = {"jsonrpc": "2.0", "id": 1, "method": "mmfdb.status", "params": {}}
    refused = request(cross_origin, "/rpc", method="POST", cookie=cookie, json_body=body)
    assert json.loads(refused["body"])["error"]["code"] == -32002          # CSRF still required
    ok = request(cross_origin, "/rpc", method="POST", cookie=cookie, csrf=csrf, json_body=body,
                 headers={"Origin": WEB})
    assert "result" in json.loads(ok["body"])


def test_cookie_writes_to_objects_stay_admin_and_csrf(cross_origin):
    cookie, _ = login(cross_origin)
    no_csrf = request(cross_origin, "/objects", method="POST", cookie=cookie, body=b"x",
                      headers={"X-MMFDB-Filename": "m.ptu"})
    assert no_csrf["status"] == "403 Forbidden"


def test_configuration_is_validated(database, monkeypatch):
    with pytest.raises(ValueError, match="Secure"):
        WebAdminApp(cookie_samesite="None", cookie_secure=False)
    with pytest.raises(ValueError, match="origin"):
        WebAdminApp(cors_origins=["https://ok.example/with/path"])
    with pytest.raises(ValueError):
        WebAdminApp(cookie_samesite="Sometimes")
    monkeypatch.setenv("MMFDB_WEB_CORS_ORIGINS", f"{WEB}, http://localhost:8790")
    monkeypatch.setenv("MMFDB_WEB_COOKIE_SAMESITE", "None")
    monkeypatch.setenv("MMFDB_WEB_SECURE_COOKIE", "1")
    app = create_app()
    assert app.cors_origins == {WEB, "http://localhost:8790"}
    assert app.cookie_samesite == "None" and app.cookie_secure
