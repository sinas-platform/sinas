"""`valueFromEnv` on a config secret (and `apiKeyFromEnv` on a config LLM
provider): the value read from the backend's own environment when the
startup apply (CONFIG_FILE + AUTO_APPLY_CONFIG) runs.

What a deployment declares as code (identity providers, connectors) often
needs a credential. With `valueFromEnv` the file names an environment
variable instead of holding the value, so neither the file nor git ever
carries it: the platform (a Kubernetes Secret through `secretKeyRef`, a
compose `env_file`) puts it in the environment.

Two rules keep this from becoming a way to read the process environment:

- Only the startup apply resolves it. Every request-driven apply (the config
  endpoints, packages, the agents' tools, dry runs included) refuses a
  config that uses it: a caller with config rights must not be able to copy
  an environment variable into a secret it can then use.
- Sinas's own settings are never readable, whichever channel: every field of
  `Settings` (so a new setting is covered without touching this file), the
  variables read outside it, and Sinas's own prefixes.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache

# Read outside Settings (os.getenv), or set beside Sinas by its images,
# compose files and chart: never a secret's source either.
_EXTRA_DENIED = frozenset(
    {
        "DATABASE_URL",
        "SECRET_KEY",
        "ENCRYPTION_KEY",
        "PLATFORM_API_KEY",
        "SUPERADMIN_EMAIL",
        "SUPERADMIN_PASSWORD",
        "REDIS_URL",
        "JWT_PRIVATE_KEY",
        "SMTP_PASSWORD",
        "CLICKHOUSE_PASSWORD",
        "POSTGRES_PASSWORD",
        "POSTGRES_USER",
        "PGPASSWORD",
        "FILE_STORAGE_BACKEND",
        "FILE_STORAGE_PATH",
        "DOCKER_HOST",
        "POD_NAMESPACE",
        "CONFIG_FILE",
        "AUTO_APPLY_CONFIG",
    }
)

# Sinas's own namespaces: whatever is (or will be) set under them.
_DENIED_PREFIXES = (
    "SINAS_",
    "DATABASE_",
    "REDIS_",
    "CLICKHOUSE_",
    "POSTGRES_",
    "SUPERADMIN_",
    "SMTP_",
    "JWT_",
    "OTEL_",
)

ENV_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"


def _env_names_of_settings() -> set[str]:
    """Every environment name a Settings field is read from: its name (with
    the env prefix, if any) and any alias. Upper-cased: Settings matches
    environment names case-insensitively."""
    from pydantic import AliasChoices, AliasPath

    from app.core.config import Settings

    prefix = (Settings.model_config.get("env_prefix") or "").upper()
    names: set[str] = set()
    for field_name, field in Settings.model_fields.items():
        names.add(f"{prefix}{field_name}".upper())
        aliases = [field.alias, field.validation_alias]
        for alias in aliases:
            if isinstance(alias, str):
                names.add(alias.upper())
            elif isinstance(alias, AliasChoices):
                for choice in alias.choices:
                    if isinstance(choice, str):
                        names.add(choice.upper())
                    elif isinstance(choice, AliasPath) and choice.path and isinstance(choice.path[0], str):
                        names.add(choice.path[0].upper())
            elif isinstance(alias, AliasPath) and alias.path and isinstance(alias.path[0], str):
                names.add(alias.path[0].upper())
    return names


@lru_cache(maxsize=1)
def denied_env_names() -> frozenset[str]:
    """The exact names never readable through `valueFromEnv` (prefixes come
    on top: see `is_denied`)."""
    return frozenset(_env_names_of_settings() | _EXTRA_DENIED)


def is_denied(env_name: str) -> bool:
    upper = env_name.upper()
    return upper in denied_env_names() or upper.startswith(_DENIED_PREFIXES)


class ValueFromEnvError(ValueError):
    """A `valueFromEnv` that can't be resolved. The message names the
    secret and the variable, never a value."""


def check_env_name(env_name: str, field: str = "valueFromEnv") -> None:
    """Refuse a name that isn't a variable name, or that is one of Sinas's
    own. `field` is the config field that names it, for the message.
    Raises ValueFromEnvError."""
    if not re.match(ENV_NAME_PATTERN, env_name):
        raise ValueFromEnvError(
            f"{field} '{env_name}' is not an environment variable name: use letters, "
            "digits and _, not starting with a digit."
        )
    if is_denied(env_name):
        raise ValueFromEnvError(
            f"{field} '{env_name}' names one of Sinas's own settings, which are never "
            "readable through config. Give the value its own variable."
        )


def resolve_value_from_env(
    resource: str, env_name: str, field: str = "valueFromEnv"
) -> str:
    """The value of `env_name` in this process's environment, for the startup
    apply. `resource` names what it is for ("Secret 'x'", "LLM provider 'y'")
    and `field` the config field, for the messages. Refuses Sinas's own
    settings and a variable that is unset or empty. Raises ValueFromEnvError."""
    check_env_name(env_name, field)
    value = os.environ.get(env_name)
    if not value:
        state = "is not set" if value is None else "is empty"
        raise ValueFromEnvError(
            f"{resource}: environment variable '{env_name}' ({field}) {state} "
            "in the process that applies the config."
        )
    return value
