"""Tool discovery: resolve available tools for an agent/chat context."""
import logging
import uuid
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_effective_permissions
from app.core.config import settings
from app.core.permissions import check_permission
from app.models import Agent, Chat
from app.models.execution import Execution, ExecutionStatus
from app.services.code_execution import get_tool_definition as get_code_exec_tool_definition
from app.services.collection_tools import CollectionToolConverter
from app.services.component_tools import ComponentToolConverter
from app.services.connector_tools import ConnectorToolConverter
from app.services.function_tools import FunctionToolConverter
from app.services.query_tools import QueryToolConverter
from app.services.skill_tools import SkillToolConverter
from app.services.state_tools import StateTools
from app.services.user_context import load_user_context, merge_user_template_context

logger = logging.getLogger(__name__)


async def resolve_agent_patterns(
    db: AsyncSession,
    patterns: list[str],
    user_id: str,
    permissions: dict[str, bool],
) -> list[Agent]:
    """Resolve agent patterns to Agent objects.

    Supports:
    - "*/*" — all active agents
    - "namespace/*" — all active agents in namespace
    - "namespace/name" — specific agent by namespace/name
    - UUID string — legacy lookup by ID
    """
    from app.services.resource_resolver import resolve_resource_refs

    seen_ids: set[uuid.UUID] = set()
    resolved: list[Agent] = []

    for pattern in patterns:
        agents_to_check: list[Agent] = []

        if "/" in pattern:
            # Exact refs and wildcards resolve as every other enabled_* list
            # does; every agent then needs read access, exact ones included.
            agents_to_check = [a for _, a in await resolve_resource_refs(db, [pattern], Agent)]
        else:
            # Try as UUID (legacy)
            try:
                uuid.UUID(pattern)
                result = await db.execute(
                    select(Agent).where(Agent.id == pattern, Agent.is_active == True)
                )
                agent = result.scalar_one_or_none()
                if agent:
                    agents_to_check = [agent]
            except ValueError:
                pass

        for agent in agents_to_check:
            if agent.id in seen_ids:
                continue
            perm = f"sinas.agents/{agent.namespace}/{agent.name}.read:own"
            if check_permission(permissions, perm):
                seen_ids.add(agent.id)
                resolved.append(agent)

    return resolved


async def get_agent_tools(agents: list[Agent]) -> list[dict[str, Any]]:
    """Get tool definitions for resolved agent objects."""
    tools = []

    for agent in agents:
        if not agent.is_active:
            continue

        # Build tool definition for this agent
        tool_def = {
            "type": "function",
            "function": {
                "name": f"call_agent_{agent.namespace.lower().replace(' ', '_').replace('-', '_')}__{agent.name.lower().replace(' ', '_').replace('-', '_')}",
                "description": (
                    f"{agent.name}: {agent.description}"
                    if agent.description
                    else f"Call the {agent.name} agent"
                ),
                "_metadata": {
                    "agent_id": str(agent.id),
                },
            },
        }

        # Hidden parameters included in all agent tools
        _hidden = {
            "_chat_id": {
                "type": "string",
                "description": "Optional chat ID to resume a previous conversation with this agent instead of starting a new one. Use a chat_id returned from a previous call to continue that conversation.",
            },
        }

        # Build parameters - always include prompt + agent_id
        _prompt = {
            "prompt": {
                "type": "string",
                "description": "The message or query to send to the agent",
            },
        }

        if agent.input_schema and agent.input_schema.get("properties"):
            # Merge input_schema with prompt and hidden params
            params = dict(agent.input_schema)
            if "properties" not in params:
                params["properties"] = {}
            params["properties"] = {**_prompt, **params["properties"], **_hidden}
            if "required" not in params:
                params["required"] = []
            if "prompt" not in params["required"]:
                params["required"].append("prompt")
            tool_def["function"]["parameters"] = params
        else:
            # Default: simple prompt + hidden params
            tool_def["function"]["parameters"] = {
                "type": "object",
                "properties": {
                    **_prompt,
                    **_hidden,
                },
                "required": ["prompt"],
            }

        tools.append(tool_def)

    return tools



def strip_tool_metadata(
    tools: Optional[list[dict[str, Any]]]
) -> Optional[list[dict[str, Any]]]:
    """Remove _metadata from tools before sending to LLM provider.

    LLM providers don't accept extra fields in tool definitions.
    """
    if not tools:
        return tools

    clean_tools = []
    for tool in tools:
        clean_tool = tool.copy()
        if "function" in clean_tool and "_metadata" in clean_tool["function"]:
            clean_tool = {
                **clean_tool,
                "function": {
                    k: v for k, v in clean_tool["function"].items() if k != "_metadata"
                },
            }
        clean_tools.append(clean_tool)
    return clean_tools


async def get_available_tools(
    db: AsyncSession,
    user_id: str,
    chat: Chat,
    function_converter: FunctionToolConverter,
    query_converter: QueryToolConverter,
    skill_converter: SkillToolConverter,
    component_converter: ComponentToolConverter,
    collection_converter: CollectionToolConverter,
    connector_converter: Optional[ConnectorToolConverter] = None,
) -> list[dict[str, Any]]:
    """Get all available tools (functions + context + agents + execution continuation)."""
    tools: list[dict[str, Any]] = []

    # No agent = no tools
    if not chat.agent_id:
        return tools

    # Get agent configuration
    # From the session when the caller already loaded it: no query.
    agent = await db.get(Agent, chat.agent_id)
    if not agent:
        return tools

    # The user's effective permissions, looked up once: every wildcard in
    # the agent's enabled_* lists expands only to what they may use.
    user_permissions = await get_effective_permissions(db, user_id)

    # Add state tools (based on agent's enabled stores)
    context_tool_defs = await StateTools.get_tool_definitions(
        db=db,
        user_id=user_id,
        enabled_stores=agent.enabled_stores,
        permissions=user_permissions,
    )
    tools.extend(context_tool_defs)

    # Add agent tools (other agents this agent can call)
    agent_enabled = agent.enabled_agents or []
    if agent_enabled:
        resolved_agents = await resolve_agent_patterns(
            db, agent_enabled, user_id, user_permissions
        )
        # Exclude self to prevent recursion
        resolved_agents = [a for a in resolved_agents if a.id != chat.agent_id]
        agent_tools = await get_agent_tools(resolved_agents)
        tools.extend(agent_tools)

    # Get agent input context for function parameter templating
    agent_input_context = {}
    if chat.chat_metadata and "agent_input" in chat.chat_metadata:
        agent_input_context = chat.chat_metadata["agent_input"]

    # Expose the platform-provided user context as {{user.*}} in locked and
    # overridable tool parameters (overrides any "user" key from agent input —
    # not spoofable)
    user_ctx = await load_user_context(db, user_id)
    agent_input_context = merge_user_template_context(agent_input_context, user_ctx)

    # Get function tools (only if list has items - opt-in)
    if agent.enabled_functions and len(agent.enabled_functions) > 0:
        function_tools = await function_converter.get_available_functions(
            db=db,
            user_id=user_id,
            enabled_functions=agent.enabled_functions,
            function_parameters=agent.function_parameters,
            agent_input_context=agent_input_context,
            permissions=user_permissions,
        )
        tools.extend(function_tools)

    # Get query tools (only if list has items - opt-in)
    if agent.enabled_queries and len(agent.enabled_queries) > 0:
        query_tools = await query_converter.get_available_queries(
            db=db,
            user_id=user_id,
            enabled_queries=agent.enabled_queries,
            query_parameters=agent.query_parameters,
            agent_input_context=agent_input_context,
            permissions=user_permissions,
        )
        tools.extend(query_tools)

    # Get skill tools (only if list has items - opt-in)
    if agent.enabled_skills and len(agent.enabled_skills) > 0:
        skill_tools = await skill_converter.get_available_skills(
            db=db, enabled_skills=agent.enabled_skills
        )
        tools.extend(skill_tools)

    # Get collection tools (only if list has items - opt-in)
    if agent.enabled_collections and len(agent.enabled_collections) > 0:
        collection_tools = await collection_converter.get_available_collections(
            db=db, user_id=user_id, enabled_collections=agent.enabled_collections,
            permissions=user_permissions,
        )
        tools.extend(collection_tools)

    # Get component tools (only if list has items - opt-in)
    if agent.enabled_components and len(agent.enabled_components) > 0:
        component_tools = await component_converter.get_available_components(
            db=db, enabled_components=agent.enabled_components, user_id=user_id,
            permissions=user_permissions,
        )
        tools.extend(component_tools)

    # Get connector tools (only if list has items - opt-in)
    if connector_converter and agent.enabled_connectors and len(agent.enabled_connectors) > 0:
        agent_input = chat.chat_metadata.get("agent_input", {}) if chat.chat_metadata else {}
        connector_tools = await connector_converter.get_available_connectors(
            db=db,
            enabled_connectors=agent.enabled_connectors,
            agent_input_context=agent_input,
            user_id=user_id,
            permissions=user_permissions,
        )
        tools.extend(connector_tools)

    # Get MCP server tools (only if list has items - opt-in). A server that
    # doesn't answer contributes nothing — never a failed turn.
    enabled_mcp_servers = getattr(agent, "enabled_mcp_servers", None) or []
    if enabled_mcp_servers:
        from app.services.mcp_tools import McpToolConverter

        mcp_tools = await McpToolConverter().get_available_tools(
            db=db, enabled_mcp_servers=enabled_mcp_servers, user_id=user_id
        )
        tools.extend(mcp_tools)
        # A server may answer with a task (MCP Tasks); these follow it up.
        from app.services.mcp_tasks import get_tool_definitions as mcp_task_tools

        tools.extend(mcp_task_tools())

    # Get pipeline tools (only if list has items - opt-in)
    enabled_pipelines = getattr(agent, "enabled_pipelines", None) or []
    if enabled_pipelines:
        from app.services.pipeline_tools import PipelineToolConverter

        pipeline_tools = await PipelineToolConverter().get_available_pipelines(
            db=db, user_id=user_id, enabled_pipelines=enabled_pipelines,
            permissions=user_permissions,
        )
        tools.extend(pipeline_tools)

    # Add built-in retrieve_tool_result tool (always available).
    # The description is deliberately strict: agents (especially Claude) tend
    # to invent ids if the description is vague, then the result lookup
    # fails. The only legitimate use is following an explicit placeholder
    # the conversation history inserted to save context.
    tools.append({
        "type": "function",
        "function": {
            "name": "retrieve_tool_result",
            "description": (
                "Look up the full result of an earlier tool call ONLY when "
                "the conversation history contains a placeholder of the form "
                "'[Result from <tool> (tool_call_id: <id>). Use "
                "retrieve_tool_result(\"<id>\") to access full data.]'. "
                "Pass the exact id from that placeholder. Do NOT call this "
                "with a guessed or invented id. If you don't see such a "
                "placeholder, the prior tool result is still inline in the "
                "conversation — just re-read it from there."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_call_id": {
                        "type": "string",
                        "description": (
                            "The tool_call_id copied verbatim from a "
                            "'[…tool_call_id: X…]' placeholder in the chat. "
                            "Never invent this value."
                        ),
                    }
                },
                "required": ["tool_call_id"],
            },
        },
    })

    # Bind Sinas system tools (opt-in platform capabilities)
    from app.services.system_tool_helpers import code_execution_internet, has_system_tool
    system_tools = agent.system_tools or []
    # Not advertised when disabled: offering a tool the platform will refuse
    # wastes context and invites retry loops when the model keeps trying it.
    if has_system_tool(system_tools, "codeExecution") and settings.code_execution_enabled:
        internet = code_execution_internet(system_tools)
        code_exec_tool = await get_code_exec_tool_definition(db, internet=internet)
        if has_system_tool(system_tools, "workbench"):
            code_exec_tool["function"]["description"] += (
                " The workbench files of this chat are materialized into the "
                "working directory, and files you create or modify there are "
                "persisted back to the workbench after the run. Large files "
                "appear as lazy stubs whose content loads automatically on "
                "open(); call workbench_fetch(path) first when passing a lazy "
                "file to native code that bypasses Python's open()."
            )
            if not internet:
                code_exec_tool["function"]["description"] += (
                    " Without internet access, the workbench is how files reach your code."
                )
        tools.append(code_exec_tool)
    if has_system_tool(system_tools, "packageManagement"):
        from app.services.package_tools import get_package_tool_definitions
        tools.extend(get_package_tool_definitions())
    if has_system_tool(system_tools, "artifacts"):
        from app.services.artifact_tools import get_artifact_tool_definitions
        tools.extend(get_artifact_tool_definitions())
    if has_system_tool(system_tools, "configIntrospection"):
        from app.services.config_tools import get_config_tool_definitions
        tools.extend(get_config_tool_definitions())
    if has_system_tool(system_tools, "databaseIntrospection"):
        from app.services.db_introspection_tools import get_db_introspection_tool_definitions
        tools.extend(get_db_introspection_tool_definitions())
    if has_system_tool(system_tools, "workbench"):
        from app.services.workbench import get_workbench_tool_definitions
        tools.extend(get_workbench_tool_definitions())
    if has_system_tool(system_tools, "askUser"):
        from app.services.ask_user_tools import get_ask_user_tool_definition
        tools.append(get_ask_user_tool_definition())
    if has_system_tool(system_tools, "background"):
        from app.services.chat_wakeups import get_background_tool_definitions
        tools.extend(get_background_tool_definitions(
            code_execution_available=has_system_tool(system_tools, "codeExecution")
            and settings.code_execution_enabled
        ))

    # Check for paused executions belonging to this chat
    result = await db.execute(
        select(Execution)
        .where(Execution.chat_id == chat.id, Execution.status == ExecutionStatus.AWAITING_INPUT)
        .limit(10)
    )
    paused_executions = result.scalars().all()

    if paused_executions:
        # Add continue_execution tool with details about paused executions
        execution_list = "\n".join(
            [
                f"- {ex.execution_id}: {ex.function_name} - {ex.input_prompt}"
                for ex in paused_executions
            ]
        )

        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "continue_execution",
                    "description": f"Continue a paused function execution by providing required input. Currently paused executions:\n{execution_list}",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "execution_id": {
                                "type": "string",
                                "description": "The execution ID to continue",
                                "enum": [ex.execution_id for ex in paused_executions],
                            },
                            "input": {
                                "type": "object",
                                "description": "Input data to provide to the paused execution",
                            },
                        },
                        "required": ["execution_id", "input"],
                    },
                },
            }
        )

    return tools
