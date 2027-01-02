"""Connectors API endpoints.

Writes go through ConnectorApplier — the same path config apply and package
install use — so validation, ownership and change history are identical on
every channel. OAuth sign-in and test calls are runtime operations and stay
here.
"""
import ipaddress
import json
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_with_permissions, set_permission_used
from app.core.database import get_db
from app.core.config import normalize_origin, settings
from app.core.encryption import encryption_service
from app.core.oauth_state import (
    START_TICKET_TTL_SECONDS,
    begin_flow,
    consume_pending_completion,
    set_bind_cookie,
    store_start_ticket,
)
from app.core.permissions import check_permission
from app.models.connector import Connector
from app.models.connector_oauth_token import ConnectorOAuthToken
from app.schemas.connector import (
    ConnectorCreate,
    ConnectorResponse,
    ConnectorTestRequest,
    ConnectorTestResponse,
    ConnectorUpdate,
    OAuthAuthorizeResponse,
    OAuthCompleteRequest,
    OAuthStartRequest,
    OAuthStartResponse,
    OAuthStatusResponse,
    OpenAPIImportRequest,
    OpenAPIImportResponse,
    OperationConfig,
)
from app.services.connector_openapi import extract_auth, extract_operations, parse_openapi_spec
from app.services.connector_service import ConnectorAuthError, connector_service
from app.schemas.spec.connector import ConnectorSpec
from app.services.resources import ApplierError, ApplyContext
from app.services.resources.connectors import ConnectorApplier
from app.services.resources.patch import PatchRejected, patched_spec

router = APIRouter(prefix="/connectors", tags=["connectors"])

_applier = ConnectorApplier()


def _context(db: AsyncSession, user_id) -> ApplyContext:
    return ApplyContext(
        db=db, origin="api", actor_user_id=str(user_id), owner_user_id=str(user_id)
    )


def _spec(data: dict) -> ConnectorSpec:
    from pydantic import ValidationError

    try:
        return ConnectorSpec.model_validate(data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=json.loads(e.json(include_url=False)))


async def _locked(ctx: ApplyContext, authorized: Connector) -> Connector:
    """The row the permission check authorized, locked until commit (the
    permission lookup doesn't lock).

    Re-read by id, never by name: one deleted and recreated under that name
    meanwhile is another resource. And still under the name and owner the
    check authorized: permissions are scoped by namespace/name and owner, so
    a row renamed or handed over meanwhile may be outside them."""
    namespace, name, owner = authorized.namespace, authorized.name, authorized.user_id
    connector = await _applier.find_by_id(ctx, authorized.id)
    if connector is None:  # deleted between the permission check and now
        raise HTTPException(status_code=404, detail="Connector not found")
    if (connector.namespace, connector.name, connector.user_id) != (namespace, name, owner):
        raise HTTPException(
            status_code=409, detail="Connector changed while this request ran; try again"
        )
    return connector


async def _write(ctx: ApplyContext, spec: ConnectorSpec, **kwargs):
    from sqlalchemy.exc import IntegrityError

    try:
        return await _applier.apply(spec, ctx, **kwargs)
    except ApplierError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except IntegrityError:
        # Lost a race to a concurrent create or rename of the same name (the
        # applier's check can't lock a row that doesn't exist yet).
        raise HTTPException(status_code=400, detail=f"Connector '{spec.key}' already exists")


async def _commit(db: AsyncSession, ctx: ApplyContext) -> None:
    await db.commit()
    await ctx.effects.flush()


@router.post("/parse-openapi", response_model=OpenAPIImportResponse)
async def parse_openapi_standalone(
    request: Request,
    import_data: OpenAPIImportRequest,
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Parse an OpenAPI spec and return operations. No connector required."""
    _user_id, permissions = current_user_data

    permission = "sinas.connectors.create:own"
    if not check_permission(permissions, permission):
        set_permission_used(request, permission, has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized")
    set_permission_used(request, permission)

    spec_str = import_data.spec
    if not spec_str and import_data.spec_url:
        parsed = urlparse(import_data.spec_url)
        if parsed.scheme not in ("http", "https"):
            raise HTTPException(status_code=400, detail="Only http/https URLs are allowed")
        try:
            import socket
            resolved_ip = socket.getaddrinfo(parsed.hostname, None, socket.AF_UNSPEC)[0][4][0]
            if ipaddress.ip_address(resolved_ip).is_private:
                raise HTTPException(status_code=400, detail="URLs pointing to private networks are not allowed")
        except socket.gaierror:
            raise HTTPException(status_code=400, detail="Could not resolve hostname")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(import_data.spec_url)
                resp.raise_for_status()
                spec_str = resp.text
        except httpx.HTTPError as e:
            raise HTTPException(status_code=400, detail=f"Failed to fetch spec: {e}")

    if not spec_str:
        raise HTTPException(status_code=400, detail="Either 'spec' or 'spec_url' must be provided")

    try:
        spec = parse_openapi_spec(spec_str)
        raw_ops = extract_operations(spec)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Extract spec metadata
    info = spec.get("info", {})
    spec_title = info.get("title")
    spec_description = info.get("description")
    servers = spec.get("servers", [])
    spec_base_url = servers[0].get("url") if servers else None

    # Derive base_url from spec_url if not in spec
    if not spec_base_url and import_data.spec_url:
        parsed_url = urlparse(import_data.spec_url)
        spec_base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"

    if import_data.operations:
        raw_ops = [op for op in raw_ops if op["name"] in import_data.operations]

    warnings: list[str] = []
    parsed_ops = []
    for op in raw_ops:
        try:
            parsed_ops.append(OperationConfig(**op))
        except Exception as e:
            warnings.append(f"Skipped operation '{op.get('name', '?')}': {e}")

    return OpenAPIImportResponse(
        operations=parsed_ops,
        warnings=warnings,
        spec_title=spec_title,
        spec_description=spec_description,
        spec_base_url=spec_base_url,
        suggested_auth=extract_auth(spec),
    )


@router.post("", response_model=ConnectorResponse, status_code=status.HTTP_201_CREATED)
async def create_connector(
    request: Request,
    data: ConnectorCreate,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Create a new connector."""
    user_id, permissions = current_user_data

    permission = "sinas.connectors.create:own"
    if not check_permission(permissions, permission):
        set_permission_used(request, permission, has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to create connectors")
    set_permission_used(request, permission)

    ctx = _context(db, user_id)
    # A clash is a 400 "Connector 'ns/name' already exists", as before — now
    # also when two creates race (see _write).
    result = await _write(ctx, _spec(data.model_dump()), must_create=True)
    await _commit(db, ctx)
    await db.refresh(result.obj)
    return ConnectorResponse.model_validate(result.obj)


@router.get("", response_model=list[ConnectorResponse])
async def list_connectors(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """List connectors."""
    user_id, permissions = current_user_data

    connectors = await Connector.list_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read"
    )
    set_permission_used(request, "sinas.connectors.read")
    return [ConnectorResponse.model_validate(c) for c in connectors]


@router.get("/{namespace}/{name}", response_model=ConnectorResponse)
async def get_connector(
    request: Request,
    namespace: str,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Get a specific connector."""
    user_id, permissions = current_user_data

    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.connectors/{namespace}/{name}.read")
    return ConnectorResponse.model_validate(connector)


@router.put("/{namespace}/{name}", response_model=ConnectorResponse)
async def update_connector(
    request: Request,
    namespace: str,
    name: str,
    data: ConnectorUpdate,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Update a connector."""
    user_id, permissions = current_user_data

    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="update",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.connectors/{namespace}/{name}.update")

    ctx = _context(db, user_id)
    connector = await _locked(ctx, connector)
    # As before: fields left out (or sent as null) are unchanged; auth,
    # headers and operations are replaced whole. A rename onto an existing
    # connector is now a 400 rather than a 500.
    patch = {key: value for key, value in data.model_dump().items() if value is not None}
    try:
        spec = patched_spec(_applier.spec_from_row(connector), patch)
    except PatchRejected as e:
        raise HTTPException(status_code=422, detail=e.detail)
    await _write(ctx, spec, existing=connector)
    await _commit(db, ctx)
    await db.refresh(connector)
    return ConnectorResponse.model_validate(connector)


@router.delete("/{namespace}/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connector(
    request: Request,
    namespace: str,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Delete a connector."""
    user_id, permissions = current_user_data

    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="delete",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.connectors/{namespace}/{name}.delete")

    ctx = _context(db, user_id)
    await _applier.delete(await _locked(ctx, connector), ctx)
    await _commit(db, ctx)
    return None


@router.post("/{namespace}/{name}/import-openapi", response_model=OpenAPIImportResponse)
async def import_openapi(
    request: Request,
    namespace: str,
    name: str,
    import_data: OpenAPIImportRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Import operations from an OpenAPI spec into a connector."""
    user_id, permissions = current_user_data

    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="update",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.connectors/{namespace}/{name}.update")

    # Get spec
    spec_str = import_data.spec
    if not spec_str and import_data.spec_url:
        parsed = urlparse(import_data.spec_url)
        if parsed.scheme not in ("http", "https"):
            raise HTTPException(status_code=400, detail="Only http/https URLs are allowed")
        try:
            import socket
            resolved_ip = socket.getaddrinfo(parsed.hostname, None, socket.AF_UNSPEC)[0][4][0]
            if ipaddress.ip_address(resolved_ip).is_private:
                raise HTTPException(status_code=400, detail="URLs pointing to private networks are not allowed")
        except socket.gaierror:
            raise HTTPException(status_code=400, detail="Could not resolve hostname")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(import_data.spec_url)
                resp.raise_for_status()
                spec_str = resp.text
        except httpx.HTTPError as e:
            raise HTTPException(status_code=400, detail=f"Failed to fetch spec: {e}")

    if not spec_str:
        raise HTTPException(status_code=400, detail="Either 'spec' or 'spec_url' must be provided")

    try:
        spec = parse_openapi_spec(spec_str)
        raw_ops = extract_operations(spec)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Filter operations if requested
    if import_data.operations:
        raw_ops = [op for op in raw_ops if op["name"] in import_data.operations]

    warnings = []
    parsed_ops = []
    for op in raw_ops:
        try:
            parsed_ops.append(OperationConfig(**op))
        except Exception as e:
            warnings.append(f"Skipped operation '{op.get('name', '?')}': {e}")

    applied = 0
    if import_data.apply and parsed_ops:
        # Merge into the connector's operations (replace by name, append the
        # rest, keep manually added ones) — as a normal edit: validated,
        # recorded in history, and detaching a managed connector.
        ctx = _context(db, user_id)
        connector = await _locked(ctx, connector)
        stored = _applier.spec_from_row(connector)
        operations = [op.model_dump() for op in stored.operations]
        for op in parsed_ops:
            op_dict = op.model_dump()
            index = next(
                (i for i, existing in enumerate(operations) if existing.get("name") == op.name),
                None,
            )
            if index is None:
                operations.append(op_dict)
            else:
                operations[index] = op_dict
            applied += 1
        try:
            spec = patched_spec(stored, {"operations": operations})
        except PatchRejected as e:
            raise HTTPException(status_code=422, detail=e.detail)
        await _write(ctx, spec, existing=connector)
        await _commit(db, ctx)

    return OpenAPIImportResponse(
        operations=parsed_ops,
        warnings=warnings,
        applied=applied,
    )


async def _oauth_connector(
    request: Request, db: AsyncSession, current_user_data, namespace: str, name: str
) -> Connector:
    """The connector, if the caller may read it and it uses per-user OAuth."""
    user_id, permissions = current_user_data
    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.connectors/{namespace}/{name}.read")
    if (connector.auth or {}).get("type") != "oauth2_authorization_code":
        raise HTTPException(status_code=400, detail="Connector is not configured for OAuth authorization-code auth")
    return connector


async def _status(db: AsyncSession, connector: Connector, user_id) -> OAuthStatusResponse:
    result = await db.execute(
        select(ConnectorOAuthToken).where(
            and_(ConnectorOAuthToken.connector_id == connector.id, ConnectorOAuthToken.user_id == user_id)
        )
    )
    row = result.scalar_one_or_none()
    if not row:
        return OAuthStatusResponse(connected=False)
    return OAuthStatusResponse(connected=True, expires_at=row.expires_at, scope=row.scope)


@router.post("/{namespace}/{name}/oauth/authorize", response_model=OAuthAuthorizeResponse)
async def begin_oauth_authorization(
    request: Request,
    response: Response,
    namespace: str,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Begin the per-user OAuth authorization-code flow; returns the provider URL to open."""
    user_id, _ = current_user_data
    connector = await _oauth_connector(request, db, current_user_data, namespace, name)

    # Bind this flow to the initiating browser: the nonce is stored with the state AND set
    # as an HttpOnly cookie here; the callback requires the two to match. This is what stops
    # an attacker minting a state and having a victim complete it under the attacker's account.
    url, browser_nonce, state = await begin_flow(connector, user_id=str(user_id))
    if not url:
        raise HTTPException(status_code=400, detail="Connector OAuth config is incomplete (authorize_url/client_id)")
    set_bind_cookie(response, browser_nonce, state, secure=request.url.scheme == "https")
    return OAuthAuthorizeResponse(authorize_url=url)


@router.post("/{namespace}/{name}/oauth/start", response_model=OAuthStartResponse)
async def start_oauth_for_app(
    request: Request,
    namespace: str,
    name: str,
    body: OAuthStartRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Start the per-user OAuth flow for an app that calls Sinas server-side.

    Returns a single-use, short-lived `start_url` on the Sinas host. The app's page opens
    it in a popup; the person consents at the provider; the result page postMessages a
    completion code to `origin` (and only there); the app's server then redeems it at
    `oauth/complete` as the same user.
    """
    user_id, _ = current_user_data
    connector = await _oauth_connector(request, db, current_user_data, namespace, name)
    if not (connector.auth or {}).get("authorize_url") or not (connector.auth or {}).get("client_id"):
        raise HTTPException(status_code=400, detail="Connector OAuth config is incomplete (authorize_url/client_id)")

    if body and body.origin:
        origin = normalize_origin(body.origin)
    else:
        origin = normalize_origin(settings.public_console_url, strip_path=True)
    if origin is None:
        raise HTTPException(status_code=422, detail="origin must be 'scheme://host[:port]'")
    if origin not in settings.connector_oauth_allowed_origin_set:
        raise HTTPException(
            status_code=400,
            detail="origin is not allowed for connector OAuth (see CONNECTOR_OAUTH_ALLOWED_ORIGINS)",
        )

    ticket = await store_start_ticket(
        user_id=str(user_id), namespace=connector.namespace, name=connector.name, origin=origin
    )
    return OAuthStartResponse(
        start_url=f"{settings.public_base_url}/auth/connectors/oauth/start?{urlencode({'ticket': ticket})}",
        expires_in=START_TICKET_TTL_SECONDS,
    )


def _obtained_at(value) -> Optional[datetime]:
    """When a parked token was issued (epoch seconds in the pending entry), if known."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return None


@router.post("/{namespace}/{name}/oauth/complete", response_model=OAuthStatusResponse)
async def complete_oauth_for_app(
    request: Request,
    namespace: str,
    name: str,
    body: OAuthCompleteRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Redeem the completion code of an app-started flow, making the user's token live.

    The code is consumed on the first attempt whatever its outcome: a code presented by
    the wrong user or for the wrong connector is burnt, not left for another try (the
    person just starts again). Every refusal is the same 404, so a caller learns nothing
    about codes that aren't theirs.
    """
    user_id, _ = current_user_data
    connector = await _oauth_connector(request, db, current_user_data, namespace, name)

    pending = await consume_pending_completion(body.completion_code)
    if (
        pending is None
        or pending.get("user_id") != str(user_id)
        or pending.get("connector_id") != str(connector.id)
    ):
        raise HTTPException(status_code=404, detail="Unknown or expired completion code")

    try:
        payload = json.loads(encryption_service.decrypt(pending["token"]))
    except Exception:
        # Encryption key rotated between callback and completion, or a corrupt entry.
        raise HTTPException(status_code=404, detail="Unknown or expired completion code")

    stored = await connector_service.store_authorization_code_tokens(
        db, connector, str(user_id), payload,
        expected_identity=tuple(pending.get("oauth_identity") or ()),
        obtained_at=_obtained_at(pending.get("obtained_at")),
    )
    if not stored:
        raise HTTPException(
            status_code=409,
            detail="The connector's OAuth configuration changed during sign-in; start again",
        )
    # Re-credentialing is the recovery point for perUser pipelines that
    # skip-listed this user after consecutive failures.
    from app.services.pipeline_runner import reset_user_failure_state

    await reset_user_failure_state(db, str(user_id), connector_id=connector.id)
    return await _status(db, connector, user_id)


@router.get("/{namespace}/{name}/oauth/status", response_model=OAuthStatusResponse)
async def oauth_status(
    request: Request,
    namespace: str,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Report whether the current user has a stored OAuth token for this connector."""
    user_id, permissions = current_user_data
    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read",
        namespace=namespace, name=name,
    )
    return await _status(db, connector, user_id)


@router.delete("/{namespace}/{name}/oauth/token", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_oauth(
    request: Request,
    namespace: str,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Delete the current user's stored OAuth token for this connector."""
    user_id, permissions = current_user_data
    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read",
        namespace=namespace, name=name,
    )
    await db.execute(
        delete(ConnectorOAuthToken).where(
            and_(ConnectorOAuthToken.connector_id == connector.id, ConnectorOAuthToken.user_id == user_id)
        )
    )


@router.post("/{namespace}/{name}/test/{operation_name}", response_model=ConnectorTestResponse)
async def test_operation(
    request: Request,
    namespace: str,
    name: str,
    operation_name: str,
    test_data: ConnectorTestRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data=Depends(get_current_user_with_permissions),
):
    """Test a specific connector operation."""
    user_id, permissions = current_user_data

    connector = await Connector.get_with_permissions(
        db=db, user_id=user_id, permissions=permissions, action="read",
        namespace=namespace, name=name,
    )
    set_permission_used(request, f"sinas.connectors/{namespace}/{name}.read")

    # Get user token for sinas_token auth
    from app.core.auth import create_access_token
    from app.models.user import User
    user_result = await db.execute(select(User).where(User.id == user_id))
    user = user_result.scalar_one_or_none()
    user_token = create_access_token(user_id, user.email if user else "unknown")

    try:
        result = await connector_service.execute_operation(
            db=db,
            connector=connector,
            operation_name=operation_name,
            parameters=test_data.parameters,
            user_token=user_token,
            user_id=user_id,
        )
        return ConnectorTestResponse(
            status_code=result["status_code"],
            headers={k: v for k, v in result.get("headers", {}).items() if isinstance(v, str)},
            body=result.get("body"),
            elapsed_ms=result.get("elapsed_ms", 0),
        )
    except ConnectorAuthError as e:
        # Which secret is missing (never a value, nor a reference shaped like
        # one) is for those who may edit the connector; readers get what an
        # agent gets.
        editor = connector.can_user_access(str(user_id), permissions, "update")
        raise HTTPException(status_code=400, detail=e.detail if editor else str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Request failed: {e}")
