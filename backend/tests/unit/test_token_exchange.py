"""POST /auth/token/exchange: who an exchange can sign in.

Pinned here: a user is found only through an identity already linked to them;
the asserted email never selects or links an existing account (an admin's, the
superadmin's, anyone's), with or without auto_provision, and no identity row is
written when it is refused; auto_provision with an email that is taken is a
409; a linked identity and auto-provisioning a new email still work, the latter
with the default role; a deactivated user gets 403 and no tokens.
"""
import uuid

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.user import RefreshToken, Role, RolePermission, User, UserIdentity, UserRole
from tests.conftest import auth_headers


def _uid() -> str:
    return uuid.uuid4().hex[:8]


async def _role_with(db, *permissions: str, name: str | None = None) -> Role:
    role = Role(name=name or f"xchg-{_uid()}", description="test")
    db.add(role)
    await db.flush()
    for key in permissions:
        db.add(RolePermission(role_id=role.id, permission_key=key, permission_value=True))
    await db.flush()
    return role


async def _user_in(db, role: Role, email: str | None = None, **fields) -> User:
    user = User(email=email or f"xchg-{_uid()}@example.com", **fields)
    db.add(user)
    await db.flush()
    db.add(UserRole(role_id=role.id, user_id=user.id, active=True))
    await db.flush()
    return user


@pytest.fixture
async def exchanger(db) -> User:
    return await _user_in(db, await _role_with(db, "sinas.auth.exchange:all"))


@pytest.fixture
async def default_role(db, monkeypatch) -> Role:
    role = await _role_with(db, "sinas.chats.read:own")
    monkeypatch.setattr(settings, "token_exchange_default_role", role.name)
    return role


async def _exchange(client, exchanger, **body):
    payload = {"provider": "partner", "subject": f"s-{_uid()}", **body}
    return await client.post("/auth/token/exchange", json=payload, headers=auth_headers(exchanger))


async def _identity_count(db, user: User) -> int:
    return (
        await db.execute(select(func.count()).select_from(UserIdentity).where(UserIdentity.user_id == user.id))
    ).scalar_one()


async def _refresh_count(db, user: User) -> int:
    return (
        await db.execute(select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id == user.id))
    ).scalar_one()


# ── the email never reaches an existing account ─────────────────────────────


@pytest.mark.parametrize("auto_provision", [False, True])
async def test_an_admins_email_with_a_new_identity_is_refused(client, db, exchanger, default_role, auto_provision):
    admin = await _user_in(db, await _role_with(db, "sinas.*:all"))
    r = await _exchange(client, exchanger, email=admin.email.upper(), auto_provision=auto_provision)
    assert r.status_code == (409 if auto_provision else 404), r.text
    assert "access_token" not in r.json()
    assert await _identity_count(db, admin) == 0
    assert await _refresh_count(db, admin) == 0


async def test_the_superadmins_email_with_a_new_identity_is_refused(client, db, exchanger, default_role, monkeypatch):
    email = f"root-{_uid()}@example.com"
    monkeypatch.setattr(settings, "superadmin_email", email)
    superadmin = await _user_in(db, await _role_with(db, "sinas.*:all"), email=email)
    for auto_provision in (False, True):
        r = await _exchange(client, exchanger, email=email, auto_provision=auto_provision)
        assert r.status_code in (404, 409), r.text
        assert "access_token" not in r.json()
    assert await _identity_count(db, superadmin) == 0
    assert await _refresh_count(db, superadmin) == 0


async def test_auto_provision_with_a_taken_email_is_a_conflict(client, db, exchanger, default_role):
    guest = await _user_in(db, default_role)
    r = await _exchange(client, exchanger, email=guest.email, auto_provision=True)
    assert r.status_code == 409, r.text
    assert "/identities" in r.json()["detail"]  # points at the explicit way to link
    assert await _identity_count(db, guest) == 0
    # Nothing was created under that email either.
    assert (await db.execute(select(func.count()).select_from(User).where(User.email == guest.email))).scalar_one() == 1


# ── what still works ────────────────────────────────────────────────────────


async def test_an_identity_linked_explicitly_signs_its_user_in(client, db, exchanger, default_role):
    admin = await _user_in(db, await _role_with(db, "sinas.*:all"))
    subject = f"s-{_uid()}"
    db.add(UserIdentity(user_id=admin.id, provider="partner", subject=subject))
    await db.flush()

    # The email sent with it doesn't matter once the identity is linked.
    r = await _exchange(client, exchanger, subject=subject, email=f"other-{_uid()}@example.com",
                        custom_fields={"plan": "pro"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["user"]["id"] == str(admin.id)
    assert body["provisioned"] is False
    await db.refresh(admin)
    assert admin.custom_fields == {"plan": "pro"}


async def test_auto_provision_of_a_new_email_creates_a_user_with_the_default_role(client, db, exchanger, default_role):
    email = f"new-{_uid()}@example.com"
    subject = f"s-{_uid()}"
    r = await _exchange(client, exchanger, subject=subject, email=email, auto_provision=True)
    assert r.status_code == 200, r.text
    assert r.json()["provisioned"] is True
    user = (await db.execute(select(User).where(User.email == email))).scalar_one()
    roles = (await db.execute(select(UserRole.role_id).where(UserRole.user_id == user.id))).scalars().all()
    assert roles == [default_role.id]
    identity = (await db.execute(select(UserIdentity).where(UserIdentity.user_id == user.id))).scalar_one()
    assert (identity.provider, identity.subject) == ("partner", subject)

    # The next exchange for that identity signs the same user in.
    r = await _exchange(client, exchanger, subject=subject, email=email, auto_provision=True)
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == str(user.id)
    assert r.json()["provisioned"] is False


async def test_an_unknown_identity_without_auto_provision_is_not_found(client, db, exchanger):
    r = await _exchange(client, exchanger, email=f"nobody-{_uid()}@example.com")
    assert r.status_code == 404


# ── deactivated users ───────────────────────────────────────────────────────


async def test_a_deactivated_user_gets_no_tokens(client, db, exchanger, default_role):
    user = await _user_in(db, default_role, is_active=False)
    subject = f"s-{_uid()}"
    db.add(UserIdentity(user_id=user.id, provider="partner", subject=subject))
    await db.flush()

    for auto_provision in (False, True):
        r = await _exchange(client, exchanger, subject=subject, email=user.email, auto_provision=auto_provision)
        assert r.status_code == 403, r.text
        assert "access_token" not in r.json()
    assert await _refresh_count(db, user) == 0
