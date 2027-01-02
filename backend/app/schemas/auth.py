"""Authentication schemas."""
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import AfterValidator, BaseModel, EmailStr, Field, model_validator

from app.schemas.user import UserIdentityInput


def _bcrypt_fits(value: str) -> str:
    # bcrypt only uses the first 72 bytes and bcrypt>=5 refuses longer input.
    if len(value.encode("utf-8")) > 72:
        raise ValueError("Password must be at most 72 bytes.")
    return value


# The password policy for every place a new password is chosen.
NewPassword = Annotated[str, Field(min_length=8), AfterValidator(_bcrypt_fits)]


class LoginRequest(BaseModel):
    """
    Login request payload. Required fields depend on AUTH_MODE:
    - otp:          email
    - password:     email + password
    - password+otp: email + password (OTP verification follows separately)
    """

    email: EmailStr
    password: Optional[str] = None


class LoginResponse(BaseModel):
    """
    Login response. For modes that require OTP, returns session_id and the
    client should call /auth/verify-otp next. For password-only mode, tokens
    are returned directly (session_id is None).
    """

    message: str
    session_id: Optional[uuid.UUID] = None
    # When password-only, tokens are returned immediately
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    token_type: Optional[str] = None
    expires_in: Optional[int] = None
    user: Optional["AuthUserResponse"] = None


class OTPVerifyRequest(BaseModel):
    session_id: uuid.UUID
    otp_code: str


class OTPVerifyResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int  # Access token expiry in seconds
    user: "AuthUserResponse"


class InfoResponse(BaseModel):
    """Public, unauthenticated instance info for SDK/client discovery."""

    auth_mode: Literal["otp", "password", "password+otp"]
    version: str
    features: dict[str, bool] = Field(default_factory=dict)
    # What installed apps publish about themselves, keyed by manifest
    # namespace: the merged public_info of every active manifest in that
    # namespace. Absent namespace = not installed here.
    services: dict[str, dict[str, Any]] = Field(default_factory=dict)


class ChangePasswordRequest(BaseModel):
    """User changes their own password."""

    current_password: str
    new_password: NewPassword


class AdminCreateResetLinkResponse(BaseModel):
    """Returned to admin after generating a one-time password reset token."""

    user_id: uuid.UUID
    reset_token: str  # Plaintext, returned once — admin delivers out-of-band
    expires_at: datetime


class ResetPasswordRequest(BaseModel):
    """User redeems a reset token to set a new password."""

    reset_token: str
    new_password: NewPassword


class SetupLinkExchangeRequest(BaseModel):
    """The token from a setup link (`<console>/ui/?token=...`)."""

    token: str = Field(min_length=1, max_length=512)


class SetupLinkExchangeResponse(BaseModel):
    """The link is spent; `setup_token` lets the holder set a password until
    `expires_at`. Keep it out of URLs."""

    setup_token: str
    email: str
    has_password: bool
    expires_at: datetime


class SetupLinkCompleteRequest(BaseModel):
    setup_token: str = Field(min_length=1, max_length=512)
    new_password: NewPassword


class AuthUserResponse(BaseModel):
    id: uuid.UUID
    email: str
    last_login_at: Optional[datetime]
    created_at: datetime
    roles: list[str] = []
    # Org-specific profile data — lets external services using Sinas tokens
    # read the user's fields via /auth/me (Sinas's "userinfo" endpoint)
    custom_fields: Optional[dict[str, Any]] = None

    class Config:
        from_attributes = True


class APIKeyCreate(BaseModel):
    name: str
    permissions: dict[str, bool]
    expires_at: Optional[datetime] = None


class APIKeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    key_prefix: str
    permissions: dict[str, bool]
    is_active: bool
    last_used_at: Optional[datetime]
    expires_at: Optional[datetime]
    created_at: datetime

    class Config:
        from_attributes = True


class APIKeyCreatedResponse(APIKeyResponse):
    api_key: str  # Only returned once upon creation


class RefreshRequest(BaseModel):
    """Request to refresh access token using refresh token."""

    refresh_token: str


class RefreshResponse(BaseModel):
    """Response with new access token."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int  # Access token expiry in seconds


class LogoutRequest(BaseModel):
    """Request to logout (revoke refresh token)."""

    refresh_token: str


class CreateUserRequest(BaseModel):
    email: EmailStr
    custom_fields: Optional[dict[str, Any]] = None
    identities: list[UserIdentityInput] = Field(default_factory=list)


class TokenExchangeRequest(BaseModel):
    """
    Exchange an external identity for Sinas tokens. Called by a trusted
    partner backend (authenticated with an API key holding
    sinas.auth.exchange:all) after it has authenticated the user itself.
    """

    # The identity the caller asserts. Not needed with id_token: Sinas reads
    # it from the verified token (a subject given must match it).
    provider: Optional[str] = Field(default=None, min_length=1, max_length=255)
    subject: Optional[str] = Field(default=None, min_length=1, max_length=255)
    # The caller's OpenID Connect ID token for this sign-in, from an identity
    # provider configured in Sinas (matched by issuer and audience). Sinas
    # verifies it itself and signs the person in exactly as that provider's
    # console sign-in does: its allowedDomains, autoProvision, linking an
    # existing account by verified email, role mappings and claim mappings.
    # provider, email and auto_provision are then not used.
    id_token: Optional[str] = Field(default=None, min_length=1, max_length=16384)
    # The nonce the caller put in its authorization request; required with id_token.
    nonce: Optional[str] = Field(default=None, min_length=1, max_length=255)
    # The access token from the same sign-in: checks the ID token's at_hash,
    # and reaches userinfo for claims the ID token leaves out.
    access_token: Optional[str] = Field(default=None, min_length=1, max_length=16384)
    # Required for auto-provisioning; the new user's email. Never used to find
    # or link an existing user: an email already taken is refused (409)
    email: Optional[EmailStr] = None
    # Snapshot of provider claims; stored on the identity, refreshed each exchange
    metadata: Optional[dict[str, Any]] = None
    # Shallow-merged into the user's custom_fields on each exchange
    custom_fields: Optional[dict[str, Any]] = None
    # Create the user (with the configured default role) if unknown
    auto_provision: bool = False
    # The session's attribution context, e.g. {"orgId": "org-2"}: carried by
    # the tokens issued (and every refresh of them), and taken by the chats
    # they start (app/providers/attribution.py). Checked against the user's
    # memberships when ATTRIBUTION_MEMBERSHIPS is set.
    context: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _identity_given(self) -> "TokenExchangeRequest":
        if self.id_token:
            if not self.nonce:
                raise ValueError("nonce is required with id_token")
        elif not (self.provider and self.subject):
            raise ValueError("provider and subject are required (or an id_token)")
        return self


class TokenExchangeResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: "AuthUserResponse"
    # True when this exchange created the user
    provisioned: bool = False


class PermissionCheckRequest(BaseModel):
    """Request to check if user has permission(s)."""

    permissions: list[str]
    logic: Literal["AND", "OR"] = "AND"


class PermissionCheckResult(BaseModel):
    """Individual permission check result."""

    permission: str
    has_permission: bool


class PermissionCheckResponse(BaseModel):
    """Response with permission check results."""

    result: bool  # Overall result based on logic (AND/OR)
    logic: str
    checks: list[PermissionCheckResult]
