"""Short-lived, single-use state for the connector OAuth authorization-code flow.

The provider does not send our bearer token on its redirect, so we cannot authenticate
the callback directly. Instead the authenticated "begin" endpoint mints an opaque state,
stores the initiating user + connector (and the PKCE verifier) in Redis under it, and the
public callback looks the request back up by state. State is deleted on first use (CSRF /
replay protection) and expires on its own after STATE_TTL_SECONDS.

The state also carries a `browser_nonce` that the begin endpoint sets as an HttpOnly
cookie in the initiating browser; the callback requires the cookie to match. This binds
the flow to the browser that started it, preventing OAuth account-linking / login-CSRF:
an attacker who mints a state and hands its authorize URL to a victim cannot capture the
victim's tokens, because the victim's browser won't carry the attacker's nonce cookie.

External apps (which call Sinas server-side, so can't place that cookie in the person's
browser) use a browser hop instead:

1. The app's server calls the authenticated `oauth/start`; Sinas stores a start *ticket*
   (user, connector, the app's allowlisted origin) and returns a URL on the Sinas host.
2. The app's page opens that URL in a popup. The public start route consumes the ticket,
   mints the state exactly as `oauth/authorize` does (marked `external`, carrying the
   origin), sets the nonce cookie on the Sinas host and redirects to the provider. The
   cookie binding is unchanged from here on.
3. The callback exchanges the code but does NOT store the token: it parks it, encrypted,
   under a single-use *completion code* and postMessages that code to the stored origin
   only (never "*").
4. The app's server calls the authenticated `oauth/complete` with the code; only the user
   who started the flow can redeem it, and only then does the token become live.

A start ticket alone would not stop account-linking (an attacker can mint one and send a
victim the start URL — the victim's browser then gets the cookie). Step 4 is what does: the
code only reaches a window of the allowlisted origin, and it is only redeemable by the
user who minted the ticket, so it proves the completing browser belongs to that user's
session in the app.
"""
import base64
import hashlib
import json
import secrets
from typing import Optional

from app.core.redis import get_redis

STATE_TTL_SECONDS = 600  # 10 minutes to complete the consent screen
START_TICKET_TTL_SECONDS = 90  # from the app's server call to its popup opening start_url
COMPLETION_TTL_SECONDS = 300  # from the callback to the app's server calling complete
BIND_COOKIE_NAME = "sinas_coauth"  # prefix of the per-flow HttpOnly browser-binding cookie
_KEY_PREFIX = "connector_oauth_state:"
_TICKET_PREFIX = "connector_oauth_ticket:"
_COMPLETION_PREFIX = "connector_oauth_completion:"


def generate_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) for PKCE S256."""
    verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


async def store_state(
    *,
    user_id: str,
    namespace: str,
    name: str,
    code_verifier: str,
    browser_nonce: str,
    origin: Optional[str] = None,
) -> str:
    """Persist flow context under a fresh opaque state token and return the token.

    `origin` marks an external-app flow (see module docstring): the callback then parks
    the token behind a completion code for that origin instead of storing it.
    """
    state = secrets.token_urlsafe(32)
    context = {
        "user_id": user_id,
        "namespace": namespace,
        "name": name,
        "code_verifier": code_verifier,
        "browser_nonce": browser_nonce,
    }
    if origin:
        context["external"] = True
        context["origin"] = origin
    redis = await get_redis()
    await redis.set(_KEY_PREFIX + state, json.dumps(context), ex=STATE_TTL_SECONDS)
    return state


def generate_browser_nonce() -> str:
    """Return an opaque nonce to bind an authorization flow to one browser."""
    return secrets.token_urlsafe(32)


async def _consume(key: str) -> Optional[dict]:
    redis = await get_redis()
    # GETDEL makes every token here single-use, even under concurrent requests.
    raw = await redis.getdel(key)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


async def consume_state(state: str) -> Optional[dict]:
    """Fetch and delete the flow context for a state. Returns None if unknown/expired."""
    if not state:
        return None
    return await _consume(_KEY_PREFIX + state)


async def begin_flow(
    connector, *, user_id: str, origin: Optional[str] = None
) -> tuple[Optional[str], str, str]:
    """Mint PKCE + browser nonce + state for `connector`; return (provider URL, nonce, state).

    The URL is None when the connector's OAuth config is incomplete. The caller must set
    the nonce as the binding cookie (see set_bind_cookie) on the browser that will be sent
    to the provider.
    """
    from app.services.connector_service import connector_service

    verifier, challenge = generate_pkce_pair()
    browser_nonce = generate_browser_nonce()
    state = await store_state(
        user_id=user_id,
        namespace=connector.namespace,
        name=connector.name,
        code_verifier=verifier,
        browser_nonce=browser_nonce,
        origin=origin,
    )
    url = connector_service.build_authorize_url(connector.auth or {}, state, challenge)
    return url, browser_nonce, state


def bind_cookie_name(state: str) -> str:
    """The binding cookie's name for one flow.

    Each flow gets its own cookie, so a second sign-in started while the first consent
    screen is still open (another connector, or a second app) doesn't overwrite the first
    flow's nonce, and a failed callback only clears its own.
    """
    return f"{BIND_COOKIE_NAME}_{hashlib.sha256(state.encode()).hexdigest()[:16]}"


def set_bind_cookie(response, browser_nonce: str, state: str, *, secure: bool) -> None:
    """Set the HttpOnly browser-binding cookie the callback checks against the state."""
    response.set_cookie(
        key=bind_cookie_name(state),
        value=browser_nonce,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        secure=secure,
        samesite="lax",  # sent on the provider's top-level GET redirect back to the callback
        path="/",
    )


async def store_start_ticket(*, user_id: str, namespace: str, name: str, origin: str) -> str:
    """Persist an external-app start ticket; return the opaque ticket."""
    ticket = secrets.token_urlsafe(32)
    payload = json.dumps(
        {"user_id": user_id, "namespace": namespace, "name": name, "origin": origin}
    )
    redis = await get_redis()
    await redis.set(_TICKET_PREFIX + ticket, payload, ex=START_TICKET_TTL_SECONDS)
    return ticket


async def consume_start_ticket(ticket: str) -> Optional[dict]:
    """Fetch and delete a start ticket. Returns None if unknown, expired or already used."""
    if not ticket:
        return None
    return await _consume(_TICKET_PREFIX + ticket)


async def store_pending_completion(
    *,
    user_id: str,
    connector_id: str,
    namespace: str,
    name: str,
    origin: str,
    encrypted_token_payload: str,
    oauth_identity: list,
    obtained_at: float,
) -> str:
    """Park an exchanged-but-not-yet-live token under a fresh single-use completion code.

    The token payload must already be encrypted (encryption_service); Redis never holds
    provider tokens in plaintext. `oauth_identity` snapshots the connector's OAuth identity
    at exchange time so completion can refuse tokens from a since-repointed connector.
    `obtained_at` (epoch seconds) is when the provider issued the token, so its expiry
    counts from then and not from the later redemption.
    """
    code = secrets.token_urlsafe(32)
    payload = json.dumps(
        {
            "user_id": user_id,
            "connector_id": connector_id,
            "namespace": namespace,
            "name": name,
            "origin": origin,
            "token": encrypted_token_payload,
            "oauth_identity": oauth_identity,
            "obtained_at": obtained_at,
        }
    )
    redis = await get_redis()
    await redis.set(_COMPLETION_PREFIX + code, payload, ex=COMPLETION_TTL_SECONDS)
    return code


async def consume_pending_completion(code: str) -> Optional[dict]:
    """Fetch and delete a pending completion. Returns None if unknown, expired or used."""
    if not code:
        return None
    return await _consume(_COMPLETION_PREFIX + code)
