"""Secrets applier — shared secrets.

Private secrets are a user's own credentials, not configuration: config and
packages never declare them, and they stay outside this path (and outside
change history). Shared ones are what config declares, what a package's
secret variables fill in, and what connectors and pipelines resolve.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Optional

from sqlalchemy import select

from app.core.encryption import encryption_service
from app.core.secret_env import ValueFromEnvError, resolve_value_from_env
from app.core.secret_refs import SECRET_NAME_PATTERN
from app.models.secret import Secret
from app.schemas.spec.secret import SecretSpec
from app.services.resources.base import (
    ApplierError,
    ApplyContext,
    OwnershipDecision,
    ResourceApplier,
    ownership_decision,
)

logger = logging.getLogger(__name__)


class SecretApplier(ResourceApplier[SecretSpec]):
    kind = "secrets"
    label = "Secret"
    noun = "secret"
    config_section = "secrets"
    spec_model = SecretSpec
    model = Secret
    # A config re-applied without the value (or description) keeps it.
    keep_unless_declared = ("value", "description")
    # An operator's credential outlives the package that asked for it:
    # uninstall and upgrades never deleted secrets, and still don't.
    deleted_with_package = False

    def key_of(self, spec: SecretSpec) -> str:
        return spec.key

    def key_of_row(self, row: Secret) -> str:
        return row.name

    def config_key(self, item: Any) -> str:
        return item.name

    def declared_from_config(self, declared: dict[str, Any], ctx: ApplyContext) -> dict[str, Any]:
        """`valueFromEnv` becomes the value, read from this process's
        environment: on the startup apply only. From here on it is a value
        like any other (redacted in changes and history, never exported),
        so an unchanged variable leaves the secret unchanged."""
        env_name = declared.get("valueFromEnv")
        if env_name is None:
            return declared
        if not ctx.allow_value_from_env:
            raise ApplierError(
                f"Secret '{declared.get('name')}': valueFromEnv is only read by the startup "
                "apply (CONFIG_FILE with AUTO_APPLY_CONFIG)."
            )
        rest = {k: v for k, v in declared.items() if k != "valueFromEnv"}
        try:
            value = resolve_value_from_env(f"Secret '{declared.get('name')}'", env_name)
        except ValueFromEnvError as e:
            raise ApplierError(str(e)) from None
        return {**rest, "value": value}

    async def find(self, ctx: ApplyContext, key: str) -> Secret | None:
        # Shared only: a private secret of the same name is another user's.
        return (
            await ctx.db.execute(
                select(Secret)
                .where(Secret.name == key, Secret.visibility == "shared")
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    def spec_from_row(self, row: Secret) -> SecretSpec:
        try:
            value: Optional[str] = encryption_service.decrypt(row.encrypted_value)
        except Exception:  # unreadable (key changed): treated as unknown
            logger.warning("Secret '%s' could not be decrypted", row.name)
            value = None
        return SecretSpec.model_construct(
            name=row.name, description=row.description or None, value=value
        )

    def new_row(self, spec: SecretSpec, ctx: ApplyContext) -> Secret:
        return Secret(user_id=uuid.UUID(str(ctx.owner_user_id)), visibility="shared")

    def write_fields(self, row: Secret, spec: SecretSpec) -> None:
        row.name = spec.name
        row.description = spec.description
        if spec.value is not None:
            row.encrypted_value = encryption_service.encrypt(spec.value)

    def ownership(self, row: Secret, ctx: ApplyContext) -> OwnershipDecision:
        # A package may fill in a secret that already exists (its secret
        # variables write it just before the package applies), as it always
        # could. Safe here, unlike other kinds: packages never delete secrets.
        # So adoptUnmanaged changes nothing for them, and a value is only
        # replaced when the package declares one (left out, the stored one stays).
        # Except a secret someone detached on purpose: that's theirs now, and
        # only adoptUnmanaged takes it back, as for every other kind.
        if (
            ctx.origin == "package"
            and row.managed_by is None
            and getattr(row, "detached_from", None) is None
        ):
            return "write"
        return ownership_decision(row.managed_by, ctx, row.config_name)

    async def check_new_references(
        self, spec: SecretSpec, ctx: ApplyContext, current: Optional[SecretSpec]
    ) -> None:
        # New secrets get the REST name rule, so a `{{ NAME }}` reference can
        # always name them. On create only: rows config created before the
        # rule keep working, and can still be updated. Restoring a deleted
        # one from history recreates that row, under its old name.
        if (
            current is None
            and ctx.restore_resource_id is None
            and not re.match(SECRET_NAME_PATTERN, spec.name)
        ):
            raise ApplierError(
                f"Secret name '{spec.name}' is not allowed: use letters, digits and _, "
                "not starting with a digit (e.g. GITHUB_TOKEN)."
            )
        await super().check_new_references(spec, ctx, current)

    async def check_references(self, spec: SecretSpec, ctx: ApplyContext) -> None:
        # Runs on create (no reference fields to change on update). A package
        # preview has the value of a secret variable without saving it.
        if spec.value is None and not ctx.declared("secrets", spec.name):
            raise ApplierError(
                f"Secret '{spec.name}' does not exist and no value provided — cannot create."
            )

    def secret_values(self, spec: SecretSpec) -> dict[str, Any]:
        return {"value": spec.value} if spec.value is not None else {}

    def with_secrets(self, state: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
        return {**state, "value": secrets["value"]} if "value" in secrets else state
