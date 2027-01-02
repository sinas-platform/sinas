"""Per-user connector OAuth started by an external app (browser hop on the Sinas host).

An app that talks to Sinas server-side can't place the browser-binding cookie, so it
calls POST .../oauth/start, opens the returned start_url in a popup, receives a
completion code by postMessage (sent to its allowlisted origin only) and redeems it at
POST .../oauth/complete as the same user. These tests drive that flow end to end over
the real routes, with the provider's token endpoint stubbed by httpx.MockTransport, and
pin the security properties: cookie binding still enforced, single-use tickets and
codes, nothing stored until completion, completion only by the initiating user.
"""
import asyncio
import json
import re
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core import oauth_state
from app.core.config import normalize_origin, settings
from app.core.encryption import encryption_service
from app.core.redis import get_redis
from app.models.connector import Connector
from app.models.connector_oauth_token import ConnectorOAuthToken
from app.models.secret import Secret
from app.models.user import User, UserRole
from app.services.connector_service import connector_service
from tests.conftest import auth_headers

APP_ORIGIN = "https://app.example.test"
AUTHORIZE_URL = "https://provider.example.test/oauth/authorize"
TOKEN_URL = "https://provider.example.test/oauth/token"
ACCESS_TOKEN = "provider-access-token-do-not-leak"
REFRESH_TOKEN = "provider-refresh-token-do-not-leak"


@pytest.fixture(autouse=True)
def _allow_app_origin(monkeypatch):
    monkeypatch.setattr(settings, "connector_oauth_allowed_origins", f"{APP_ORIGIN}, https://other.example.test")
    monkeypatch.setattr(settings, "oauth_bind_browser_session", True)


@pytest.fixture
def token_endpoint(monkeypatch):
    """Stub the provider token endpoint; records every request it receives."""
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_URL
        calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS_TOKEN,
                "refresh_token": REFRESH_TOKEN,
                "expires_in": 3600,
                "scope": "read",
                "token_type": "Bearer",
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(connector_service, "_get_client", lambda: client)
    return calls


@pytest_asyncio.fixture
async def connector(db, admin_user) -> Connector:
    secret = Secret(
        user_id=admin_user.id,
        name=f"OAUTH_HOP_SECRET_{uuid.uuid4().hex[:6]}",
        encrypted_value=encryption_service.encrypt("client-secret"),
        visibility="shared",
    )
    db.add(secret)
    await db.flush()
    row = Connector(
        user_id=admin_user.id,
        namespace="default",
        name=f"hop-{uuid.uuid4().hex[:8]}",
        base_url="https://api.provider.example.test",
        auth={
            "type": "oauth2_authorization_code",
            "authorize_url": AUTHORIZE_URL,
            "token_url": TOKEN_URL,
            "client_id": "cid",
            "secret": secret.name,
            "scopes": ["read"],
        },
    )
    db.add(row)
    await db.flush()
    return row


@pytest_asyncio.fixture
async def other_admin(db, admin_role) -> User:
    """A second user who can read the same connector (so only the user check refuses)."""
    user = User(email=f"other-{uuid.uuid4().hex[:8]}@example.com")
    db.add(user)
    await db.flush()
    db.add(UserRole(role_id=admin_role.id, user_id=user.id, active=True))
    await db.flush()
    return user


def _base(c: Connector) -> str:
    return f"/api/v1/connectors/{c.namespace}/{c.name}/oauth"


def _path_and_query(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


async def _start(client, user, c, origin=APP_ORIGIN):
    body = {"origin": origin} if origin is not None else None
    return await client.post(f"{_base(c)}/start", json=body, headers=auth_headers(user))


async def _browser_to_provider(client, start_url: str):
    """The popup opens start_url: returns (response, binding cookie, state)."""
    resp = await client.get(_path_and_query(start_url), follow_redirects=False)
    cookie = state = None
    if resp.status_code == 302:
        state = parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]
        cookie = resp.cookies.get(oauth_state.bind_cookie_name(state))
    return resp, cookie, state


async def _callback(
    client, state: str, cookie: str | None, code: str = "provider-code", extra_cookies: str = ""
):
    client.cookies.clear()
    jar = [f"{oauth_state.bind_cookie_name(state)}={cookie}"] if cookie else []
    if extra_cookies:
        jar.append(extra_cookies)
    headers = {"Cookie": "; ".join(jar)} if jar else {}
    return await client.get(
        "/auth/connectors/oauth/callback", params={"code": code, "state": state}, headers=headers
    )


def _posted_message(page: str) -> tuple[dict, str]:
    """(message, targetOrigin) from the result page's postMessage call."""
    m = re.search(r"postMessage\(\s*(\{.*?\}),\s*(\"[^\"]*\")\);", page, re.S)
    assert m, page
    return json.loads(m.group(1)), json.loads(m.group(2))


async def _token_row(db, c, user):
    return (
        await db.execute(
            select(ConnectorOAuthToken).where(
                ConnectorOAuthToken.connector_id == c.id, ConnectorOAuthToken.user_id == user.id
            )
        )
    ).scalar_one_or_none()


async def _run_to_completion_code(client, user, c) -> str:
    resp = await _start(client, user, c)
    assert resp.status_code == 200, resp.text
    _, cookie, state = await _browser_to_provider(client, resp.json()["start_url"])
    page = await _callback(client, state, cookie)
    assert page.status_code == 200, page.text
    message, _ = _posted_message(page.text)
    return message["completion_code"]


async def test_happy_path_end_to_end(client, db, admin_user, connector, token_endpoint):
    resp = await _start(client, admin_user, connector)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["start_url"].startswith(
        f"{settings.public_base_url}/auth/connectors/oauth/start?ticket="
    )
    assert 60 <= body["expires_in"] <= 120

    redirect, cookie, state = await _browser_to_provider(client, body["start_url"])
    assert redirect.status_code == 302
    assert redirect.headers["location"].startswith(AUTHORIZE_URL + "?")
    provider_params = parse_qs(urlsplit(redirect.headers["location"]).query)
    assert provider_params["code_challenge_method"] == ["S256"]
    assert cookie and state
    set_cookie = redirect.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie

    page = await _callback(client, state, cookie)
    assert page.status_code == 200, page.text
    assert page.headers["cache-control"] == "no-store"
    message, target = _posted_message(page.text)
    assert target == APP_ORIGIN  # never "*"
    assert message["type"] == "connector-oauth" and message["status"] == "success"
    code = message["completion_code"]
    assert code

    # The provider got the code with this flow's PKCE verifier and our redirect URI.
    assert token_endpoint[-1]["code"] == "provider-code"
    assert token_endpoint[-1]["code_verifier"]
    assert token_endpoint[-1]["redirect_uri"] == connector_service.oauth_redirect_uri()

    # Exchanged but not live: nothing stored, and Redis holds no plaintext token.
    assert await _token_row(db, connector, admin_user) is None
    status = await client.get(f"{_base(connector)}/status", headers=auth_headers(admin_user))
    assert status.json()["connected"] is False
    redis = await get_redis()
    async for key in redis.scan_iter("connector_oauth_*"):
        raw = await redis.get(key)
        assert ACCESS_TOKEN not in (raw or "") and REFRESH_TOKEN not in (raw or "")

    done = await client.post(
        f"{_base(connector)}/complete", json={"completion_code": code}, headers=auth_headers(admin_user)
    )
    assert done.status_code == 200, done.text
    assert done.json()["connected"] is True
    row = await _token_row(db, connector, admin_user)
    assert row is not None
    assert encryption_service.decrypt(row.encrypted_access_token) == ACCESS_TOKEN
    assert encryption_service.decrypt(row.encrypted_refresh_token) == REFRESH_TOKEN
    assert row.scope == "read" and row.expires_at is not None

    status = await client.get(f"{_base(connector)}/status", headers=auth_headers(admin_user))
    assert status.json()["connected"] is True


async def test_origin_not_in_allowlist_refused_at_start(client, admin_user, connector):
    resp = await _start(client, admin_user, connector, origin="https://evil.example.test")
    assert resp.status_code == 400
    # Not an origin at all (path/query smuggling) is refused before the allowlist check.
    resp = await _start(client, admin_user, connector, origin=f"{APP_ORIGIN}/cb?x=1")
    assert resp.status_code == 422


async def test_start_defaults_to_console_origin(client, admin_user, connector, token_endpoint):
    resp = await _start(client, admin_user, connector, origin=None)
    assert resp.status_code == 200, resp.text
    _, cookie, state = await _browser_to_provider(client, resp.json()["start_url"])
    page = await _callback(client, state, cookie)
    _, target = _posted_message(page.text)
    assert target == normalize_origin(settings.public_console_url, strip_path=True)


async def test_reused_ticket_refused(client, admin_user, connector):
    start_url = (await _start(client, admin_user, connector)).json()["start_url"]
    first, _, _ = await _browser_to_provider(client, start_url)
    assert first.status_code == 302
    again, cookie, _ = await _browser_to_provider(client, start_url)
    assert again.status_code == 400
    assert "location" not in again.headers and cookie is None
    assert "expired or was already used" in again.text


async def test_expired_ticket_refused(client, admin_user, connector):
    start_url = (await _start(client, admin_user, connector)).json()["start_url"]
    ticket = parse_qs(urlsplit(start_url).query)["ticket"][0]
    redis = await get_redis()
    assert await redis.pexpire(oauth_state._TICKET_PREFIX + ticket, 1)
    await asyncio.sleep(0.05)
    resp, cookie, _ = await _browser_to_provider(client, start_url)
    assert resp.status_code == 400 and "location" not in resp.headers and cookie is None


async def test_unknown_ticket_refused(client):
    resp = await client.get("/auth/connectors/oauth/start", params={"ticket": "nope"}, follow_redirects=False)
    assert resp.status_code == 400 and "location" not in resp.headers


async def test_callback_without_cookie_still_refused(client, db, admin_user, connector, token_endpoint):
    start_url = (await _start(client, admin_user, connector)).json()["start_url"]
    _, _, state = await _browser_to_provider(client, start_url)
    page = await _callback(client, state, cookie=None)
    assert page.status_code == 400
    message, target = _posted_message(page.text)
    assert message == {"type": "connector-oauth", "status": "error"}
    assert target == APP_ORIGIN
    assert token_endpoint == []  # never reached the provider
    assert await _token_row(db, connector, admin_user) is None


async def test_complete_by_wrong_user_refused_and_burns_code(
    client, db, admin_user, other_admin, connector, token_endpoint
):
    code = await _run_to_completion_code(client, admin_user, connector)
    wrong = await client.post(
        f"{_base(connector)}/complete", json={"completion_code": code}, headers=auth_headers(other_admin)
    )
    assert wrong.status_code == 404
    assert await _token_row(db, connector, other_admin) is None
    assert await _token_row(db, connector, admin_user) is None
    # Single use whatever the outcome: a misdirected attempt burns the code.
    after = await client.post(
        f"{_base(connector)}/complete", json={"completion_code": code}, headers=auth_headers(admin_user)
    )
    assert after.status_code == 404


async def test_completion_code_reuse_refused(client, admin_user, connector, token_endpoint):
    code = await _run_to_completion_code(client, admin_user, connector)
    first = await client.post(
        f"{_base(connector)}/complete", json={"completion_code": code}, headers=auth_headers(admin_user)
    )
    assert first.status_code == 200
    again = await client.post(
        f"{_base(connector)}/complete", json={"completion_code": code}, headers=auth_headers(admin_user)
    )
    assert again.status_code == 404


async def test_complete_for_another_connector_refused(client, db, admin_user, connector, token_endpoint):
    code = await _run_to_completion_code(client, admin_user, connector)
    twin = Connector(
        user_id=admin_user.id, namespace="default", name=f"twin-{uuid.uuid4().hex[:8]}",
        base_url="https://api.provider.example.test", auth=dict(connector.auth),
    )
    db.add(twin)
    await db.flush()
    resp = await client.post(
        f"{_base(twin)}/complete", json={"completion_code": code}, headers=auth_headers(admin_user)
    )
    assert resp.status_code == 404
    assert await _token_row(db, twin, admin_user) is None


async def test_console_flow_unchanged(client, db, admin_user, connector, token_endpoint):
    resp = await client.post(f"{_base(connector)}/authorize", headers=auth_headers(admin_user))
    assert resp.status_code == 200, resp.text
    state = parse_qs(urlsplit(resp.json()["authorize_url"]).query)["state"][0]
    cookie = resp.cookies.get(oauth_state.bind_cookie_name(state))
    page = await _callback(client, state, cookie)
    assert page.status_code == 200, page.text
    message, target = _posted_message(page.text)
    assert message == {"type": "connector-oauth", "status": "success"}
    assert "completion_code" not in page.text
    assert target == "*"
    # Console flows store the token straight away, as before.
    assert await _token_row(db, connector, admin_user) is not None


async def test_normalize_origin():
    assert normalize_origin("HTTPS://App.Example.test:443/") == "https://app.example.test"
    assert normalize_origin("http://localhost:3000") == "http://localhost:3000"
    assert normalize_origin("https://a.test/path") is None
    assert normalize_origin("https://u:p@a.test") is None
    assert normalize_origin("javascript:alert(1)") is None
    assert normalize_origin("*") is None
    assert normalize_origin("https://a.test/ui", strip_path=True) == "https://a.test"


async def _console_begin(client, user, c) -> tuple[str, str]:
    """Begin a console flow: returns (state, binding cookie)."""
    resp = await client.post(f"{_base(c)}/authorize", headers=auth_headers(user))
    assert resp.status_code == 200, resp.text
    state = parse_qs(urlsplit(resp.json()["authorize_url"]).query)["state"][0]
    cookie = resp.cookies.get(oauth_state.bind_cookie_name(state))
    assert cookie
    return state, cookie


async def test_overlapping_sign_ins_keep_their_own_cookies(
    client, db, admin_user, connector, token_endpoint
):
    # A second sign-in starts while the first consent screen is still open: an app flow
    # and a console flow, each with its own binding cookie. Neither overwrites the other.
    resp = await _start(client, admin_user, connector)
    _, app_cookie, app_state = await _browser_to_provider(client, resp.json()["start_url"])
    console_state, console_cookie = await _console_begin(client, admin_user, connector)
    assert oauth_state.bind_cookie_name(app_state) != oauth_state.bind_cookie_name(console_state)
    both = (
        f"{oauth_state.bind_cookie_name(app_state)}={app_cookie}; "
        f"{oauth_state.bind_cookie_name(console_state)}={console_cookie}"
    )

    # The app flow's callback arrives first, with both cookies in the browser.
    client.cookies.clear()
    page = await client.get(
        "/auth/connectors/oauth/callback",
        params={"code": "c1", "state": app_state},
        headers={"Cookie": both},
    )
    message, _ = _posted_message(page.text)
    assert message["status"] == "success", page.text
    # It clears only its own cookie.
    cleared = page.headers.get_list("set-cookie")
    assert any(h.startswith(oauth_state.bind_cookie_name(app_state) + "=") for h in cleared)
    assert not any(h.startswith(oauth_state.bind_cookie_name(console_state) + "=") for h in cleared)

    page = await _callback(client, console_state, console_cookie, code="c2")
    message, _ = _posted_message(page.text)
    assert message == {"type": "connector-oauth", "status": "success"}


async def test_failed_callback_leaves_other_flows_cookie(client, db, admin_user, connector, token_endpoint):
    first_state, _ = await _console_begin(client, admin_user, connector)
    second_state, second_cookie = await _console_begin(client, admin_user, connector)
    # The first callback arrives without its cookie: refused, and only its own cookie is cleared.
    page = await _callback(
        client, first_state, None,
        extra_cookies=f"{oauth_state.bind_cookie_name(second_state)}={second_cookie}",
    )
    assert "could not be verified" in page.text
    cleared = page.headers.get_list("set-cookie")
    assert not any(h.startswith(oauth_state.bind_cookie_name(second_state) + "=") for h in cleared)
    page = await _callback(client, second_state, second_cookie)
    message, _ = _posted_message(page.text)
    assert message == {"type": "connector-oauth", "status": "success"}


async def test_parked_token_expiry_counts_from_exchange(client, db, admin_user, connector, token_endpoint):
    code = await _run_to_completion_code(client, admin_user, connector)
    # The app redeems the code four minutes after the provider issued the token.
    redis = await get_redis()
    key = oauth_state._COMPLETION_PREFIX + code
    entry = json.loads(await redis.get(key))
    issued = entry["obtained_at"] - 240
    entry["obtained_at"] = issued
    await redis.set(key, json.dumps(entry), ex=60)

    resp = await client.post(
        f"{_base(connector)}/complete", json={"completion_code": code}, headers=auth_headers(admin_user)
    )
    assert resp.status_code == 200, resp.text
    row = await _token_row(db, connector, admin_user)
    # expires_in=3600 from the stub, counted from when the token was issued.
    assert abs(row.expires_at.timestamp() - (issued + 3600)) < 5
