"""Authentication endpoints."""

import html as html_lib
import json
import logging
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (
    RESET_LINK,
    apply_new_password,
    create_access_token,
    create_otp_session,
    create_refresh_token,
    get_current_user,
    get_current_user_with_permissions,
    get_user_by_email,
    hash_password,
    normalize_email,
    revoke_all_refresh_tokens,
    revoke_outstanding_password_reset_tokens,
    revoke_refresh_token,
    revoke_tokens_locked,
    set_permission_used,
    take_reset_token,
    validate_refresh_token,
    verify_otp_code,
    verify_password,
)
from app.core.config import settings
from app.core.database import get_db
from app.core.permissions import check_permission
from app.core.rate_limit import rate_limit_by_ip, rate_limit_by_value
from app.models import User
from app.models.user import Role, UserRole
from app.schemas.auth import (
    AuthUserResponse,
    ChangePasswordRequest,
    LoginRequest,
    LoginResponse,
    LogoutRequest,
    OTPVerifyRequest,
    OTPVerifyResponse,
    PermissionCheckRequest,
    PermissionCheckResponse,
    PermissionCheckResult,
    RefreshRequest,
    RefreshResponse,
    ResetPasswordRequest,
    SetupLinkCompleteRequest,
    SetupLinkExchangeRequest,
    SetupLinkExchangeResponse,
    TokenExchangeRequest,
    TokenExchangeResponse,
)
from app.services import setup_link as setup_link_service
from app.services import sso as sso_service
from app.services.user_identity import (
    IdentityConflictError,
    get_user_by_identity,
    link_user_identity,
)


# Verified in place of a real hash for unknown accounts so login timing does
# not reveal whether an email exists.
_DUMMY_PASSWORD_HASH = hash_password("enumeration-resistant-dummy")


async def _issue_tokens(
    db: AsyncSession, user: User, *, context: Optional[dict] = None, **refresh_options
) -> tuple[str, str, AuthUserResponse]:
    """Mint an access + refresh token pair and build the user response.
    `refresh_options` go to create_refresh_token (an SSO session's cap,
    which the access token never outlives either). `context`: the session's
    attribution context, carried by both (and by every refresh)."""
    cap = refresh_options.get("max_lifetime")
    usual = timedelta(minutes=settings.access_token_expire_minutes)
    access_token = create_access_token(
        user_id=str(user.id), email=user.email, expires_delta=cap if cap is not None and cap < usual else None,
        context=context or None,
    )
    refresh_token_plain, _ = await create_refresh_token(
        db, str(user.id), context=context or None, **refresh_options
    )

    roles_result = await db.execute(
        select(Role.name)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(UserRole.user_id == user.id, UserRole.active == True)
    )
    role_names = [r[0] for r in roles_result.all()]

    user_resp = AuthUserResponse.model_validate(user)
    user_resp.roles = role_names
    return access_token, refresh_token_plain, user_resp

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/login", response_model=LoginResponse)
async def login(request: LoginRequest, http_request: Request, db: AsyncSession = Depends(get_db)):
    """
    Initiate login. Behavior depends on AUTH_MODE:

    - otp:          email only → sends OTP, returns session_id
    - password:     email + password → returns tokens immediately (session_id=None)
    - password+otp: email + password → verifies password, sends OTP, returns session_id

    User must exist — users are created by admins only. Responses never reveal
    whether an email has an account (anti-enumeration).
    """
    await rate_limit_by_ip(http_request, "login", settings.rate_limit_login_ip_max, settings.rate_limit_window_seconds)
    await rate_limit_by_value(request.email, "login:email", settings.rate_limit_login_email_max, settings.rate_limit_window_seconds)

    # A domain an identity provider enforces signs in there (never the
    # superadmin). By domain, so it says nothing about whether the account
    # exists.
    sso = await sso_service.enforcing_provider(db, request.email)
    if sso is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=sso_service.enforced_message(sso, request.email),
        )

    auth_mode = settings.auth_mode
    requires_password = "password" in auth_mode
    requires_otp = "otp" in auth_mode

    if requires_password and not request.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password required for this auth mode.",
        )

    # Check if user exists and is active - no auto-provisioning. To prevent
    # account enumeration, unknown and deactivated (soft-deleted) emails must
    # get responses indistinguishable from real accounts: a decoy session in
    # OTP-only mode, the generic 401 in password modes.
    result = await db.execute(select(User).where(User.email == normalize_email(request.email)))
    user = result.scalar_one_or_none()
    valid_account = user is not None and user.is_active

    # Verify password before any OTP send so we don't email on bad credentials.
    # Unknown accounts and accounts without a password verify against a dummy
    # hash to keep response timing uniform, then get the same generic 401.
    if requires_password:
        real_hash = user.password_hash if valid_account else None
        password_ok = verify_password(request.password or "", real_hash or _DUMMY_PASSWORD_HASH)
        if not (real_hash and password_ok):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )

    if requires_otp:
        if not valid_account:
            # Decoy: no email is sent; verifying any code against this session
            # id fails with the same "Invalid or expired OTP" as a wrong code.
            return LoginResponse(message="OTP sent to your email", session_id=uuid.uuid4())
        try:
            otp_session = await create_otp_session(db, request.email)
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Failed to send OTP email: {str(e)}",
            )
        return LoginResponse(message="OTP sent to your email", session_id=otp_session.id)

    # password-only mode: issue tokens immediately
    access_token, refresh_token, user_resp = await _issue_tokens(db, user)
    return LoginResponse(
        message="Login successful",
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        user=user_resp,
    )


@router.post("/verify-otp", response_model=OTPVerifyResponse)
async def verify_otp(request: OTPVerifyRequest, http_request: Request, db: AsyncSession = Depends(get_db)):
    """
    Verify OTP and return access + refresh tokens.

    Returns short-lived access token (15 min) and long-lived refresh token (30 days).
    """
    await rate_limit_by_ip(http_request, "verify_otp", settings.rate_limit_otp_ip_max, settings.rate_limit_window_seconds)

    # Verify OTP
    otp_session = await verify_otp_code(db, str(request.session_id), request.otp_code)

    if not otp_session:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired OTP"
        )

    # Get user (must exist and be active - checked during login, re-checked here
    # in case the user was deactivated between OTP send and verification)
    user = await get_user_by_email(db, otp_session.email)

    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User not found. Contact your administrator.",
        )

    # SSO enforced since the code was sent.
    sso = await sso_service.enforcing_provider(db, user.email)
    if sso is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=sso_service.enforced_message(sso, user.email),
        )

    access_token, refresh_token, user_resp = await _issue_tokens(db, user)

    return OTPVerifyResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        user=user_resp,
    )


@router.post("/token/exchange", response_model=TokenExchangeResponse)
async def token_exchange(
    request: Request,
    exchange: TokenExchangeRequest,
    current_user_data=Depends(get_current_user_with_permissions),
    db: AsyncSession = Depends(get_db),
):
    """
    Exchange an external identity for Sinas tokens (RFC 8693 shape).

    A trusted partner backend — authenticated with an API key holding
    sinas.auth.exchange:all — asserts that it has authenticated the user
    identified by (provider, subject) and receives a Sinas access + refresh
    token pair for the user that identity is linked to. With auto_provision,
    an unknown identity creates a new user with the configured default role;
    an email that already belongs to a user is refused (409), never linked.
    Deactivated users are refused (403).

    The caller is trusted to assert identities: guard the exchange permission
    like any other admin credential.
    """
    _, permissions = current_user_data

    if not check_permission(permissions, "sinas.auth.exchange:all"):
        set_permission_used(request, "sinas.auth.exchange:all", has_perm=False)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to exchange tokens",
        )

    set_permission_used(request, "sinas.auth.exchange:all")

    # Only this trusted caller can set a session context (an API key or an
    # SSO login can't choose one): checked here, and against the user's
    # memberships once their fields are merged below.
    from app.providers.attribution import membership_problem, validate_context

    try:
        context = validate_context(exchange.context)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))

    if exchange.id_token:
        return await _exchange_id_token(db, exchange, context)

    provisioned = False
    # Only an identity already linked to a user resolves it. The asserted
    # email never selects an existing account: that would hand any holder of
    # this permission tokens for every user, admins included. An identity is
    # linked to an existing user explicitly, by an admin (POST
    # /api/v1/users/{id}/identities or the user's config).
    user = await get_user_by_identity(db, exchange.provider, exchange.subject)

    if user and not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This user is deactivated",
        )

    if not user and exchange.auto_provision and exchange.email:
        if await get_user_by_email(db, exchange.email):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "A user with this email already exists but this identity is not "
                    "linked to it. An admin must link the identity to the user first "
                    "(POST /api/v1/users/{user_id}/identities)."
                ),
            )

    # The context must be one the user is a member for, with the fields this
    # exchange gives them; checked before anything is written.
    fields_after = {**((user.custom_fields or {}) if user else {}), **(exchange.custom_fields or {})}
    problem = membership_problem(context, fields_after)
    if problem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=problem)

    if not user:
        if not exchange.auto_provision:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No user linked to this identity",
            )
        if not exchange.email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="email is required to auto-provision a user",
            )

        user = User(
            email=normalize_email(exchange.email),
            custom_fields=exchange.custom_fields,
        )
        db.add(user)
        await db.flush()

        default_role = await Role.get_by_name(db, settings.token_exchange_default_role)
        if default_role:
            db.add(UserRole(role_id=default_role.id, user_id=user.id, active=True))
        provisioned = True
    elif exchange.custom_fields:
        # Shallow merge: partner-provided keys win, admin-set keys survive
        user.custom_fields = {**(user.custom_fields or {}), **exchange.custom_fields}

    try:
        await link_user_identity(
            db, user, exchange.provider, exchange.subject, exchange.metadata
        )
    except IdentityConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    user.last_login_at = datetime.now(UTC)

    access_token, refresh_token, user_resp = await _issue_tokens(db, user, context=context)

    return TokenExchangeResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        user=user_resp,
        provisioned=provisioned,
    )


async def _exchange_id_token(
    db: AsyncSession, exchange: TokenExchangeRequest, context: Optional[dict]
) -> TokenExchangeResponse:
    """The exchange with the caller's ID token: Sinas verifies it against the
    identity provider it was issued for and signs the person in as that
    provider's console sign-in would (sso.sign_in). So the provider's rules
    hold for the caller's users too, and the caller can't name just anyone:
    an existing account is reached only with a token the IdP signed for it."""
    from sqlalchemy.exc import IntegrityError

    from app.providers.attribution import membership_problem

    provider = await sso_service.provider_for_id_token(db, exchange.id_token)
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No active identity provider in Sinas accepts this ID token (issuer and client).",
        )
    name = provider.name  # a rollback below expires the row
    session = timedelta(hours=provider.session_hours)  # the provider's cap, as the console's sign-in
    try:
        doc = await sso_service.discovery(provider.issuer)
        claims = await sso_service.verify_id_token(
            exchange.id_token, doc=doc, client_id=provider.client_id, nonce=exchange.nonce,
            access_token=exchange.access_token,
        )
        if exchange.subject and exchange.subject != claims["sub"]:
            raise sso_service.SsoError("The subject given isn't the ID token's.")
        if sso_service.needs_userinfo(provider, claims):
            claims = await sso_service.with_userinfo(doc, claims, exchange.access_token)
        claims = await sso_service.with_access_token(doc, claims, exchange.access_token)
        outcome = await sso_service.sign_in(db, provider, doc["issuer"], claims)
    except sso_service.SsoError as e:
        await db.rollback()
        logger.info(f"Token exchange via {name}: refused: {e}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Signing in collided with another sign-in for this account. Try again.",
        )

    user = outcome.user
    if exchange.custom_fields:
        # Shallow merge, as the plain exchange: the caller's keys win.
        user.custom_fields = {**(user.custom_fields or {}), **exchange.custom_fields}
    # The membership is checked after the caller's fields are merged, for the
    # caller's context and for the one the provider's mappings gave alike:
    # sign_in checked the latter against the fields before the merge.
    context = context or outcome.context or None
    if context:
        problem = membership_problem(context, user.custom_fields)
        if problem:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=problem)
    logger.info(
        f"Token exchange via {name}: user {user.id} signed in"
        + (" (provisioned)" if outcome.provisioned else "")
        + (" (linked by verified email)" if outcome.linked_by_email else "")
    )
    access_token, refresh_token, user_resp = await _issue_tokens(
        db, user, context=context, max_lifetime=session, identity_provider=name
    )
    return TokenExchangeResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=int(min(timedelta(minutes=settings.access_token_expire_minutes), session).total_seconds()),
        user=user_resp,
        provisioned=outcome.provisioned,
    )


@router.post("/refresh", response_model=RefreshResponse)
async def refresh_access_token(request: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """
    Refresh access token using refresh token.

    Exchange a valid refresh token for a new short-lived access token.
    Refresh token remains valid and can be reused until expiry or logout.
    """
    # Validate refresh token
    result = await validate_refresh_token(db, request.refresh_token)

    if not result:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired refresh token"
        )

    user_id, email = result

    # A password or code session ends once the user's domain must use SSO.
    session = await sso_service.refresh_session(db, request.refresh_token)
    blocked = await sso_service.refresh_blocked(db, email, session)
    if blocked:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=blocked)

    # The session keeps its context: a refresh can't change it, and it ends
    # once the user is no longer a member for it.
    from app.providers.attribution import context_or_none, membership_problem

    context = context_or_none(session.context) if session else None
    if context:
        user = await db.get(User, user_id)
        if membership_problem(context, user.custom_fields if user else None):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This session's context is no longer one you're a member for; sign in again",
            )

    # Create new access token; an SSO session's never outlives the session.
    lifetime = sso_service.access_token_lifetime(session)
    access_token = create_access_token(
        user_id=user_id, email=email, expires_delta=lifetime, context=context
    )

    return RefreshResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=int(lifetime.total_seconds()) if lifetime else settings.access_token_expire_minutes * 60,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: LogoutRequest, db: AsyncSession = Depends(get_db)):
    """
    Logout by revoking refresh token.

    After logout, the refresh token can no longer be used to get new access tokens.
    Existing access tokens remain valid until they expire (max 15 minutes).
    """
    success = await revoke_refresh_token(db, request.refresh_token)

    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Refresh token not found")

    return None


@router.get("/me", response_model=AuthUserResponse)
async def get_current_user_info(
    request: Request, user_id: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """Get current authenticated user info with roles."""
    set_permission_used(request, "sinas.users.read:own")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Get user's roles (single query with join)
    roles_result = await db.execute(
        select(Role.name)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(UserRole.user_id == user.id, UserRole.active == True)
    )
    role_names = [r[0] for r in roles_result.all()]

    resp = AuthUserResponse.model_validate(user)
    resp.roles = role_names
    return resp


@router.post("/password-reset", status_code=status.HTTP_204_NO_CONTENT)
async def redeem_password_reset(
    request: ResetPasswordRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Redeem a one-time password reset token (issued by an admin) and set a new
    password. Revokes all existing refresh tokens so other sessions are forced
    to re-authenticate.

    Only available when AUTH_MODE includes password.
    """
    if "password" not in settings.auth_mode:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset is not available in OTP-only auth mode.",
        )

    await rate_limit_by_ip(
        http_request,
        "password_reset",
        settings.rate_limit_login_ip_max,
        settings.rate_limit_window_seconds,
    )

    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid, expired, or already-used reset token.",
    )
    password_hash = hash_password(request.new_password)  # slow: not under the lock
    # Consume the link (links only, never a setup session) and set the
    # password in one transaction under the user lock, every other
    # outstanding link/session revoked with it.
    record = await take_reset_token(db, request.reset_token, RESET_LINK)
    if not record:
        raise invalid

    result = await db.execute(select(User).where(User.id == record.user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        await db.commit()  # the link stays spent
        raise invalid

    user.password_hash = password_hash
    await revoke_tokens_locked(db, user.id)
    await db.commit()
    await revoke_all_refresh_tokens(db, str(user.id))
    return None


_SETUP_LINK_OTP_ONLY = (
    "Setup links aren't used on this instance: sign in with the code emailed to you."
)


def _attribute(http_request: Request, user: User) -> None:
    """Credit the request log (the audit trail) to the user the link was for;
    these calls carry no bearer token to do it."""
    http_request.state.user_id = str(user.id)
    http_request.state.user_email = user.email


def _setup_link_refused(detail: str = setup_link_service.INVALID_LINK_MESSAGE) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


@router.post("/setup-link/exchange", response_model=SetupLinkExchangeResponse)
async def exchange_setup_link(
    request: SetupLinkExchangeRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Trade the token from a setup link (`<console>/ui/?token=...`) for a
    short-lived setup session. The link is spent by this call, so it can't be
    replayed from browser history or a log; the setup session token returned
    here lets the holder choose a password via POST /auth/setup-link/complete.

    Never signs anyone in. Every unusable link (unknown, expired, used,
    superseded, or for a deactivated account) gets the same 400. Only
    available when AUTH_MODE includes password.
    """
    if not setup_link_service.password_auth_enabled():
        raise _setup_link_refused(_SETUP_LINK_OTP_ONLY)

    await rate_limit_by_ip(
        http_request,
        "setup_link",
        settings.rate_limit_setup_link_ip_max,
        settings.rate_limit_window_seconds,
    )

    exchanged = await setup_link_service.exchange_setup_link(db, request.token)
    if exchanged is None:
        raise _setup_link_refused()
    session_token, session, user = exchanged
    _attribute(http_request, user)

    # A domain that must use SSO never signs in with a password.
    sso = await sso_service.enforcing_provider(db, user.email)
    if sso is not None:
        await revoke_outstanding_password_reset_tokens(db, user.id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=sso_service.enforced_message(sso, user.email),
        )

    return SetupLinkExchangeResponse(
        setup_token=session_token,
        email=user.email,
        has_password=bool(user.password_hash),
        expires_at=session.expires_at,
    )


@router.post("/setup-link/complete", response_model=LoginResponse)
async def complete_setup_link(
    request: SetupLinkCompleteRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Set a password with a setup session from POST /auth/setup-link/exchange,
    then sign in the way a correct password does in this AUTH_MODE:

    - password:     tokens are returned immediately
    - password+otp: a code is emailed and `session_id` returned; finish with
                    POST /auth/verify-otp (the link never skips the second factor)

    The setup session is single use. Every other outstanding link for the
    account and all of its refresh tokens are revoked.
    """
    if not setup_link_service.password_auth_enabled():
        raise _setup_link_refused(_SETUP_LINK_OTP_ONLY)

    await rate_limit_by_ip(
        http_request,
        "setup_link_complete",
        settings.rate_limit_setup_link_ip_max,
        settings.rate_limit_window_seconds,
    )

    password_hash = hash_password(request.new_password)  # slow: not under the lock
    # Consumes the session (sessions only, never a link) under the user lock
    # and keeps the transaction open: the password is set in it, so nothing
    # can change the password or revoke the session in between.
    user = await setup_link_service.redeem_setup_session(db, request.setup_token)
    if user is None:
        raise _setup_link_refused()
    _attribute(http_request, user)

    sso = await sso_service.enforcing_provider(db, user.email)
    if sso is not None:
        await db.commit()  # the session stays spent
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=sso_service.enforced_message(sso, user.email),
        )

    await setup_link_service.finish_setup(db, user, password_hash)
    await revoke_all_refresh_tokens(db, str(user.id))

    if "otp" in settings.auth_mode:
        try:
            otp_session = await create_otp_session(db, user.email)
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Your password is set, but the sign-in code could not be sent: {e}",
            )
        return LoginResponse(message="OTP sent to your email", session_id=otp_session.id)

    access_token, refresh_token, user_resp = await _issue_tokens(db, user)
    return LoginResponse(
        message="Password set",
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        user=user_resp,
    )


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    request: ChangePasswordRequest,
    http_request: Request,
    user_id: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Authenticated user changes their own password. Verifies current password,
    sets new password, and revokes all other refresh tokens.

    Only available when AUTH_MODE includes password.
    """
    if "password" not in settings.auth_mode:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password change is not available in OTP-only auth mode.",
        )

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if not user.password_hash or not verify_password(
        request.current_password, user.password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect.",
        )

    # Under the user lock; any outstanding link/setup session dies with it.
    await apply_new_password(db, user, hash_password(request.new_password))
    await revoke_all_refresh_tokens(db, str(user.id))
    return None


@router.post("/check-permissions", response_model=PermissionCheckResponse)
async def check_permissions(
    request: Request,
    check_request: PermissionCheckRequest,
    current_user_data=Depends(get_current_user_with_permissions),
):
    """
    Check if the authenticated user has specific permission(s).

    Supports AND/OR logic:
    - AND: User must have ALL specified permissions
    - OR: User must have AT LEAST ONE of the specified permissions

    Example request:
    ```json
    {
        "permissions": ["sinas.functions.read:all", "sinas.functions.create:own"],
        "logic": "OR"
    }
    ```
    """
    user_id, permissions = current_user_data

    # Check each permission and log the check
    checks = []
    for perm in check_request.permissions:
        has_perm = check_permission(permissions, perm)
        set_permission_used(request, perm, has_perm=has_perm)
        checks.append(PermissionCheckResult(permission=perm, has_permission=has_perm))

    # Calculate overall result based on logic
    if check_request.logic == "AND":
        result = all(check.has_permission for check in checks)
    else:  # OR
        result = any(check.has_permission for check in checks)

    return PermissionCheckResponse(result=result, logic=check_request.logic, checks=checks)


def _oauth_result_page(
    ok: bool,
    message: str,
    *,
    target_origin: Optional[str] = None,
    completion_code: Optional[str] = None,
) -> HTMLResponse:
    """Render a tiny page that notifies the opener window and closes itself.

    The connector OAuth flow is opened in a popup; this signals the opener (via
    postMessage) whether the connection succeeded, then closes.

    Console flows (no `target_origin`): the message is just a status flag, no secret, and
    the console and API can be on different origins in local dev, so it is posted to "*".
    Spoofing is prevented on the RECEIVER side: the console validates event.origin against
    the API origin before trusting the message (see ConnectorEditor's message listener).

    External-app flows pass the app's allowlisted `target_origin` and, on success, the
    single-use `completion_code`. That message is posted to exactly that origin, so the
    browser delivers it only if the opener is a page of that origin.
    """
    status_word = "success" if ok else "error"
    safe = html_lib.escape(message)
    data: dict = {"type": "connector-oauth", "status": status_word}
    if completion_code:
        data["completion_code"] = completion_code

    def _js(value) -> str:
        # JSON is a JS literal; escape "<" so no value can close the <script> element.
        return json.dumps(value).replace("<", "\\u003c")

    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Connector authorization</title></head>
<body style="font-family:system-ui;background:#0d0d0d;color:#e5e5e5;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div style="text-align:center">
<p style="font-size:15px">{safe}</p>
<p style="font-size:13px;color:#888">You can close this window.</p>
</div>
<script>
  try {{ window.opener && window.opener.postMessage(
    {_js(data)}, {_js(target_origin or "*")}); }} catch (e) {{}}
  setTimeout(function () {{ window.close(); }}, 1200);
</script>
</body></html>"""
    resp = HTMLResponse(content=html, status_code=200 if ok else 400)
    # The page may carry a completion code: keep it out of caches and referrers.
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@router.get("/connectors/oauth/start", include_in_schema=False)
async def connector_oauth_start(
    request: Request,
    ticket: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
):
    """Public browser hop for app-started connector OAuth flows.

    The app's server got this URL from the authenticated POST
    /api/v1/connectors/{ns}/{name}/oauth/start; its page opens it in a popup. Consuming the
    single-use ticket here, on the Sinas host, is what lets Sinas set the browser-binding
    cookie the callback requires, just as /oauth/authorize does for the console.
    """
    from fastapi.responses import RedirectResponse

    from app.core.oauth_state import begin_flow, consume_start_ticket, set_bind_cookie
    from app.models.connector import Connector

    ctx = await consume_start_ticket(ticket)
    if ctx is None:
        return _oauth_result_page(False, "This sign-in link has expired or was already used.")
    origin = ctx["origin"]
    # Re-check: the allowlist may have shrunk since the ticket was minted.
    if origin not in settings.connector_oauth_allowed_origin_set:
        return _oauth_result_page(False, "This app is not allowed to connect accounts.")

    connector = await Connector.get_by_name(db, ctx["namespace"], ctx["name"])
    if connector is None or (connector.auth or {}).get("type") != "oauth2_authorization_code":
        return _oauth_result_page(
            False, "Connector is no longer configured for OAuth.", target_origin=origin
        )

    url, browser_nonce, state = await begin_flow(connector, user_id=ctx["user_id"], origin=origin)
    if not url:
        return _oauth_result_page(
            False, "Connector OAuth configuration is incomplete.", target_origin=origin
        )
    resp = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    set_bind_cookie(resp, browser_nonce, state, secure=request.url.scheme == "https")
    return resp


@router.get("/connectors/oauth/callback", include_in_schema=False)
async def connector_oauth_callback(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
):
    """Public OAuth redirect target. Exchanges the code for tokens for the initiating user.

    Unauthenticated by design (the provider won't send our bearer). The initiating user and
    connector are recovered from the single-use `state` minted at /connectors/.../oauth/authorize.
    """
    from app.core.oauth_state import bind_cookie_name, consume_state
    from app.models.connector import Connector
    from app.services.connector_service import connector_service

    if error:
        return _oauth_result_page(False, f"Authorization was denied: {error_description or error}")

    ctx = await consume_state(state)
    if ctx is None:
        return _oauth_result_page(False, "This authorization link has expired or was already used.")
    cookie_name = bind_cookie_name(state)
    # App-started flows (see /connectors/oauth/start) report to the app's origin only.
    origin = ctx.get("origin") if ctx.get("external") else None

    # Browser-binding check: the flow must be completed by the same browser that started
    # it. The nonce was set as an HttpOnly cookie by the authenticated begin endpoint;
    # require it to match the one stored with the state. This defeats OAuth account-linking
    # (an attacker minting a state and having a victim complete it). Constant-time compare.
    # Skippable only in split-origin local dev (see settings.oauth_bind_browser_session),
    # where the cookie can't round-trip cross-origin.
    cookie_nonce = request.cookies.get(cookie_name) or ""
    expected_nonce = ctx.get("browser_nonce") or ""
    binding_ok = bool(expected_nonce) and secrets.compare_digest(cookie_nonce, expected_nonce)
    if settings.oauth_bind_browser_session and not binding_ok:
        resp = _oauth_result_page(
            False,
            "This authorization could not be verified for your session. "
            "Please start the connection again from the connector page.",
            target_origin=origin,
        )
        resp.delete_cookie(cookie_name, path="/")
        return resp
    if not binding_ok:
        logger.warning(
            "OAuth browser-binding check skipped (oauth_bind_browser_session=false) — "
            "acceptable only for local single-user dev, never production."
        )

    if not code:
        return _oauth_result_page(
            False, "No authorization code was returned by the provider.", target_origin=origin
        )

    connector = await Connector.get_by_name(db, ctx["namespace"], ctx["name"])
    if connector is None or (connector.auth or {}).get("type") != "oauth2_authorization_code":
        return _oauth_result_page(
            False, "Connector is no longer configured for OAuth.", target_origin=origin
        )

    if origin:
        result = await _park_external_token(db, connector, ctx, code, origin)
        result.delete_cookie(cookie_name, path="/")
        return result

    ok = await connector_service.exchange_authorization_code(
        db=db, connector=connector, user_id=ctx["user_id"], code=code, code_verifier=ctx["code_verifier"],
    )
    if ok:
        # Re-credentialing is the recovery point for perUser pipelines that
        # skip-listed this user after consecutive failures.
        from app.services.pipeline_runner import reset_user_failure_state

        await reset_user_failure_state(db, ctx["user_id"], connector_id=connector.id)
    result = _oauth_result_page(
        ok,
        f"Connected {connector.namespace}/{connector.name}." if ok
        else "Failed to exchange the authorization code for a token.",
    )
    result.delete_cookie(cookie_name, path="/")
    return result


async def _park_external_token(db: AsyncSession, connector, ctx: dict, code: str, origin: str):
    """Exchange the code for an app-started flow, but don't make the token live.

    The token is parked, encrypted, under a single-use completion code that only the
    initiating user can redeem (POST /connectors/{ns}/{name}/oauth/complete), and the
    code is postMessaged to the app's origin alone. Until that redemption nothing is
    stored, so a victim lured into finishing an attacker's flow links nothing.
    """
    from app.core.encryption import encryption_service
    from app.core.oauth_state import store_pending_completion
    from app.services.connector_service import connector_service, oauth_identity

    payload = await connector_service.fetch_authorization_code_tokens(
        db, connector, ctx["user_id"], code, ctx["code_verifier"]
    )
    if payload is None:
        return _oauth_result_page(
            False, "Failed to exchange the authorization code for a token.", target_origin=origin
        )
    obtained_at = time.time()
    completion_code = await store_pending_completion(
        user_id=ctx["user_id"],
        connector_id=str(connector.id),
        namespace=connector.namespace,
        name=connector.name,
        origin=origin,
        encrypted_token_payload=encryption_service.encrypt(json.dumps(payload)),
        oauth_identity=list(oauth_identity(connector.auth)),
        obtained_at=obtained_at,
    )
    return _oauth_result_page(
        True,
        f"Authorized {connector.namespace}/{connector.name}. Returning to the app.",
        target_origin=origin,
        completion_code=completion_code,
    )
