"""POST /auth/token/exchange with the caller's ID token.

A partner app that signs people in with the same identity provider as the
console hands Sinas the ID token; Sinas verifies it and applies that
provider's rules (allowedDomains, autoProvision, linking an existing account
by verified email, role mappings), just as the console sign-in does. The
plain exchange (asserted provider + subject) is unchanged.
"""
import time
import uuid

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.user import User, UserIdentity
from tests.conftest import auth_headers
from tests.unit.test_oidc_sso import (  # noqa: F401  (idp is a fixture)
    CLIENT_ID,
    ISSUER,
    SigningKey,
    _claims,
    _memberships,
    _provider,
    _role,
    _uid,
    idp,
)
from tests.unit.test_token_exchange import _role_with, _user_in

NONCE = "n-" + uuid.uuid4().hex


@pytest.fixture
async def exchanger(db) -> User:
    return await _user_in(db, await _role_with(db, "sinas.auth.exchange:all"))


def _id_token(idp, claims: dict, *, signer: SigningKey | None = None, **over) -> str:
    now = int(time.time())
    body = {"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "exp": now + 300, "nonce": NONCE, **claims, **over}
    return (signer or idp.key).sign(body)


async def _exchange(client, exchanger, token: str, **body):
    payload = {"id_token": token, "nonce": NONCE, **body}
    return await client.post("/auth/token/exchange", json=payload, headers=auth_headers(exchanger))


async def _user(db, email: str) -> User | None:
    return (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()


async def _active_roles(db, user: User) -> set[str]:
    return {name for name, m in (await _memberships(db, user.id)).items() if m.active}


async def test_a_new_person_of_an_allowed_domain_is_created_with_the_mapped_roles(client, db, idp, exchanger):
    role = await _role(db)
    await _provider(db, allowed_domains=["acme.com"],
                    role_mappings=[{"group": None, "email_domain": "acme.com", "roles": [role.name]}])
    email = f"new-{_uid()}@acme.com"
    r = await _exchange(client, exchanger, _id_token(idp, _claims(email)))
    assert r.status_code == 200, r.text
    assert r.json()["provisioned"] is True and r.json()["access_token"]
    user = await _user(db, email)
    assert role.name in await _active_roles(db, user)


async def test_an_account_an_admin_made_is_linked_by_its_verified_email(client, db, idp, exchanger):
    await _provider(db, allowed_domains=["acme.com"])
    made = User(email=f"made-{_uid()}@acme.com")
    db.add(made)
    await db.flush()
    claims = _claims(made.email)
    r = await _exchange(client, exchanger, _id_token(idp, claims))
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == str(made.id) and r.json()["provisioned"] is False
    identity = (await db.execute(select(UserIdentity).where(UserIdentity.user_id == made.id))).scalar_one()
    assert (identity.provider, identity.subject) == (ISSUER, claims["sub"])
    again = await _exchange(client, exchanger, _id_token(idp, claims))  # now by the linked identity
    assert again.status_code == 200 and again.json()["user"]["id"] == str(made.id)


async def test_another_domain_is_refused_and_nothing_is_created(client, db, idp, exchanger):
    await _provider(db, allowed_domains=["acme.com"])
    email = f"out-{_uid()}@elsewhere.com"
    r = await _exchange(client, exchanger, _id_token(idp, _claims(email)))
    assert r.status_code == 403, r.text
    assert "isn't open to your email domain" in r.json()["detail"]
    assert await _user(db, email) is None


async def test_without_auto_provision_an_unknown_person_is_refused(client, db, idp, exchanger):
    await _provider(db, auto_provision=False)
    email = f"nobody-{_uid()}@acme.com"
    r = await _exchange(client, exchanger, _id_token(idp, _claims(email)))
    assert r.status_code == 403 and await _user(db, email) is None


async def test_an_unverified_email_never_reaches_an_existing_account(client, db, idp, exchanger):
    await _provider(db)
    made = User(email=f"victim-{_uid()}@acme.com")
    db.add(made)
    await db.flush()
    r = await _exchange(client, exchanger, _id_token(idp, _claims(made.email, verified=None)))
    assert r.status_code == 403, r.text
    count = (await db.execute(
        select(func.count()).select_from(UserIdentity).where(UserIdentity.user_id == made.id))).scalar_one()
    assert count == 0


async def test_the_superadmin_is_never_linked_by_email(client, db, idp, exchanger, monkeypatch):
    await _provider(db)
    boss = User(email=f"boss-{_uid()}@acme.com")
    db.add(boss)
    await db.flush()
    monkeypatch.setattr(settings, "superadmin_email", boss.email)
    r = await _exchange(client, exchanger, _id_token(idp, _claims(boss.email)))
    assert r.status_code == 403, r.text


@pytest.mark.parametrize("bad", ["forged", "nonce", "expired", "client", "subject"])
async def test_a_token_sinas_cant_verify_is_refused(client, db, idp, exchanger, bad):
    await _provider(db)
    email = f"t-{_uid()}@acme.com"
    claims = _claims(email)
    token = {
        "forged": lambda: _id_token(idp, claims, signer=SigningKey("k1")),  # same kid, another key
        "nonce": lambda: _id_token(idp, claims, nonce="another"),
        "expired": lambda: _id_token(idp, claims, iat=int(time.time()) - 900, exp=int(time.time()) - 600),
        "client": lambda: _id_token(idp, claims, aud="some-other-client"),
        "subject": lambda: _id_token(idp, claims),
    }[bad]()
    extra = {"subject": "someone-else"} if bad == "subject" else {}
    r = await _exchange(client, exchanger, token, **extra)
    assert r.status_code == 403, r.text
    assert "access_token" not in r.json()
    assert await _user(db, email) is None


async def test_the_callers_fields_are_merged(client, db, idp, exchanger):
    await _provider(db)
    email = f"f-{_uid()}@acme.com"
    r = await _exchange(client, exchanger, _id_token(idp, _claims(email)), custom_fields={"first_name": "Jo"})
    assert r.status_code == 200, r.text
    assert (await _user(db, email)).custom_fields["first_name"] == "Jo"


async def test_it_needs_the_exchange_permission(client, db, idp):
    await _provider(db)
    plain = await _user_in(db, await _role_with(db, "sinas.chats.read:own"))
    r = await _exchange(client, plain, _id_token(idp, _claims(f"p-{_uid()}@acme.com")))
    assert r.status_code == 403


async def test_an_id_token_needs_its_nonce_and_a_plain_exchange_its_identity(client, exchanger, idp):
    r = await client.post("/auth/token/exchange", json={"id_token": "x.y.z"}, headers=auth_headers(exchanger))
    assert r.status_code == 422
    r = await client.post("/auth/token/exchange", json={"provider": "partner"}, headers=auth_headers(exchanger))
    assert r.status_code == 422


# ── Review round (Greptile on #360) ───────────────────────────────────────────


async def test_an_id_token_with_at_hash_needs_no_access_token(client, db, idp, exchanger):
    """at_hash binds the ID token to an access token; with none presented there's nothing to bind."""
    await _provider(db)
    token = _id_token(idp, _claims(f"h-{_uid()}@acme.com"), at_hash="bm90LWFuLWFjY2Vzcy10b2tlbg")
    r = await _exchange(client, exchanger, token)
    assert r.status_code == 200, r.text


async def test_an_access_token_that_doesnt_match_at_hash_is_refused(client, db, idp, exchanger):
    await _provider(db)
    token = _id_token(idp, _claims(f"h2-{_uid()}@acme.com"), at_hash="bm90LWFuLWFjY2Vzcy10b2tlbg")
    r = await _exchange(client, exchanger, token, access_token="some-other-access-token")
    assert r.status_code == 403, r.text


async def test_the_session_lasts_the_providers_session_hours_at_most(client, db, idp, exchanger):
    import hashlib
    from datetime import UTC, datetime, timedelta

    from app.models.user import RefreshToken

    await _provider(db, session_hours=1)
    r = await _exchange(client, exchanger, _id_token(idp, _claims(f"s-{_uid()}@acme.com")))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["expires_in"] <= 3600
    digest = hashlib.sha256(body["refresh_token"].encode()).hexdigest()
    row = (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == digest))).scalar_one()
    assert row.expires_at - datetime.now(UTC) <= timedelta(hours=1, seconds=5)


async def test_membership_is_checked_after_the_callers_fields_are_merged(client, db, idp, exchanger, monkeypatch):
    """The provider's session context is checked again once the caller's fields are in: a caller can't keep a
    context the merged memberships no longer allow."""
    monkeypatch.setattr(settings, "attribution_memberships", "orgId:orgs")
    await _provider(db, claim_mappings=[
        {"claim": "org_id", "field": "orgId", "target": "session"},
        {"claim": "orgs", "field": "orgs"},
    ])
    claims = _claims(f"m-{_uid()}@acme.com", org_id="org-2", orgs=["org-2"])
    ok = await _exchange(client, exchanger, _id_token(idp, claims))
    assert ok.status_code == 200, ok.text
    refused = await _exchange(client, exchanger, _id_token(idp, claims), custom_fields={"orgs": ["org-9"]})
    assert refused.status_code == 403, refused.text
