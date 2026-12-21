"""Which kinds have an applier — and so can be restored from history."""

from typing import Optional

from app.services.resources.base import ResourceApplier


def _applier_classes() -> list[type[ResourceApplier]]:
    """Every migrated kind, in config dependency order."""
    from app.services.resources.agents import AgentApplier
    from app.services.resources.collections import CollectionApplier
    from app.services.resources.components import ComponentApplier
    from app.services.resources.connectors import ConnectorApplier
    from app.services.resources.database_connections import DatabaseConnectionApplier
    from app.services.resources.database_triggers import DatabaseTriggerApplier
    from app.services.resources.dependencies import DependencyApplier
    from app.services.resources.functions import FunctionApplier
    from app.services.resources.identity_providers import IdentityProviderApplier
    from app.services.resources.llm_providers import LLMProviderApplier
    from app.services.resources.manifests import ManifestApplier
    from app.services.resources.mcp_servers import McpServerApplier
    from app.services.resources.package_repositories import PackageRepositoryApplier
    from app.services.resources.pipelines import PipelineApplier
    from app.services.resources.roles import RoleApplier
    from app.services.resources.queries import QueryApplier
    from app.services.resources.schedules import ScheduleApplier
    from app.services.resources.secrets import SecretApplier
    from app.services.resources.skills import SkillApplier
    from app.services.resources.stores import StoreApplier
    from app.services.resources.templates import TemplateApplier
    from app.services.resources.webhooks import WebhookApplier
    from app.services.resources.overlays import OverlayApplier

    return [
        RoleApplier, SecretApplier, IdentityProviderApplier, PackageRepositoryApplier, LLMProviderApplier, DatabaseConnectionApplier, DependencyApplier,
        ConnectorApplier, McpServerApplier, FunctionApplier, SkillApplier, QueryApplier, TemplateApplier,
        CollectionApplier, StoreApplier, ManifestApplier, PipelineApplier, ComponentApplier, AgentApplier,
        WebhookApplier, ScheduleApplier,
        DatabaseTriggerApplier,
        # Last: an overlay re-derives a package's resource, after everything
        # the adapted resource may refer to.
        OverlayApplier,
    ]


def applier_for(kind: str) -> Optional[ResourceApplier]:
    """The applier for a resource kind, or None if it hasn't migrated yet."""
    for applier_class in _applier_classes():
        if applier_class.kind == kind:
            return applier_class()
    return None


def all_appliers() -> list[ResourceApplier]:
    """Every migrated kind, in config dependency order."""
    return [applier_class() for applier_class in _applier_classes()]
