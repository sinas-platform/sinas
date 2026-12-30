"""The token exchange never hands out an existing account just because the caller knows its email.

Pinned here: an identity the exchange hasn't seen, sent with the email of an existing account, is refused
(409) and links nothing, unless TOKEN_EXCHANGE_LINK_BY_EMAIL is on; even then only an account that holds no
role beyond TOKEN_EXCHANGE_DEFAULT_ROLE is linked, so an admin can't be reached this way. An identity that
is already linked, and a new email with auto-provisioning, work as before.
"""
import uuid

from sqlalchemy import select

from app.core.config import settings
from app.models.user import Role, RolePermission, User, UserIdentity, UserRole
from tests.conftest import auth_headers


def _uid() -> str:
    return uuid.uuid4().hex[:8]


async def _role(db, name: str | None = None, *permissions: str) -> Role:
    role = (await db.execute(select(Role).where(Role.name == name))).scalar_one_or_none() if name else None
    if role is None:
        role = Role(name=name or f"x-{_uid()}", description="test")
        db.add(role)
        await db.flush()
    for key in permissions:
        db.add(RolePermission(role_id=role.id, permission_key=key, permission_value=True))
    await db.flush()
    return role


async def _user(db, *roles: Role) -> User:
    user = User(email=f"u-{_uid()}@example.com")
    db.add(user)
    await db.flush()
    for role in roles:
        db.add(UserRole(role_id=role.id, user_id=user.id, active=True))
    await db.flush()
    return user


async def _exchanger(db) -> User:
    return await _user(db, await _role(db, None, "sinas.auth.exchange:all"))


async def _exchange(client, exchanger, email, subject=None, provider="partner"):
    body = {"provider": provider, "subject": subject or f"s-{_uid()}", "email": email, "auto_provision": True}
    return await client.post("/auth/token/exchange", json=body, headers=auth_headers(exchanger))


async def _identities(db, user) -> list:
    return (await db.execute(select(UserIdentity).where(UserIdentity.user_id == user.id))).scalars().all()


async def test_an_existing_accounts_email_is_refused_by_default(client, db):
    admin = await _user(db, await _role(db, None, "sinas.users.write:all"))
    r = await _exchange(client, await _exchanger(db), admin.email)
    assert r.status_code == 409, r.text
    assert await _identities(db, admin) == []


async def test_linking_by_email_never_reaches_an_account_with_more_than_the_default_role(client, db, monkeypatch):
    monkeypatch.setattr(settings, "token_exchange_link_by_email", True)
    default = await _role(db, settings.token_exchange_default_role)
    admin = await _user(db, default, await _role(db, None, "sinas.users.write:all"))
    r = await _exchange(client, await _exchanger(db), admin.email)
    assert r.status_code == 409, r.text
    assert await _identities(db, admin) == []


async def test_with_the_setting_on_a_default_role_account_is_linked(client, db, monkeypatch):
    monkeypatch.setattr(settings, "token_exchange_link_by_email", True)
    guest = await _user(db, await _role(db, settings.token_exchange_default_role))
    r = await _exchange(client, await _exchanger(db), guest.email, subject="sub-guest")
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == str(guest.id) and r.json()["provisioned"] is False
    assert [(i.provider, i.subject) for i in await _identities(db, guest)] == [("partner", "sub-guest")]


async def test_a_linked_identity_and_a_new_email_work_as_before(client, db):
    exchanger = await _exchanger(db)
    email = f"new-{_uid()}@example.com"
    r = await _exchange(client, exchanger, email, subject="sub-new")
    assert r.status_code == 200, r.text
    assert r.json()["provisioned"] is True
    # The same identity again: found by (provider, subject), its email no longer matters.
    r = await _exchange(client, exchanger, email, subject="sub-new")
    assert r.status_code == 200, r.text
    assert r.json()["provisioned"] is False
