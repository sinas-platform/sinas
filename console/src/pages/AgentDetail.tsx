import { useParams, Link, useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { apiClient, API_BASE_URL } from '../lib/api';
import { useState, useEffect } from 'react';
import { ArrowLeft, Save, Trash2, Loader2, Bot, ArrowUp, ArrowDown, Plus, X } from 'lucide-react';
import type { AgentUpdate, EffortLevel } from '../types';
import { JSONSchemaEditor } from '../components/JSONSchemaEditor';
import { ApiUsage } from '../components/ApiUsage';
import { AccessSetting, JsonObjectSetting, NameListSetting, WildcardPatterns } from '../components/WildcardPatterns';
import { isWildcardRef } from '../lib/wildcardRefs';
import { packageOf, packageOwnedHint } from '../lib/packageOwnership';
import { PackageOwnership } from '../components/packages/PackageOwnership';
import { AgentAdaptation } from '../components/packages/AgentAdaptation';
import { useAuth } from '../lib/auth-context';
import {
  MAX_RETENTION_DAYS,
  defaultOptionLabel,
  retentionInputError,
  retentionDaysFor,
  retentionMode,
  type RetentionMode,
} from '../lib/retention';
import {
  moveRule,
  toolApprovalsDraft,
  toolApprovalsError,
  toolApprovalsPayload,
  type ToolApprovalAction,
  type ToolApprovals,
} from '../lib/toolApprovals';

export function AgentDetail() {
  const { namespace, name } = useParams<{ namespace: string; name: string }>();
  const navigate = useNavigate();
  const { instanceInfo } = useAuth();
  const codeExecutionEnabled = instanceInfo?.features?.code_execution !== false;
  const queryClient = useQueryClient();

  const { data: agent, isLoading } = useQuery({
    queryKey: ['agent', namespace, name],
    queryFn: () => apiClient.getAgent(namespace!, name!),
    enabled: !!namespace && !!name,
  });

  const { data: functions } = useQuery({
    queryKey: ['functions'],
    queryFn: () => apiClient.listFunctions(),
    retry: false,
  });

  const { data: skills } = useQuery({
    queryKey: ['skills'],
    queryFn: () => apiClient.listSkills(),
    retry: false,
  });

  const { data: stores } = useQuery({
    queryKey: ['stores'],
    queryFn: () => apiClient.listStores(),
    retry: false,
  });

  const { data: agents } = useQuery({
    queryKey: ['agents'],
    queryFn: () => apiClient.listAgents(),
    retry: false,
  });

  const { data: llmProviders } = useQuery({
    queryKey: ['llmProviders'],
    queryFn: () => apiClient.listLLMProviders(),
    retry: false,
  });

  const { data: collections } = useQuery({
    queryKey: ['collections'],
    queryFn: () => apiClient.listCollections(),
    retry: false,
  });

  const { data: queries } = useQuery({
    queryKey: ['queries'],
    queryFn: () => apiClient.listQueries(),
    retry: false,
  });

  const { data: connectors } = useQuery({
    queryKey: ['connectors'],
    queryFn: () => apiClient.listConnectors(),
    retry: false,
  });

  const { data: pipelines } = useQuery({
    queryKey: ['pipelines'],
    queryFn: () => apiClient.listPipelines(),
    retry: false,
  });

  const { data: mcpServers } = useQuery({
    queryKey: ['mcp-servers'],
    queryFn: () => apiClient.listMcpServers(),
    retry: false,
  });

  const { data: databaseConnections } = useQuery({
    queryKey: ['databaseConnections'],
    queryFn: () => apiClient.listDatabaseConnections(),
    retry: false,
  });

  const [formData, setFormData] = useState<AgentUpdate>({});

  // The provider this agent runs on: its own, or the default one. Prompt
  // caching is an Anthropic request setting; other providers ignore it.
  const selectedProviderId = agent && ('llm_provider_id' in formData ? formData.llm_provider_id : agent.llm_provider_id);
  const effectiveProvider = selectedProviderId
    ? llmProviders?.find((p) => p.id === selectedProviderId)
    : llmProviders?.find((p) => p.is_default);
  const cachingApplies = !effectiveProvider || effectiveProvider.provider_type.toLowerCase() === 'anthropic';
  const overrides = (agent && (formData.provider_overrides ?? agent.provider_overrides)) || {};

  const { data: components } = useQuery({
    queryKey: ['components'],
    queryFn: () => apiClient.listComponents(),
    retry: false,
  });

  const [toolsTab, setToolsTab] = useState<'assistants' | 'skills' | 'functions' | 'queries' | 'states' | 'collections' | 'components' | 'connectors' | 'mcp' | 'pipelines' | 'hooks' | 'status' | 'platform'>('assistants');
  const [expandedFunctionParams, setExpandedFunctionParams] = useState<Set<string>>(new Set());
  const [expandedConnectorParams, setExpandedConnectorParams] = useState<Set<string>>(new Set());
  // Raw text of an MCP tool-pattern input while it is being edited; split
  // into patterns on blur (splitting on every keystroke ate the separators).
  const [mcpPatternDrafts, setMcpPatternDrafts] = useState<Record<string, string>>({});
  // Chat retention: the select and, for "Delete after", the days as typed
  // (formData.retention_days holds the last valid value).
  const [retentionChoice, setRetentionChoice] = useState<RetentionMode>('default');
  const [retentionText, setRetentionText] = useState('');
  // Only what the user changes is validated: a stored value goes back as is.
  const [retentionTouched, setRetentionTouched] = useState(false);
  const retentionError = retentionInputError(retentionChoice, retentionText, retentionTouched);
  const retentionInvalid = retentionError !== null;
  // A server may be bound more than once (REST and config allow it; the
  // allowed tools are the union). The editor shows that union and writes
  // it back as one binding, so editing never drops a sibling's patterns.
  const mcpPatternsOf = (bindings: any[], server: string): string[] => {
    const mine = bindings.filter((x: any) => x.server === server);
    // An empty list means "every tool": one such binding makes the union everything.
    if (mine.some((x: any) => !(x.tools || []).length)) return [];
    return Array.from(new Set(mine.flatMap((x: any) => x.tools || [])));
  };
  const withMcpPatterns = (bindings: any[], server: string, tools: string[]): any[] => {
    const first = bindings.findIndex((x: any) => x.server === server);
    if (first < 0) return bindings;
    return bindings
      .map((x: any, i: number) => (i === first ? { ...x, tools } : x))
      .filter((x: any, i: number) => i === first || x.server !== server);
  };
  const [iconMode, setIconMode] = useState<'collection' | 'url'>('collection');
  const [iconCollectionNs, setIconCollectionNs] = useState('');
  const [iconCollectionName, setIconCollectionName] = useState('');
  const [iconCollectionFiles, setIconCollectionFiles] = useState<any[]>([]);

  // Initialize form data when agent loads
  useEffect(() => {
    if (agent) {
      setFormData({
        namespace: agent.namespace,
        name: agent.name,
        description: agent.description || '',
        llm_provider_id: agent.llm_provider_id || undefined,
        model: agent.model || undefined,
        temperature: agent.temperature,
        max_tokens: agent.max_tokens ?? undefined,
        system_prompt: agent.system_prompt || undefined,
        input_schema: agent.input_schema || {},
        output_schema: agent.output_schema || {},
        initial_messages: agent.initial_messages || [],
        is_active: agent.is_active,
        is_default: agent.is_default,
        enabled_functions: agent.enabled_functions || [],
        enabled_agents: agent.enabled_agents || [],
        enabled_skills: agent.enabled_skills || [],
        function_parameters: agent.function_parameters || {},
        enabled_queries: agent.enabled_queries || [],
        query_parameters: agent.query_parameters || {},
        enabled_stores: agent.enabled_stores || [],
        enabled_collections: agent.enabled_collections || [],
        enabled_components: agent.enabled_components || [],
        enabled_connectors: agent.enabled_connectors || [],
        enabled_mcp_servers: agent.enabled_mcp_servers || [],
        enabled_pipelines: agent.enabled_pipelines || [],
        hooks: agent.hooks || { on_user_message: [], on_assistant_message: [] },
        status_templates: agent.status_templates || {},
        icon: agent.icon || undefined,
        default_job_timeout: agent.default_job_timeout ?? undefined,
        default_keep_alive: agent.default_keep_alive,
        retention_days: agent.retention_days ?? null,
        system_tools: agent.system_tools || [],
        tool_approvals: agent.tool_approvals ? toolApprovalsDraft(agent.tool_approvals) : undefined,
      });
      setRetentionChoice(retentionMode(agent.retention_days));
      setRetentionText(agent.retention_days ? String(agent.retention_days) : '');
      setRetentionTouched(false);
    }
  }, [agent]);

  // The deployment's default, for the "Use default (N days)" label. Admins
  // only (sinas.retention.read:all); others see "Use default".
  const { data: retentionStatus } = useQuery({
    queryKey: ['retention-status'],
    queryFn: () => apiClient.getRetentionStatus(),
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });

  // Permission mode (tool_approvals): edited as a draft, normalized on save.
  const approvalsDraft = toolApprovalsDraft(formData.tool_approvals ?? agent?.tool_approvals);
  const approvalsError = toolApprovalsError(approvalsDraft);
  const setApprovals = (next: ToolApprovals) => setFormData((prev) => ({ ...prev, tool_approvals: next }));

  const chooseRetention = (mode: RetentionMode, text: string) => {
    setRetentionChoice(mode);
    setRetentionText(text);
    setRetentionTouched(true);
    const days = retentionDaysFor(mode, text);
    if (days !== undefined) setFormData((prev) => ({ ...prev, retention_days: days }));
  };

  const updateMutation = useMutation({
    mutationFn: (data: AgentUpdate) => apiClient.updateAgent(namespace!, name!, data),
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['agent', namespace, name] });
      queryClient.invalidateQueries({ queryKey: ['agents'] });
      if (data.namespace !== namespace || data.name !== name) {
        // Name or namespace changed, navigate to new URL
        navigate(`/agents/${data.namespace}/${data.name}`);
      }
    },
  });

  const deleteMutation = useMutation({
    mutationFn: () => apiClient.deleteAgent(namespace!, name!),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['agents'] });
      navigate('/agents');
    },
  });

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (retentionInvalid || approvalsError) return;
    // Enter can submit before an MCP pattern field blurs: fold any typed
    // drafts into the submitted bindings so nothing the user typed is lost.
    let submitted = formData;
    if (Object.keys(mcpPatternDrafts).length > 0) {
      const enabled: any[] = formData.enabled_mcp_servers || agent?.enabled_mcp_servers || [];
      let merged = enabled;
      for (const [server, draft] of Object.entries(mcpPatternDrafts)) {
        merged = withMcpPatterns(merged, server, draft.split(',').map((t: string) => t.trim()).filter(Boolean));
      }
      submitted = { ...formData, enabled_mcp_servers: merged };
    }
    // Normalized, or left out (undefined is not serialized) when there is
    // nothing to say: an agent without a setting saves without one.
    submitted = { ...submitted, tool_approvals: toolApprovalsPayload(approvalsDraft, agent?.tool_approvals) };
    updateMutation.mutate(submitted);
  };

  const owner = packageOf(agent);

  // What an adaptation (overlay) of a package's agent can add: what exists.
  const refsOf = (items: any[] | undefined) =>
    (items ?? []).filter((x: any) => x?.namespace && x?.name).map((x: any) => `${x.namespace}/${x.name}`);
  const adaptSuggestions: Record<string, string[]> = {
    enabled_functions: refsOf(functions as any[]),
    enabled_connectors: refsOf(connectors as any[]),
    enabled_queries: refsOf(queries as any[]),
    enabled_skills: refsOf(skills as any[]),
    enabled_pipelines: refsOf(pipelines as any[]),
    enabled_agents: refsOf(agents as any[]).filter((r) => r !== `${namespace}/${name}`),
    enabled_mcp_servers: refsOf(mcpServers as any[]),
    enabled_stores: refsOf(stores as any[]),
    enabled_collections: refsOf(collections as any[]),
    enabled_components: refsOf(components as any[]),
  };
  const adaptConnectorOperations: Record<string, string[]> = Object.fromEntries(
    ((connectors as any[]) ?? []).map((c: any) => [`${c.namespace}/${c.name}`, (c.operations ?? []).map((o: any) => o.name)]),
  );
  const adaptProviders = ((llmProviders as any[]) ?? []).filter((p: any) => p.is_active).map((p: any) => p.name as string);

  const handleDelete = () => {
    if (confirm('Are you sure you want to delete this assistant? This action cannot be undone.')) {
      deleteMutation.mutate();
    }
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-96">
        <Loader2 className="w-8 h-8 animate-spin text-primary-600" />
      </div>
    );
  }

  if (!agent) {
    return (
      <div className="text-center py-12">
        <h2 className="text-xl font-semibold text-gray-100">Agent not found</h2>
        <Link to="/agents" className="text-primary-600 hover:text-primary-400 mt-2 inline-block">
          Back to agents
        </Link>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center">
          <Link to="/agents" className="mr-4 text-gray-400 hover:text-gray-100">
            <ArrowLeft className="w-5 h-5" />
          </Link>
          <div>
            <h1 className="text-3xl font-bold text-gray-100">{agent.name}</h1>
            <p className="text-gray-400 mt-1">Configure your AI agent</p>
          </div>
        </div>
        <button
          onClick={handleDelete}
          disabled={deleteMutation.isPending || !!owner}
          title={owner ? packageOwnedHint(owner) : undefined}
          className="btn btn-danger flex items-center"
        >
          <Trash2 className="w-4 h-4 mr-2" />
          Delete
        </button>
      </div>

      <PackageOwnership row={agent} kind="agents" resourceKey={`${agent.namespace}/${agent.name}`} label="agent" adaptable />

      {owner && (
        <AgentAdaptation
          agent={agent}
          suggestions={adaptSuggestions}
          connectorOperations={adaptConnectorOperations}
          providers={adaptProviders}
        />
      )}

      {agent && (
        <ApiUsage
          curl={[
            {
              label: 'Invoke (simple request/response)',
              language: 'bash',
              code: `curl -X POST ${API_BASE_URL}/agents/${agent.namespace}/${agent.name}/invoke \\
  -H "Authorization: Bearer $TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{"message": "Hello"${agent.input_schema && Object.keys(agent.input_schema.properties || {}).length > 0
    ? `, "input": {${Object.keys(agent.input_schema.properties || {}).map(k => `"${k}": "..."`).join(', ')}}`
    : ''}}'

# With session key (conversation continuity):
curl -X POST ${API_BASE_URL}/agents/${agent.namespace}/${agent.name}/invoke \\
  -H "Authorization: Bearer $TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{"message": "Hello", "session_key": "slack:U09ABC123"}'`,
            },
            {
              label: 'Create a chat',
              language: 'bash',
              code: `curl -X POST ${API_BASE_URL}/agents/${agent.namespace}/${agent.name}/chats \\
  -H "Authorization: Bearer $TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '${agent.input_schema && Object.keys(agent.input_schema.properties || {}).length > 0
    ? `{"title": "My chat", "input": {${Object.keys(agent.input_schema.properties || {}).map(k => `"${k}": "..."`).join(', ')}}}`
    : '{"title": "My chat"}'}'`,
            },
            {
              label: 'Send a message (streaming)',
              language: 'bash',
              code: `curl -N -X POST ${API_BASE_URL}/chats/{chat_id}/messages/stream \\
  -H "Authorization: Bearer $TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{"content": "Hello"}'`,
            },
          ]}
          sdk={[
            {
              label: 'Create a chat and send messages',
              language: 'python',
              code: `from sinas import SinasClient

client = SinasClient(base_url="${API_BASE_URL}", api_key="sk-...")

# Simple invoke (one request, one response)
result = client.chats.invoke("${agent.namespace}", "${agent.name}",
    message="Hello"${
  agent.input_schema && Object.keys(agent.input_schema.properties || {}).length > 0
    ? `,\n    input={${Object.keys(agent.input_schema.properties || {}).map(k => `"${k}": "..."`).join(', ')}}`
    : ''})
print(result["reply"])

# With session key (maintains conversation across calls)
result = client.chats.invoke("${agent.namespace}", "${agent.name}",
    message="What was my last question?",
    session_key="slack:U09ABC123")

# Streaming (for longer interactions)
chat = client.chats.create("${agent.namespace}", "${agent.name}")
import json
for chunk in client.chats.stream(chat["id"], "Hello"):
    data = json.loads(chunk)
    if "content" in data:
        print(data["content"], end="", flush=True)`,
            },
          ]}
        />
      )}

      {/* Form */}
      <form onSubmit={handleSubmit}>
        {/* A package's agent is read-only here (detach it to edit). */}
        <fieldset disabled={!!owner} className="space-y-6 border-0 p-0 m-0 min-w-0">
        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">Basic Information</h2>

          <div className="space-y-4">
            <div>
              <label htmlFor="namespace" className="block text-sm font-medium text-gray-300 mb-2">
                Namespace *
              </label>
              <input
                id="namespace"
                type="text"
                value={formData.namespace || agent.namespace}
                onChange={(e) => setFormData({ ...formData, namespace: e.target.value })}
                className="input"
                required
              />
              <p className="text-xs text-gray-500 mt-1">
                Namespace for organizing agents (e.g., "default", "customer-service")
              </p>
            </div>

            <div>
              <label htmlFor="name" className="block text-sm font-medium text-gray-300 mb-2">
                Name *
              </label>
              <input
                id="name"
                type="text"
                value={formData.name || agent.name}
                onChange={(e) => setFormData({ ...formData, name: e.target.value })}
                className="input"
                required
              />
            </div>

            <div>
              <label htmlFor="description" className="block text-sm font-medium text-gray-300 mb-2">
                Description
              </label>
              <input
                id="description"
                type="text"
                value={formData.description ?? agent.description ?? ''}
                onChange={(e) => setFormData({ ...formData, description: e.target.value })}
                placeholder="A helpful agent that..."
                className="input"
              />
            </div>

            {/* Icon Picker */}
            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">Icon</label>
              <div className="flex items-start gap-4">
                {/* Preview */}
                <div className="flex-shrink-0 w-[4.5rem] h-[4.5rem] rounded-lg bg-surface-2 border border-line-soft flex items-center justify-center overflow-hidden">
                  {(agent.icon_url || (formData.icon?.startsWith('url:') && formData.icon.length > 4)) ? (
                    <img
                      src={formData.icon?.startsWith('url:') ? formData.icon.slice(4) : agent.icon_url!}
                      alt=""
                      className="w-full h-full object-cover"
                      onError={(e) => { (e.target as HTMLImageElement).style.display = 'none'; }}
                    />
                  ) : (
                    <Bot className="w-8 h-8 text-gray-500" />
                  )}
                </div>

                <div className="flex-1 space-y-2">
                  {/* Mode toggle */}
                  <div className="flex gap-2">
                    <button
                      type="button"
                      onClick={() => setIconMode('collection')}
                      className={`px-3 py-1 text-xs rounded ${iconMode === 'collection' ? 'bg-primary-600 text-white' : 'bg-surface-2 text-gray-400'}`}
                    >
                      From Collection
                    </button>
                    <button
                      type="button"
                      onClick={() => setIconMode('url')}
                      className={`px-3 py-1 text-xs rounded ${iconMode === 'url' ? 'bg-primary-600 text-white' : 'bg-surface-2 text-gray-400'}`}
                    >
                      External URL
                    </button>
                  </div>

                  {iconMode === 'url' ? (
                    <input
                      type="url"
                      value={formData.icon?.startsWith('url:') ? formData.icon.slice(4) : ''}
                      onChange={(e) => setFormData({ ...formData, icon: e.target.value ? `url:${e.target.value}` : undefined })}
                      placeholder="https://example.com/icon.png"
                      className="input text-sm"
                    />
                  ) : (
                    <div className="space-y-2">
                      <div className="flex gap-2">
                        <select
                          value={iconCollectionNs && iconCollectionName ? `${iconCollectionNs}/${iconCollectionName}` : ''}
                          onChange={async (e) => {
                            const val = e.target.value;
                            if (!val) {
                              setIconCollectionNs('');
                              setIconCollectionName('');
                              setIconCollectionFiles([]);
                              return;
                            }
                            const [ns, cn] = val.split('/');
                            setIconCollectionNs(ns);
                            setIconCollectionName(cn);
                            try {
                              const files = await apiClient.listFiles(ns, cn);
                              setIconCollectionFiles(files.filter((f: any) => f.content_type?.startsWith('image/')));
                            } catch {
                              setIconCollectionFiles([]);
                            }
                          }}
                          className="input text-sm flex-1"
                        >
                          <option value="">Select collection...</option>
                          {collections?.map((c: any) => (
                            <option key={c.id} value={`${c.namespace}/${c.name}`}>
                              {c.namespace}/{c.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      {iconCollectionFiles.length > 0 && (
                        <div className="grid grid-cols-6 gap-2 max-h-32 overflow-y-auto">
                          {iconCollectionFiles.map((f: any) => {
                            const ref = `collection:${iconCollectionNs}/${iconCollectionName}/${f.name}`;
                            const isSelected = formData.icon === ref;
                            return (
                              <button
                                key={f.id}
                                type="button"
                                onClick={() => setFormData({ ...formData, icon: ref })}
                                className={`w-12 h-12 rounded border-2 overflow-hidden ${isSelected ? 'border-primary-500' : 'border-transparent hover:border-gray-500'}`}
                                title={f.name}
                              >
                                <img
                                  src={`${window.location.hostname === 'localhost' ? 'http://localhost:8000' : ''}/files/public/${iconCollectionNs}/${iconCollectionName}/${f.name}`}
                                  alt={f.name}
                                  className="w-full h-full object-cover"
                                  onError={(e) => { (e.target as HTMLImageElement).src = ''; }}
                                />
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Current value display + remove */}
                  {formData.icon && (
                    <div className="flex items-center gap-2">
                      <span className="text-xs text-gray-500 truncate">{formData.icon}</span>
                      <button
                        type="button"
                        onClick={() => setFormData({ ...formData, icon: '' })}
                        className="text-xs text-red-400 hover:text-red-300"
                      >
                        Remove
                      </button>
                    </div>
                  )}
                </div>
              </div>
            </div>

            <div>
              <label htmlFor="system_prompt" className="block text-sm font-medium text-gray-300 mb-2">
                System Prompt
              </label>
              <textarea
                id="system_prompt"
                value={formData.system_prompt ?? agent.system_prompt ?? ''}
                onChange={(e) => setFormData({ ...formData, system_prompt: e.target.value })}
                placeholder="You are a helpful agent that..."
                rows={8}
                className="input resize-none font-mono text-sm"
              />
              <p className="text-xs text-gray-500 mt-1">
                This prompt defines the agent's behavior and personality. Supports Jinja2 templates.
              </p>
            </div>

            <div className="flex items-center gap-6">
              <div className="flex items-center">
                <input
                  id="is_active"
                  type="checkbox"
                  checked={formData.is_active ?? agent.is_active}
                  onChange={(e) => setFormData({ ...formData, is_active: e.target.checked })}
                  className="w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                />
                <label htmlFor="is_active" className="ml-2 text-sm text-gray-300">
                  Active
                </label>
              </div>
              <div className="flex items-center">
                <input
                  id="is_default"
                  type="checkbox"
                  checked={formData.is_default ?? agent.is_default}
                  onChange={(e) => setFormData({ ...formData, is_default: e.target.checked })}
                  className="w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                />
                <label htmlFor="is_default" className="ml-2 text-sm text-gray-300">
                  Default agent
                </label>
              </div>
              <div className="flex items-center">
                <input
                  id="default_keep_alive"
                  type="checkbox"
                  checked={formData.default_keep_alive ?? agent.default_keep_alive}
                  onChange={(e) => setFormData({ ...formData, default_keep_alive: e.target.checked })}
                  className="w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                />
                <label htmlFor="default_keep_alive" className="ml-2 text-sm text-gray-300">
                  Keep alive (survives disconnect)
                </label>
              </div>
            </div>
            <div>
              <label htmlFor="default_job_timeout" className="block text-sm font-medium text-gray-300 mb-2">
                Default Job Timeout (seconds)
              </label>
              <input
                id="default_job_timeout"
                type="number"
                min="1"
                placeholder="600 (default)"
                value={formData.default_job_timeout ?? agent.default_job_timeout ?? ''}
                onChange={(e) => setFormData({ ...formData, default_job_timeout: e.target.value ? parseInt(e.target.value) : undefined })}
                className="input w-48"
              />
            </div>
            <div>
              <label htmlFor="retention_mode" className="block text-sm font-medium text-gray-300 mb-2">
                Chat Retention
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <select
                  id="retention_mode"
                  value={retentionChoice}
                  onChange={(e) => chooseRetention(e.target.value as RetentionMode, retentionText)}
                  className="input max-w-72"
                >
                  <option value="default">
                    {defaultOptionLabel(retentionStatus?.policy.default_days, !!retentionStatus)}
                  </option>
                  <option value="never">Keep forever</option>
                  <option value="days">Delete after a number of days</option>
                </select>
                {retentionChoice === 'days' && (
                  <>
                    <input
                      id="retention_days"
                      type="number"
                      min={1}
                      max={MAX_RETENTION_DAYS}
                      placeholder="90"
                      aria-label="Retention in days"
                      aria-invalid={retentionInvalid}
                      value={retentionText}
                      onChange={(e) => chooseRetention('days', e.target.value)}
                      className="input max-w-28"
                    />
                    <span className="text-sm text-gray-400">days after the last activity</span>
                  </>
                )}
              </div>
              {retentionError && <p className="text-xs text-red-400 mt-1">{retentionError}</p>}
              <p className="text-xs text-gray-500 mt-1">
                How long chats with this agent are kept after their last activity before they are archived and
                deleted. Changing it takes the chat retention admin permission.
                {retentionStatus && !retentionStatus.policy.enabled &&
                  ' Chat retention is switched off on this deployment, so nothing is deleted yet.'}
              </p>
            </div>
          </div>
        </div>

        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">LLM Configuration</h2>

          <div className="space-y-4">
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label htmlFor="llm_provider_id" className="block text-sm font-medium text-gray-300 mb-2">
                  LLM Provider
                </label>
                <select
                  id="llm_provider_id"
                  value={'llm_provider_id' in formData ? (formData.llm_provider_id ?? '') : (agent.llm_provider_id ?? '')}
                  onChange={(e) => {
                    const providerId = e.target.value || undefined;
                    setFormData({
                      ...formData,
                      llm_provider_id: providerId,
                    });
                  }}
                  className="input"
                >
                  <option value="">No provider (use default)</option>
                  {llmProviders?.map((provider) => (
                    <option key={provider.id} value={provider.id}>
                      {provider.name} ({provider.provider_type}){!provider.is_active ? ' - INACTIVE' : ''}
                    </option>
                  ))}
                </select>
                <p className="text-xs text-gray-500 mt-1">
                  Select a configured LLM provider
                </p>
              </div>

              <div>
                <label htmlFor="model" className="block text-sm font-medium text-gray-300 mb-2">
                  Model
                </label>
                <input
                  id="model"
                  type="text"
                  value={formData.model ?? agent.model ?? ''}
                  onChange={(e) => setFormData({ ...formData, model: e.target.value })}
                  placeholder="gpt-4o, claude-3-opus, etc."
                  className="input"
                />
                <p className="text-xs text-gray-500 mt-1">
                  Enter the model name to use with the selected provider
                </p>
              </div>
            </div>

            <div>
              <label htmlFor="temperature" className="block text-sm font-medium text-gray-300 mb-2">
                Temperature ({formData.temperature ?? agent.temperature})
              </label>
              <input
                id="temperature"
                type="range"
                min="0"
                max="2"
                step="0.1"
                value={formData.temperature ?? agent.temperature}
                onChange={(e) => setFormData({ ...formData, temperature: parseFloat(e.target.value) })}
                className="w-full"
              />
              <div className="flex justify-between text-xs text-gray-500 mt-1">
                <span>Precise (0)</span>
                <span>Balanced (1)</span>
                <span>Creative (2)</span>
              </div>
            </div>

            <div>
              <label htmlFor="max_tokens" className="block text-sm font-medium text-gray-300 mb-2">
                Max Tokens (optional)
              </label>
              <input
                id="max_tokens"
                type="number"
                min="1"
                max="200000"
                value={formData.max_tokens ?? agent.max_tokens ?? ''}
                onChange={(e) => setFormData({ ...formData, max_tokens: e.target.value ? parseInt(e.target.value) : undefined })}
                placeholder="Leave empty for provider default"
                className="input"
              />
              <p className="text-xs text-gray-500 mt-1">
                Maximum number of tokens to generate in the response
              </p>
            </div>

            {(cachingApplies || overrides.prompt_caching !== undefined) && (
            <div>
              <label htmlFor="prompt_caching" className="block text-sm font-medium text-gray-300 mb-2">
                Prompt Caching
              </label>
              <select
                id="prompt_caching"
                className="input"
                value={
                  (formData.provider_overrides ?? agent.provider_overrides ?? {}).prompt_caching === undefined
                    ? 'inherit'
                    : String((formData.provider_overrides ?? agent.provider_overrides ?? {}).prompt_caching)
                }
                onChange={(e) => {
                  const current = { ...(formData.provider_overrides ?? agent.provider_overrides ?? {}) };
                  if (e.target.value === 'inherit') delete current.prompt_caching;
                  else current.prompt_caching = e.target.value === 'true';
                  setFormData({ ...formData, provider_overrides: current });
                }}
              >
                <option value="inherit">Inherit from provider</option>
                <option value="true">Enabled</option>
                <option value="false">Disabled</option>
              </select>
              <p className="text-xs text-gray-500 mt-1">
                {cachingApplies ? (
                  <>
                    Anthropic only: override the provider's prompt-caching setting
                    for this agent. Caching pays off for agents with large, reused
                    system prompts; one-shot agents may be cheaper without it.
                  </>
                ) : (
                  <>
                    Only Anthropic providers use this setting, so{' '}
                    {effectiveProvider?.name} ignores it: set it back to Inherit.
                    OpenAI and Gemini cache prompts on their own.
                  </>
                )}
              </p>
            </div>
            )}

            <div>
              <label htmlFor="effort" className="block text-sm font-medium text-gray-300 mb-2">
                Effort
              </label>
              <select
                id="effort"
                className="input"
                value={(formData.provider_overrides ?? agent.provider_overrides ?? {}).effort ?? 'inherit'}
                onChange={(e) => {
                  const current = { ...(formData.provider_overrides ?? agent.provider_overrides ?? {}) };
                  if (e.target.value === 'inherit') delete current.effort;
                  else current.effort = e.target.value as EffortLevel;
                  setFormData({ ...formData, provider_overrides: current });
                }}
              >
                <option value="inherit">Model default</option>
                <option value="none">None</option>
                <option value="minimal">Minimal</option>
                <option value="low">Low</option>
                <option value="medium">Medium</option>
                <option value="high">High</option>
                <option value="xhigh">Extra high</option>
                <option value="max">Max</option>
              </select>
              <p className="text-xs text-gray-500 mt-1">
                How much the model thinks and spends, on every provider: thinking
                models think by default, often for most of their token budget. Low
                suits routing, extraction and simple tool calls. Which levels a model
                takes is up to its API, which refuses the others: None and Minimal
                are OpenAI and Gemini levels, Extra high and Max Anthropic ones, and
                Claude Haiku 4.5 and Sonnet 4.5 take none.
              </p>
            </div>
          </div>
        </div>

        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">Input/Output Schemas</h2>
          <p className="text-sm text-gray-400 mb-4">
            Define JSON schemas for input variables and expected output structure
          </p>

          <div className="space-y-6">
            <div className="grid grid-cols-2 gap-6">
              <JSONSchemaEditor
                label="Input Schema"
                description="Input variables for system prompt templates (e.g., {{variable_name}})"
                value={formData.input_schema ?? agent.input_schema ?? {}}
                onChange={(schema) => setFormData({ ...formData, input_schema: schema })}
              />
              <JSONSchemaEditor
                label="Output Schema"
                description="Expected response structure (empty = no enforcement)"
                value={formData.output_schema ?? agent.output_schema ?? {}}
                onChange={(schema) => setFormData({ ...formData, output_schema: schema })}
              />
            </div>

            <div>
              <label htmlFor="initial_messages" className="block text-sm font-medium text-gray-300 mb-2">
                Initial Messages (JSON)
              </label>
              <textarea
                id="initial_messages"
                value={JSON.stringify(formData.initial_messages ?? agent.initial_messages ?? [], null, 2)}
                onChange={(e) => {
                  try {
                    const parsed = JSON.parse(e.target.value);
                    setFormData({ ...formData, initial_messages: parsed });
                  } catch {
                    // Invalid JSON, don't update
                  }
                }}
                placeholder='[{"role": "user", "content": "Example"}, {"role": "agent", "content": "Response"}]'
                rows={6}
                className="input resize-none font-mono text-xs"
              />
              <p className="text-xs text-gray-500 mt-1">
                Few-shot learning: initial message history for context
              </p>
            </div>
          </div>
        </div>

        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">Tools & Access</h2>

          {/* Tabs */}
          <div className="flex border-b border-line-soft mb-4">
            <button
              type="button"
              onClick={() => setToolsTab('assistants')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'assistants'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Other Agents
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('skills')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'skills'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Skills
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('functions')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'functions'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Functions
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('queries')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'queries'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Queries
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('states')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'states'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              States
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('collections')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'collections'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Collections
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('components')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'components'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Components
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('connectors')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'connectors'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Connectors
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('mcp')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'mcp'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              MCP
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('pipelines')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'pipelines'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Pipelines
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('hooks')}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                toolsTab === 'hooks'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
            >
              Hooks
            </button>
            <div className="mx-1 w-px bg-hover-strong self-stretch" />
            <button
              type="button"
              onClick={() => setToolsTab('status')}
              className={`px-4 py-2 text-sm font-medium transition-colors flex items-center gap-1.5 ${
                toolsTab === 'status'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
              title="Status templates shown during tool execution"
            >
              <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-2 2 2 2 0 01-2-2v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83 0 2 2 0 010-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 01-2-2 2 2 0 012-2h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 010-2.83 2 2 0 012.83 0l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 012-2 2 2 0 012 2v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 0 2 2 0 010 2.83l-.06.06A1.65 1.65 0 0019.4 9a1.65 1.65 0 001.51 1H21a2 2 0 012 2 2 2 0 01-2 2h-.09a1.65 1.65 0 00-1.51 1z" />
              </svg>
              Status
            </button>
            <button
              type="button"
              onClick={() => setToolsTab('platform')}
              className={`px-4 py-2 text-sm font-medium transition-colors flex items-center gap-1.5 ${
                toolsTab === 'platform'
                  ? 'text-primary-600 border-b-2 border-primary-600'
                  : 'text-gray-400 hover:text-gray-100'
              }`}
              title="Sinas platform capabilities"
            >
              <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <rect x="2" y="3" width="20" height="14" rx="2" ry="2" /><line x1="8" y1="21" x2="16" y2="21" /><line x1="12" y1="17" x2="12" y2="21" />
              </svg>
              Platform
            </button>
          </div>

          {/* Tab Content */}
          <div className="space-y-4">
            {/* Other Agents Tab */}
            {toolsTab === 'assistants' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Select agents or add wildcard patterns (<code className="text-xs bg-surface-1 px-1 rounded">namespace/*</code>, <code className="text-xs bg-surface-1 px-1 rounded">*/*</code>)
                </p>
                {/* Tags for selected agents/patterns */}
                {(() => {
                  const current = formData.enabled_agents || agent.enabled_agents || [];
                  return current.length > 0 ? (
                    <div className="flex flex-wrap gap-1.5 mb-2">
                      {current.map((entry: string) => {
                        const isWildcard = entry.includes('*');
                        return (
                          <span
                            key={entry}
                            className={`inline-flex items-center gap-1 px-2 py-0.5 text-xs rounded-full border ${
                              isWildcard
                                ? 'bg-amber-900/20 text-amber-400 border-amber-800/30'
                                : 'bg-primary-900/20 text-primary-400 border-primary-800/30'
                            }`}
                          >
                            {isWildcard && <span className="font-mono">*</span>}
                            {!isWildcard && <Bot className="w-3 h-3" />}
                            {entry}
                            <button
                              type="button"
                              onClick={() => {
                                const updated = current.filter((p: string) => p !== entry);
                                setFormData({ ...formData, enabled_agents: updated });
                              }}
                              className="ml-0.5 hover:opacity-70"
                            >
                              &times;
                            </button>
                          </span>
                        );
                      })}
                    </div>
                  ) : null;
                })()}
                {/* Combobox input with dropdown suggestions */}
                <div className="relative">
                  <input
                    type="text"
                    placeholder="Type to search agents or enter a pattern..."
                    className="w-full px-3 py-1.5 text-sm border border-line rounded-lg focus:ring-primary-500 focus:border-primary-500"
                    onChange={(e) => {
                      const input = e.target as HTMLInputElement;
                      input.dataset.filter = input.value;
                      // Force re-render of dropdown by toggling a data attribute
                      input.dispatchEvent(new Event('input', { bubbles: true }));
                    }}
                    onFocus={(e) => {
                      (e.target as HTMLInputElement).dataset.open = 'true';
                      // Trigger re-render
                      setFormData({ ...formData });
                    }}
                    onBlur={(e) => {
                      // Delay to allow click on dropdown items
                      setTimeout(() => {
                        (e.target as HTMLInputElement).dataset.open = 'false';
                        setFormData({ ...formData });
                      }, 200);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        const value = (e.target as HTMLInputElement).value.trim();
                        if (value) {
                          const current = formData.enabled_agents || agent.enabled_agents || [];
                          if (!current.includes(value)) {
                            setFormData({ ...formData, enabled_agents: [...current, value] });
                          }
                          (e.target as HTMLInputElement).value = '';
                          (e.target as HTMLInputElement).dataset.filter = '';
                        }
                      }
                    }}
                    id="agent-combobox"
                  />
                  {(() => {
                    const input = document.getElementById('agent-combobox') as HTMLInputElement | null;
                    const isOpen = input?.dataset.open === 'true';
                    const filter = (input?.dataset.filter || input?.value || '').toLowerCase();
                    if (!isOpen) return null;

                    const current = formData.enabled_agents || agent.enabled_agents || [];
                    const otherAgents = (agents || []).filter((a: any) => a.id !== agent.id);

                    // Build suggestion list: wildcard patterns + specific agents
                    const wildcardSuggestions = [
                      { value: '*/*', label: 'All agents', description: 'Access every active agent' },
                      ...Array.from(new Set(otherAgents.map((a: any) => a.namespace))).map((ns) => ({
                        value: `${ns}/*`,
                        label: `${ns}/*`,
                        description: `All agents in ${ns} namespace`,
                      })),
                    ];

                    const agentSuggestions = otherAgents.map((a: any) => ({
                      value: `${a.namespace}/${a.name}`,
                      label: `${a.namespace}/${a.name}`,
                      description: a.description || '',
                    }));

                    const allSuggestions = [...wildcardSuggestions, ...agentSuggestions]
                      .filter((s) => !current.includes(s.value))
                      .filter((s) => !filter || s.value.toLowerCase().includes(filter) || s.label.toLowerCase().includes(filter));

                    if (allSuggestions.length === 0) return null;

                    return (
                      <div className="absolute z-10 w-full mt-1 bg-surface-1 border border-line-soft rounded-lg max-h-48 overflow-y-auto">
                        {allSuggestions.map((suggestion) => (
                          <button
                            key={suggestion.value}
                            type="button"
                            className="w-full text-left px-3 py-2 hover:bg-hover flex items-center gap-2 text-sm"
                            onMouseDown={(e) => {
                              e.preventDefault();
                              const updated = [...current, suggestion.value];
                              setFormData({ ...formData, enabled_agents: updated });
                              if (input) {
                                input.value = '';
                                input.dataset.filter = '';
                              }
                            }}
                          >
                            {suggestion.value.includes('*') ? (
                              <span className="w-4 h-4 text-amber-500 font-mono text-xs font-bold flex items-center justify-center">*</span>
                            ) : (
                              <Bot className="w-4 h-4 text-primary-600 flex-shrink-0" />
                            )}
                            <div className="flex-1 min-w-0">
                              <div className="font-medium text-gray-100 truncate">{suggestion.label}</div>
                              {suggestion.description && (
                                <div className="text-xs text-gray-500 truncate">{suggestion.description}</div>
                              )}
                            </div>
                          </button>
                        ))}
                      </div>
                    );
                  })()}
                </div>
              </div>
            )}

            {/* Skills Tab */}
            {toolsTab === 'skills' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable skills that this agent can retrieve for instructions. Mark as "Preload" to inject into system prompt instead of exposing as tool.
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_skills || agent.enabled_skills || []) as any[]}
                  refKey="skill"
                  noun="skills"
                  makeEntry={(ref: string) => ({ skill: ref, preload: false })}
                  settings={(e: any, change: (next: any) => void) => (
                    <label className="flex items-center gap-2 text-xs text-gray-400">
                      <input type="checkbox" checked={!!e.preload} onChange={(ev) => change({ ...e, preload: ev.target.checked })} />
                      Preload into the system prompt (instead of a tool)
                    </label>
                  )}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_skills: updated as any })}
                />
                {skills && skills.length > 0 ? (
                  <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-96 overflow-y-auto">
                    {skills.map((skill: any) => {
                      const skillIdentifier = `${skill.namespace}/${skill.name}`;
                      const current = formData.enabled_skills || agent.enabled_skills || [];
                      const skillConfig = current.find((s: any) => s.skill === skillIdentifier);
                      const isEnabled = !!skillConfig;
                      const isPreloaded = skillConfig?.preload || false;

                      return (
                        <div
                          key={skill.id}
                          className="flex items-start p-2 hover:bg-hover rounded"
                        >
                          <input
                            type="checkbox"
                            checked={isEnabled}
                            onChange={(e) => {
                              const current = formData.enabled_skills || agent.enabled_skills || [];
                              const updated = e.target.checked
                                ? [...current, { skill: skillIdentifier, preload: false }]
                                : current.filter((s: any) => s.skill !== skillIdentifier);
                              setFormData({ ...formData, enabled_skills: updated });
                            }}
                            className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                          />
                          <div className="ml-3 flex-1">
                            <div className="flex items-center gap-2">
                              <span className="text-sm font-medium text-gray-100 font-mono">
                                {skillIdentifier}
                              </span>
                              {!skill.is_active && (
                                <span className="px-2 py-0.5 bg-surface-1 text-gray-400 text-xs font-medium rounded">
                                  Inactive
                                </span>
                              )}
                            </div>
                            {skill.description && (
                              <p className="text-xs text-gray-500 mt-0.5">{skill.description}</p>
                            )}
                            {isEnabled && (
                              <label className="flex items-center mt-2 cursor-pointer">
                                <input
                                  type="checkbox"
                                  checked={isPreloaded}
                                  onChange={(e) => {
                                    const current = formData.enabled_skills || agent.enabled_skills || [];
                                    const updated = current.map((s: any) =>
                                      s.skill === skillIdentifier
                                        ? { ...s, preload: e.target.checked }
                                        : s
                                    );
                                    setFormData({ ...formData, enabled_skills: updated });
                                  }}
                                  className="w-3 h-3 text-primary-600 border-line rounded focus:ring-primary-500"
                                />
                                <span className="ml-2 text-xs text-gray-400">
                                  Preload (inject into system prompt)
                                </span>
                              </label>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No skills available. Create skills to use them with agents.</p>
                  </div>
                )}
              </div>
            )}

            {/* Functions Tab */}
            {toolsTab === 'functions' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Select which functions this agent can call and configure default parameters
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_functions || agent.enabled_functions || []) as any[]}
                  noun="functions"
                  makeEntry={(ref: string) => ref}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_functions: updated as any })}
                />
                {functions && functions.length > 0 ? (
                  <div className="space-y-3 border border-line-soft rounded-lg p-3 max-h-[600px] overflow-y-auto">
                    {functions.map((func: any) => {
                      const funcIdentifier = `${func.namespace}/${func.name}`;
                      const isEnabled = (formData.enabled_functions || agent.enabled_functions || []).includes(funcIdentifier);
                      const isExpanded = expandedFunctionParams.has(funcIdentifier);
                      const inputSchema = func.input_schema || {};
                      const properties = inputSchema.properties || {};
                      const hasParameters = Object.keys(properties).length > 0;

                      return (
                        <div
                          key={func.id}
                          className="border border-line-soft rounded-lg p-3"
                        >
                          <div className="flex items-start gap-3">
                            <input
                              type="checkbox"
                              checked={isEnabled}
                              onChange={(e) => {
                                const currentFunctions = formData.enabled_functions || agent.enabled_functions || [];
                                const newFunctions = e.target.checked
                                  ? [...currentFunctions, funcIdentifier]
                                  : currentFunctions.filter((id: string) => id !== funcIdentifier);
                                setFormData({ ...formData, enabled_functions: newFunctions });
                              }}
                              className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                            />
                            <div className="flex-1">
                              <div className="flex items-center gap-2">
                                <span className="text-sm font-medium text-gray-100 font-mono">
                                  {funcIdentifier}
                                </span>
                                {!func.is_active && (
                                  <span className="px-2 py-0.5 bg-surface-1 text-gray-400 text-xs font-medium rounded">
                                    Inactive
                                  </span>
                                )}
                              </div>
                              {func.description && (
                                <p className="text-xs text-gray-400 mt-0.5">{func.description}</p>
                              )}

                              {/* Configure Parameters Button */}
                              {isEnabled && hasParameters && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    const newExpanded = new Set(expandedFunctionParams);
                                    if (isExpanded) {
                                      newExpanded.delete(funcIdentifier);
                                    } else {
                                      newExpanded.add(funcIdentifier);
                                    }
                                    setExpandedFunctionParams(newExpanded);
                                  }}
                                  className="mt-2 text-xs text-primary-600 hover:text-primary-400 font-medium"
                                >
                                  {isExpanded ? '▼ Hide' : '▶'} Configure Default Parameters
                                </button>
                              )}

                              {/* Parameter Configuration */}
                              {isEnabled && isExpanded && hasParameters && (
                                <div className="mt-3 space-y-3 pl-4 border-l-2 border-primary-800/30">
                                  <div className="text-xs text-gray-500 italic space-y-1 mb-2">
                                    <p>Tip: Use Jinja2 templates like {'{{'} variable_name {'}}'}  to reference agent input variables</p>
                                    <p>Locked parameters are hidden from the LLM and cannot be overridden (useful for API keys, sender emails, etc.)</p>
                                    <p>Unlocked parameters are shown to the LLM as defaults and can be overridden</p>
                                  </div>
                                  {Object.entries(properties).map(([paramName, paramDef]: [string, any]) => {
                                    const currentParams = formData.function_parameters || agent.function_parameters || {};
                                    const funcParams = currentParams[funcIdentifier] || {};
                                    const paramConfig = funcParams[paramName];

                                    // Support both legacy format (string) and new format ({value, locked})
                                    const isNewFormat = paramConfig && typeof paramConfig === 'object' && 'value' in paramConfig;
                                    const paramValue = isNewFormat ? paramConfig.value : (paramConfig || '');
                                    const isLocked = isNewFormat ? (paramConfig.locked ?? false) : false;

                                    return (
                                      <div key={paramName} className="space-y-1">
                                        <label className="block text-xs font-medium text-gray-300">
                                          {paramName}
                                          {paramDef.type && (
                                            <span className="ml-1 text-gray-500">({paramDef.type})</span>
                                          )}
                                        </label>
                                        <input
                                          type="text"
                                          value={paramValue}
                                          onChange={(e) => {
                                            const newFunctionParams = { ...formData.function_parameters || agent.function_parameters || {} };
                                            if (!newFunctionParams[funcIdentifier]) {
                                              newFunctionParams[funcIdentifier] = {};
                                            }
                                            if (e.target.value) {
                                              // Preserve locked status if using new format
                                              newFunctionParams[funcIdentifier][paramName] = {
                                                value: e.target.value,
                                                locked: isLocked
                                              };
                                            } else {
                                              delete newFunctionParams[funcIdentifier][paramName];
                                              if (Object.keys(newFunctionParams[funcIdentifier]).length === 0) {
                                                delete newFunctionParams[funcIdentifier];
                                              }
                                            }
                                            setFormData({ ...formData, function_parameters: newFunctionParams });
                                          }}
                                          placeholder={paramDef.description || `Default value for ${paramName}`}
                                          className="input text-xs font-mono"
                                        />
                                        <label className="flex items-center gap-2 cursor-pointer">
                                          <input
                                            type="checkbox"
                                            checked={isLocked}
                                            onChange={(e) => {
                                              const newFunctionParams = { ...formData.function_parameters || agent.function_parameters || {} };
                                              if (!newFunctionParams[funcIdentifier]) {
                                                newFunctionParams[funcIdentifier] = {};
                                              }
                                              if (paramValue || e.target.checked) {
                                                newFunctionParams[funcIdentifier][paramName] = {
                                                  value: paramValue,
                                                  locked: e.target.checked
                                                };
                                              } else {
                                                delete newFunctionParams[funcIdentifier][paramName];
                                                if (Object.keys(newFunctionParams[funcIdentifier]).length === 0) {
                                                  delete newFunctionParams[funcIdentifier];
                                                }
                                              }
                                              setFormData({ ...formData, function_parameters: newFunctionParams });
                                            }}
                                            className="rounded border-line text-primary-600 focus:ring-primary-500"
                                          />
                                          <span className="text-xs text-gray-400">
                                            Locked
                                          </span>
                                        </label>
                                        {paramDef.description && (
                                          <p className="text-xs text-gray-500 mt-0.5">{paramDef.description}</p>
                                        )}
                                      </div>
                                    );
                                  })}
                                </div>
                              )}
                            </div>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No functions available. Create functions first.</p>
                  </div>
                )}
              </div>
            )}

            {/* Stores Tab */}
            {toolsTab === 'states' && (
              <div className="space-y-4">
                <div>
                  <h3 className="text-sm font-semibold text-gray-100 mb-2">Stores</h3>
                  <p className="text-xs text-gray-500 mb-3">
                    Configure which stores this agent can access and the access level for each.
                  </p>
                  <WildcardPatterns
                    entries={(formData.enabled_stores || agent.enabled_stores || []) as any[]}
                    refKey="store"
                    noun="stores"
                    withAccess
                    makeEntry={(ref: string, access: string) => ({ store: ref, access })}
                    settings={(e: any, change: (next: any) => void) => (
                    <AccessSetting value={e.access} onChange={(access) => change({ ...e, access })} />
                  )}
                    onChange={(updated: any[]) => setFormData({ ...formData, enabled_stores: updated as any })}
                  />
                  {stores && stores.length > 0 ? (
                    <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-80 overflow-y-auto">
                      {stores.map((store: any) => {
                        const storeRef = `${store.namespace}/${store.name}`;
                        const currentStores = formData.enabled_stores || agent.enabled_stores || [];
                        const existing = currentStores.find((s: any) => s.store === storeRef);
                        const accessMode = existing?.access || 'none';
                        return (
                          <div
                            key={storeRef}
                            className="flex items-center justify-between p-2 hover:bg-hover rounded"
                          >
                            <div className="flex-1">
                              <span className="text-sm font-medium text-gray-100 font-mono">{storeRef}</span>
                              {store.description && (
                                <p className="text-xs text-gray-500 mt-0.5">{store.description}</p>
                              )}
                              <div className="flex gap-1.5 mt-1">
                                {store.strict && <span className="text-[10px] px-1.5 py-0.5 bg-yellow-900/30 text-yellow-300 rounded">strict</span>}
                                {store.encrypted && <span className="text-[10px] px-1.5 py-0.5 bg-purple-900/30 text-purple-300 rounded">encrypted</span>}
                              </div>
                            </div>
                            <div className="flex rounded-md overflow-hidden border border-line">
                              {(['none', 'readonly', 'readwrite'] as const).map((mode) => (
                                <button
                                  key={mode}
                                  type="button"
                                  onClick={() => {
                                    let updated = currentStores.filter((s: any) => s.store !== storeRef);
                                    if (mode !== 'none') {
                                      updated = [...updated, { store: storeRef, access: mode }];
                                    }
                                    setFormData({ ...formData, enabled_stores: updated });
                                  }}
                                  className={`px-2.5 py-1 text-xs font-medium transition-colors ${
                                    accessMode === mode
                                      ? 'bg-primary-600 text-white'
                                      : 'bg-surface-2 text-gray-400 hover:text-gray-200'
                                  }`}
                                >
                                  {mode === 'none' ? 'off' : mode === 'readonly' ? 'read' : 'read/write'}
                                </button>
                              ))}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  ) : (
                    <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                      <p className="text-sm text-gray-500">No stores available. Create stores first.</p>
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* Queries Tab */}
            {toolsTab === 'queries' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable SQL queries for this agent to execute against external databases
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_queries || agent.enabled_queries || []) as any[]}
                  noun="queries"
                  makeEntry={(ref: string) => ref}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_queries: updated as any })}
                />
                {queries && queries.length > 0 ? (
                  <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-64 overflow-y-auto">
                    {queries.map((query: any) => {
                      const queryRef = `${query.namespace}/${query.name}`;
                      return (
                        <label
                          key={queryRef}
                          className="flex items-start p-2 hover:bg-hover rounded cursor-pointer"
                        >
                          <input
                            type="checkbox"
                            checked={(formData.enabled_queries || agent.enabled_queries || []).includes(queryRef)}
                            onChange={(e) => {
                              const current = formData.enabled_queries || agent.enabled_queries || [];
                              const updated = e.target.checked
                                ? [...current, queryRef]
                                : current.filter((ref: string) => ref !== queryRef);
                              setFormData({ ...formData, enabled_queries: updated });
                            }}
                            className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                          />
                          <div className="ml-3 flex-1">
                            <span className="text-sm font-medium text-gray-100 font-mono">{queryRef}</span>
                            <span className={`ml-2 px-1.5 py-0.5 text-xs font-medium rounded ${
                              query.operation === 'read'
                                ? 'bg-blue-900/30 text-blue-400'
                                : 'bg-orange-900/30 text-orange-400'
                            }`}>
                              {query.operation}
                            </span>
                            {query.description && (
                              <p className="text-xs text-gray-400 mt-0.5">{query.description}</p>
                            )}
                          </div>
                        </label>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No queries available. Create queries first.</p>
                  </div>
                )}
              </div>
            )}

            {/* Pipelines Tab */}
            {/* MCP Servers Tab */}
            {toolsTab === 'mcp' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable MCP servers as tool sources. The server's tools are discovered at chat time
                  (named <code className="text-xs bg-surface-1 px-1 rounded">mcp_&lt;namespace&gt;__&lt;server&gt;__&lt;tool&gt;</code>),
                  so approval rules can gate them by name. Optionally narrow to tool name patterns.
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_mcp_servers || agent.enabled_mcp_servers || []) as any[]}
                  refKey="server"
                  noun="MCP servers"
                  makeEntry={(ref: string) => ({ server: ref, tools: [] })}
                  settings={(e: any, change: (next: any) => void) => (
                    <NameListSetting
                      label="Tool patterns on every matching server (comma-separated globs; empty = all)"
                      value={e.tools}
                      placeholder="search_*, get_*"
                      onChange={(tools) => change({ ...e, tools })}
                    />
                  )}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_mcp_servers: updated as any })}
                />
                {(() => {
                  // Bindings whose server is no longer listed (deleted, inactive, or
                  // unreadable) still have to be shown, or they can never be removed and
                  // every save is refused for them.
                  const enabledNow: any[] = formData.enabled_mcp_servers || agent.enabled_mcp_servers || [];
                  const listedRefs = new Set((mcpServers || []).filter((s: any) => s.is_active).map((s: any) => `${s.namespace}/${s.name}`));
                  const orphaned = enabledNow.filter((e: any) => !listedRefs.has(e.server) && !isWildcardRef(e.server));
                  if (orphaned.length === 0) return null;
                  return (
                    <div className="space-y-2 mb-3">
                      {orphaned.map((entry: any) => (
                        <div key={entry.server} className="border border-amber-700/40 bg-amber-900/10 rounded-lg p-3 flex items-center justify-between">
                          <div>
                            <span className="text-sm font-medium text-gray-100 font-mono">{entry.server}</span>
                            <p className="text-xs text-amber-400 mt-0.5">Server unavailable (deleted, inactive, or no access). Remove it to save this agent.</p>
                          </div>
                          <button
                            type="button"
                            className="btn btn-secondary text-xs"
                            onClick={() => setFormData({ ...formData, enabled_mcp_servers: enabledNow.filter((x: any) => x.server !== entry.server) })}
                          >
                            Remove
                          </button>
                        </div>
                      ))}
                    </div>
                  );
                })()}
                {mcpServers && mcpServers.length > 0 ? (
                  <div className="space-y-3">
                    {mcpServers.filter((s: any) => s.is_active).map((server: any) => {
                      const ref = `${server.namespace}/${server.name}`;
                      const enabled: any[] = formData.enabled_mcp_servers || agent.enabled_mcp_servers || [];
                      const entry = enabled.find((e: any) => e.server === ref);
                      return (
                        <div key={ref} className="border border-line-soft rounded-lg p-3">
                          <label className="flex items-start cursor-pointer">
                            <input
                              type="checkbox"
                              checked={!!entry}
                              onChange={(e) => {
                                const updated = e.target.checked
                                  ? [...enabled, { server: ref, tools: [] }]
                                  : enabled.filter((x: any) => x.server !== ref);
                                setFormData({ ...formData, enabled_mcp_servers: updated });
                              }}
                              className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                            />
                            <div className="ml-3 flex-1">
                              <span className="text-sm font-medium text-gray-100 font-mono">{ref}</span>
                              <span className="text-xs text-gray-500 ml-2">{server.url}</span>
                              {server.description && (
                                <p className="text-xs text-gray-500 mt-0.5">{server.description}</p>
                              )}
                            </div>
                          </label>
                          {entry && (
                            <div className="mt-3 ml-7">
                              <label className="text-xs text-gray-500">Tool patterns (comma-separated globs; empty = all)</label>
                              <input
                                type="text"
                                value={mcpPatternDrafts[ref] ?? mcpPatternsOf(enabled, ref).join(', ')}
                                onChange={(e) => setMcpPatternDrafts({ ...mcpPatternDrafts, [ref]: e.target.value })}
                                onBlur={(e) => {
                                  const tools = e.target.value.split(',').map((t: string) => t.trim()).filter(Boolean);
                                  const updated = withMcpPatterns(enabled, ref, tools);
                                  setFormData({ ...formData, enabled_mcp_servers: updated });
                                  const { [ref]: _draft, ...rest } = mcpPatternDrafts;
                                  setMcpPatternDrafts(rest);
                                }}
                                placeholder="search_*, get_*"
                                className="input w-full font-mono text-sm mt-1"
                              />
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No MCP servers available. Register one under Configure → MCP Servers first.</p>
                  </div>
                )}
              </div>
            )}

            {toolsTab === 'pipelines' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable pipelines exposed as tools (asTool) — one semantic tool per pipeline,
                  executed inline within the pipeline's sync timeout
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_pipelines || agent.enabled_pipelines || []) as any[]}
                  noun="pipelines"
                  makeEntry={(ref: string) => ref}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_pipelines: updated as any })}
                />
                {(() => {
                  const toolPipelines = (pipelines || []).filter((p: any) => p.as_tool);
                  return toolPipelines.length > 0 ? (
                    <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-64 overflow-y-auto">
                      {toolPipelines.map((pipeline: any) => {
                        const pipelineRef = `${pipeline.namespace}/${pipeline.name}`;
                        return (
                          <label
                            key={pipelineRef}
                            className="flex items-start p-2 hover:bg-hover rounded cursor-pointer"
                          >
                            <input
                              type="checkbox"
                              checked={(formData.enabled_pipelines || agent.enabled_pipelines || []).includes(pipelineRef)}
                              onChange={(e) => {
                                const current = formData.enabled_pipelines || agent.enabled_pipelines || [];
                                const updated = e.target.checked
                                  ? [...current, pipelineRef]
                                  : current.filter((ref: string) => ref !== pipelineRef);
                                setFormData({ ...formData, enabled_pipelines: updated });
                              }}
                              className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                            />
                            <div className="ml-3 flex-1">
                              <span className="text-sm font-medium text-gray-100 font-mono">{pipelineRef}</span>
                              {!pipeline.is_active && (
                                <span className="ml-2 px-1.5 py-0.5 text-xs font-medium rounded bg-red-900/30 text-red-400">
                                  inactive
                                </span>
                              )}
                              {(pipeline.tool_description || pipeline.description) && (
                                <p className="text-xs text-gray-400 mt-0.5">
                                  {pipeline.tool_description || pipeline.description}
                                </p>
                              )}
                            </div>
                          </label>
                        );
                      })}
                    </div>
                  ) : (
                    <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                      <p className="text-sm text-gray-500">
                        No tool-exposed pipelines available. Mark a pipeline with "Expose as an
                        agent tool" (asTool) in the pipeline editor first.
                      </p>
                    </div>
                  );
                })()}
              </div>
            )}

            {/* Collections Tab */}
            {toolsTab === 'collections' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable file collections for this agent to search and retrieve files
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_collections || agent.enabled_collections || []) as any[]}
                  refKey="collection"
                  noun="collections"
                  withAccess
                  makeEntry={(ref: string, access: string) => ({ collection: ref, access })}
                  settings={(e: any, change: (next: any) => void) => (
                    <AccessSetting value={e.access} onChange={(access) => change({ ...e, access })} />
                  )}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_collections: updated as any })}
                />
                {collections && collections.length > 0 ? (
                  <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-64 overflow-y-auto">
                    {collections.map((coll: any) => {
                      const collRef = `${coll.namespace}/${coll.name}`;
                      const current = formData.enabled_collections || agent.enabled_collections || [];
                      const entry = current.find((e: any) =>
                        (typeof e === 'string' ? e : e.collection) === collRef
                      );
                      const isEnabled = !!entry;
                      const access = entry && typeof entry === 'object' ? entry.access : 'readonly';
                      return (
                        <div
                          key={collRef}
                          className="flex items-center gap-3 p-2 hover:bg-hover rounded"
                        >
                          <input
                            type="checkbox"
                            checked={isEnabled}
                            onChange={(e) => {
                              const updated = e.target.checked
                                ? [...current, { collection: collRef, access: 'readonly' as const }]
                                : current.filter((entry: any) =>
                                    (typeof entry === 'string' ? entry : entry.collection) !== collRef
                                  );
                              setFormData({ ...formData, enabled_collections: updated as any });
                            }}
                            className="w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                          />
                          <span className="text-sm font-medium text-gray-100 font-mono flex-1">{collRef}</span>
                          {isEnabled && (
                            <div className="flex rounded-md overflow-hidden border border-line">
                              {(['readonly', 'readwrite'] as const).map((mode) => (
                                <button
                                  key={mode}
                                  type="button"
                                  onClick={() => {
                                    const updated = current.map((entry: any) => {
                                      const ref = typeof entry === 'string' ? entry : entry.collection;
                                      if (ref === collRef) {
                                        return { collection: collRef, access: mode };
                                      }
                                      return typeof entry === 'string' ? { collection: entry, access: 'readonly' as const } : entry;
                                    });
                                    setFormData({ ...formData, enabled_collections: updated as any });
                                  }}
                                  className={`px-2.5 py-1 text-xs font-medium transition-colors ${
                                    access === mode
                                      ? 'bg-primary-600 text-white'
                                      : 'bg-surface-2 text-gray-400 hover:text-gray-200'
                                  }`}
                                >
                                  {mode === 'readonly' ? 'read' : 'read/write'}
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No collections available. Create collections first.</p>
                  </div>
                )}
              </div>
            )}

            {/* Components Tab */}
            {toolsTab === 'components' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable UI components for this agent to render and interact with
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_components || agent.enabled_components || []) as any[]}
                  noun="components"
                  makeEntry={(ref: string) => ref}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_components: updated as any })}
                />
                {components && components.length > 0 ? (
                  <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-64 overflow-y-auto">
                    {components.map((comp: any) => {
                      const compRef = `${comp.namespace}/${comp.name}`;
                      return (
                        <label
                          key={compRef}
                          className="flex items-start p-2 hover:bg-hover rounded cursor-pointer"
                        >
                          <input
                            type="checkbox"
                            checked={(formData.enabled_components || agent.enabled_components || []).includes(compRef)}
                            onChange={(e) => {
                              const current = formData.enabled_components || agent.enabled_components || [];
                              const updated = e.target.checked
                                ? [...current, compRef]
                                : current.filter((ref: string) => ref !== compRef);
                              setFormData({ ...formData, enabled_components: updated });
                            }}
                            className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                          />
                          <div className="ml-3 flex-1">
                            <span className="text-sm font-medium text-gray-100 font-mono">{compRef}</span>
                            {comp.title && (
                              <p className="text-xs text-gray-400 mt-0.5">{comp.title}</p>
                            )}
                          </div>
                        </label>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No components available. Create components first.</p>
                  </div>
                )}
              </div>
            )}

            {/* Hooks Tab */}
            {toolsTab === 'hooks' && (() => {
              const hooks = formData.hooks || agent.hooks || { on_user_message: [], on_assistant_message: [] };
              const allFunctions = functions || [];

              const renderHookList = (hookType: 'on_user_message' | 'on_assistant_message', label: string) => {
                const hookList = hooks[hookType] || [];

                const addHook = () => {
                  const updated = { ...hooks, [hookType]: [...hookList, { function: '', async: false, on_timeout: 'passthrough' }] };
                  setFormData({ ...formData, hooks: updated });
                };

                const removeHook = (index: number) => {
                  const updated = { ...hooks, [hookType]: hookList.filter((_: any, i: number) => i !== index) };
                  setFormData({ ...formData, hooks: updated });
                };

                const updateHook = (index: number, field: string, value: any) => {
                  const newList = [...hookList];
                  newList[index] = { ...newList[index], [field]: value };
                  const updated = { ...hooks, [hookType]: newList };
                  setFormData({ ...formData, hooks: updated });
                };

                const moveHook = (index: number, direction: -1 | 1) => {
                  const newIndex = index + direction;
                  if (newIndex < 0 || newIndex >= hookList.length) return;
                  const newList = [...hookList];
                  [newList[index], newList[newIndex]] = [newList[newIndex], newList[index]];
                  const updated = { ...hooks, [hookType]: newList };
                  setFormData({ ...formData, hooks: updated });
                };

                return (
                  <div>
                    <div className="flex items-center justify-between mb-2">
                      <h4 className="text-sm font-medium text-gray-300">{label}</h4>
                      <button type="button" onClick={addHook} className="text-xs text-primary-400 hover:text-primary-300">+ Add Hook</button>
                    </div>
                    {hookList.length === 0 ? (
                      <p className="text-xs text-gray-600 p-3 border border-line-soft rounded-lg">No hooks configured</p>
                    ) : (
                      <div className="space-y-2">
                        {hookList.map((hook: any, i: number) => (
                          <div key={i} className="border border-line-soft rounded-lg p-3 space-y-2">
                            <div className="flex items-center gap-2">
                              <div className="flex flex-col gap-0.5">
                                <button type="button" onClick={() => moveHook(i, -1)} disabled={i === 0}
                                  className="text-[10px] text-gray-500 hover:text-gray-300 disabled:opacity-30">▲</button>
                                <button type="button" onClick={() => moveHook(i, 1)} disabled={i === hookList.length - 1}
                                  className="text-[10px] text-gray-500 hover:text-gray-300 disabled:opacity-30">▼</button>
                              </div>
                              <div className="flex-1">
                                <select value={hook.function || ''} onChange={e => updateHook(i, 'function', e.target.value)}
                                  className="input w-full text-sm font-mono">
                                  <option value="">Select function...</option>
                                  {allFunctions.map((f: any) => (
                                    <option key={`${f.namespace}/${f.name}`} value={`${f.namespace}/${f.name}`}>
                                      {f.namespace}/{f.name}
                                    </option>
                                  ))}
                                </select>
                              </div>
                              <button type="button" onClick={() => removeHook(i)}
                                className="text-gray-500 hover:text-red-400 p-1">
                                <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M18 6L6 18M6 6l12 12"/></svg>
                              </button>
                            </div>
                            <div className="flex items-center gap-4 ml-7">
                              <label className="flex items-center gap-1.5 text-xs text-gray-400 cursor-pointer">
                                <input type="checkbox" checked={hook.async || false}
                                  onChange={e => updateHook(i, 'async', e.target.checked)}
                                  className="w-3.5 h-3.5 text-primary-600 border-line rounded" />
                                Fire-and-forget
                              </label>
                              {!hook.async && (
                                <div className="flex items-center gap-2">
                                  <span className="text-xs text-gray-500">On timeout:</span>
                                  <select value={hook.on_timeout || 'passthrough'}
                                    onChange={e => updateHook(i, 'on_timeout', e.target.value)}
                                    className="input text-xs py-1 w-auto">
                                    <option value="passthrough">Skip and continue</option>
                                    <option value="block">Block message</option>
                                  </select>
                                </div>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                );
              };

              return (
                <div className="space-y-6">
                  <p className="text-xs text-gray-500">
                    Functions that run at defined points in the message pipeline. Sync hooks can mutate or block messages. Async hooks are fire-and-forget.
                  </p>
                  {renderHookList('on_user_message', 'On User Message')}
                  {renderHookList('on_assistant_message', 'On Assistant Message')}
                </div>
              );
            })()}

            {/* Connectors Tab */}
            {toolsTab === 'connectors' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Enable connector operations as agent tools. Select which operations the agent can call.
                </p>
                <WildcardPatterns
                  entries={(formData.enabled_connectors || agent.enabled_connectors || []) as any[]}
                  refKey="connector"
                  noun="connectors"
                  makeEntry={(ref: string) => ({ connector: ref, operations: [], parameters: {} })}
                  settings={(e: any, change: (next: any) => void) => (
                    <div className="space-y-2">
                      <NameListSetting
                        label="Operations on every matching connector (comma-separated; empty = all)"
                        value={e.operations}
                        placeholder="get_status, list_items"
                        onChange={(operations) => change({ ...e, operations })}
                      />
                      <JsonObjectSetting
                        label="Locked parameters by operation (JSON; Jinja2 templates allowed)"
                        value={e.parameters}
                        onChange={(parameters) => change({ ...e, parameters })}
                      />
                    </div>
                  )}
                  onChange={(updated: any[]) => setFormData({ ...formData, enabled_connectors: updated as any })}
                />
                {connectors && connectors.length > 0 ? (
                  <div className="space-y-3">
                    {connectors.filter((c: any) => c.is_active).map((conn: any) => {
                      const connRef = `${conn.namespace}/${conn.name}`;
                      const enabledConnectors: any[] = formData.enabled_connectors || agent.enabled_connectors || [];
                      const entry = enabledConnectors.find((ec: any) => ec.connector === connRef);
                      const isEnabled = !!entry;
                      const enabledOps: string[] = entry?.operations || [];

                      return (
                        <div key={connRef} className="border border-line-soft rounded-lg p-3">
                          <label className="flex items-start cursor-pointer">
                            <input
                              type="checkbox"
                              checked={isEnabled}
                              onChange={(e) => {
                                let updated = [...enabledConnectors];
                                if (e.target.checked) {
                                  // Enable with all operations selected by default
                                  const allOps = (conn.operations || []).map((op: any) => op.name);
                                  updated.push({ connector: connRef, operations: allOps, parameters: {} });
                                } else {
                                  updated = updated.filter((ec: any) => ec.connector !== connRef);
                                }
                                setFormData({ ...formData, enabled_connectors: updated });
                              }}
                              className="mt-1 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                            />
                            <div className="ml-3 flex-1">
                              <span className="text-sm font-medium text-gray-100 font-mono">{connRef}</span>
                              <span className="text-xs text-gray-500 ml-2">{conn.base_url}</span>
                              {conn.description && (
                                <p className="text-xs text-gray-500 mt-0.5">{conn.description}</p>
                              )}
                            </div>
                          </label>

                          {isEnabled && conn.operations && conn.operations.length > 0 && (
                            <div className="mt-3 ml-7 space-y-1">
                              <div className="flex items-center justify-between mb-1">
                                <span className="text-xs text-gray-500">Operations</span>
                                <button
                                  type="button"
                                  onClick={() => {
                                    const updated = enabledConnectors.map((ec: any) => {
                                      if (ec.connector !== connRef) return ec;
                                      const allOps = (conn.operations || []).map((op: any) => op.name);
                                      const allSelected = allOps.every((o: string) => ec.operations?.includes(o));
                                      return { ...ec, operations: allSelected ? [] : allOps };
                                    });
                                    setFormData({ ...formData, enabled_connectors: updated });
                                  }}
                                  className="text-xs text-primary-400 hover:text-primary-300"
                                >
                                  {enabledOps.length === conn.operations.length ? 'Deselect All' : 'Select All'}
                                </button>
                              </div>
                              {conn.operations.map((op: any) => {
                                const isOpEnabled = enabledOps.includes(op.name);
                                const opParams = op.parameters?.properties || {};
                                const hasParams = Object.keys(opParams).length > 0;
                                const connectorParams = entry?.parameters || {};
                                const opParamValues = connectorParams[op.name] || {};
                                const isParamsExpanded = expandedConnectorParams.has(`${connRef}/${op.name}`);
                                const methodColors: Record<string, string> = {
                                  GET: 'text-green-400', POST: 'text-blue-400',
                                  PUT: 'text-yellow-400', PATCH: 'text-orange-400', DELETE: 'text-red-400',
                                };
                                return (
                                  <div key={op.name} className="border border-line-soft rounded p-1.5">
                                    <label className="flex items-center gap-2 hover:bg-hover rounded cursor-pointer p-0.5">
                                      <input
                                        type="checkbox"
                                        checked={isOpEnabled}
                                        onChange={(e) => {
                                          const updated = enabledConnectors.map((ec: any) => {
                                            if (ec.connector !== connRef) return ec;
                                            const ops = e.target.checked
                                              ? [...(ec.operations || []), op.name]
                                              : (ec.operations || []).filter((o: string) => o !== op.name);
                                            return { ...ec, operations: ops };
                                          });
                                          setFormData({ ...formData, enabled_connectors: updated });
                                        }}
                                        className="w-3.5 h-3.5 text-primary-600 border-line rounded focus:ring-primary-500"
                                      />
                                      <span className={`text-[10px] font-bold uppercase ${methodColors[op.method] || 'text-gray-400'}`}>
                                        {op.method}
                                      </span>
                                      <span className="text-sm font-mono text-gray-300">{op.name}</span>
                                      {op.description && (
                                        <span className="text-xs text-gray-600 truncate">{op.description}</span>
                                      )}
                                    </label>
                                    {isOpEnabled && hasParams && (
                                      <button
                                        type="button"
                                        onClick={() => {
                                          const key = `${connRef}/${op.name}`;
                                          const next = new Set(expandedConnectorParams);
                                          next.has(key) ? next.delete(key) : next.add(key);
                                          setExpandedConnectorParams(next);
                                        }}
                                        className="ml-7 mt-1 text-xs text-primary-600 hover:text-primary-400 font-medium"
                                      >
                                        {isParamsExpanded ? '▼ Hide' : '▶'} Default Parameters
                                      </button>
                                    )}
                                    {isOpEnabled && isParamsExpanded && hasParams && (
                                      <div className="mt-2 ml-7 space-y-2 pl-3 border-l-2 border-primary-800/30">
                                        <p className="text-xs text-gray-600 italic">
                                          Set default values. Use {'{{'}variable{'}}'}  for agent input templates. Values are locked (hidden from LLM).
                                        </p>
                                        {Object.entries(opParams).map(([paramName, paramDef]: [string, any]) => (
                                          <div key={paramName} className="space-y-1">
                                            <label className="block text-xs font-medium text-gray-300">
                                              {paramName}
                                              {paramDef.type && <span className="ml-1 text-gray-500">({paramDef.type})</span>}
                                            </label>
                                            <input
                                              type="text"
                                              value={opParamValues[paramName] || ''}
                                              onChange={(e) => {
                                                const updated = enabledConnectors.map((ec: any) => {
                                                  if (ec.connector !== connRef) return ec;
                                                  const params = { ...(ec.parameters || {}) };
                                                  if (!params[op.name]) params[op.name] = {};
                                                  if (e.target.value) {
                                                    params[op.name] = { ...params[op.name], [paramName]: e.target.value };
                                                  } else {
                                                    const opP = { ...params[op.name] };
                                                    delete opP[paramName];
                                                    if (Object.keys(opP).length === 0) delete params[op.name];
                                                    else params[op.name] = opP;
                                                  }
                                                  return { ...ec, parameters: params };
                                                });
                                                setFormData({ ...formData, enabled_connectors: updated });
                                              }}
                                              placeholder={paramDef.description || `Default value for ${paramName}`}
                                              className="input text-xs font-mono w-full"
                                            />
                                          </div>
                                        ))}
                                      </div>
                                    )}
                                  </div>
                                );
                              })}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                    <p className="text-sm text-gray-500">No connectors available. Create connectors first.</p>
                  </div>
                )}
              </div>
            )}

            {toolsTab === 'status' && (() => {
              const templates = formData.status_templates || {};
              const enabledTools: { key: string; label: string; type: string }[] = [];

              // Functions
              (formData.enabled_functions || agent.enabled_functions || []).forEach((ref: string) => {
                enabledTools.push({ key: `function:${ref}`, label: ref, type: 'Function' });
              });
              // Agents
              (formData.enabled_agents || agent.enabled_agents || []).forEach((ref: string) => {
                enabledTools.push({ key: `agent:${ref}`, label: ref, type: 'Agent' });
              });
              // Skills (non-preloaded only — preloaded don't produce tool calls)
              (formData.enabled_skills || agent.enabled_skills || []).forEach((entry: any) => {
                const ref = typeof entry === 'string' ? entry : entry.skill;
                const preload = typeof entry === 'object' && entry.preload;
                if (!preload) {
                  enabledTools.push({ key: `skill:${ref}`, label: ref, type: 'Skill' });
                }
              });
              // Queries
              (formData.enabled_queries || agent.enabled_queries || []).forEach((ref: string) => {
                enabledTools.push({ key: `query:${ref}`, label: ref, type: 'Query' });
              });
              // Collections
              (formData.enabled_collections || agent.enabled_collections || []).forEach((entry: any) => {
                const ref = typeof entry === 'string' ? entry : entry.collection;
                const access = typeof entry === 'object' ? entry.access : 'readonly';
                enabledTools.push({ key: `collection:${ref}`, label: `${ref} (${access})`, type: 'Collection' });
              });
              // Components
              (formData.enabled_components || agent.enabled_components || []).forEach((ref: string) => {
                enabledTools.push({ key: `component:${ref}`, label: ref, type: 'Component' });
              });
              // Connectors
              (formData.enabled_connectors || agent.enabled_connectors || []).forEach((entry: any) => {
                const connRef = entry.connector || '';
                (entry.operations || []).forEach((opName: string) => {
                  enabledTools.push({ key: `connector:${connRef}/${opName}`, label: `${connRef}/${opName}`, type: 'Connector' });
                });
              });
              // MCP servers (tools are discovered at chat time; one entry per server)
              (formData.enabled_mcp_servers || agent.enabled_mcp_servers || []).forEach((entry: any) => {
                const ref = entry.server || '';
                enabledTools.push({ key: `mcp:${ref}/*`, label: `${ref} (all tools)`, type: 'MCP' });
              });

              return (
                <div>
                  <p className="text-xs text-gray-500 mb-3">
                    Status templates shown in the chat UI while a tool is running. Use Jinja2 syntax to reference arguments, e.g. <code className="text-xs bg-surface-1 px-1 rounded">{'Searching for {{query}}...'}</code>
                  </p>
                  {enabledTools.length > 0 ? (
                    <div className="space-y-2 border border-line-soft rounded-lg p-3 max-h-80 overflow-y-auto">
                      {enabledTools.map(({ key, label, type }) => (
                        <div key={key} className="flex items-center gap-3 p-2 hover:bg-hover rounded">
                          <span className="shrink-0 text-[10px] font-medium uppercase tracking-wide px-1.5 py-0.5 rounded bg-hover text-gray-500 border border-line-soft">
                            {type}
                          </span>
                          <span className="shrink-0 text-sm font-mono text-gray-300 min-w-[140px]">{label}</span>
                          <input
                            type="text"
                            value={templates[key] || ''}
                            onChange={(e) => {
                              const updated = { ...templates };
                              if (e.target.value) {
                                updated[key] = e.target.value;
                              } else {
                                delete updated[key];
                              }
                              setFormData({ ...formData, status_templates: updated });
                            }}
                            placeholder="e.g. Searching for {{query}}..."
                            className="flex-1 bg-transparent text-sm text-gray-200 border border-line-soft rounded px-2.5 py-1.5 placeholder-gray-600 focus:outline-none focus:border-primary-600/50"
                          />
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                      <p className="text-sm text-gray-500">No tools enabled. Enable functions, agents, or other tools first.</p>
                    </div>
                  )}
                </div>
              );
            })()}

            {/* Platform Tab (System Tools) */}
            {toolsTab === 'platform' && (
              <div>
                <p className="text-xs text-gray-500 mb-3">
                  Sinas platform capabilities. These are opt-in tools beyond the normal function/query toolkit.
                </p>
                <div className="space-y-2 border border-line-soft rounded-lg p-3">
                  {(() => {
                    const currentTools = formData.system_tools ?? agent.system_tools ?? [];
                    const isToolEnabled = (name: string) =>
                      currentTools.some((t: any) => (typeof t === 'string' ? t : t.name) === name);
                    const getToolConfig = (name: string) =>
                      currentTools.find((t: any) => typeof t === 'object' && t.name === name) as any;
                    const toggleTool = (name: string, enabled: boolean, config?: any) => {
                      let updated = currentTools.filter((t: any) => (typeof t === 'string' ? t : t.name) !== name);
                      if (enabled) updated = [...updated, config || name];
                      setFormData({ ...formData, system_tools: updated });
                    };

                    const simpleTools = [
                      {
                        key: 'codeExecution',
                        label: 'Code Execution',
                        desc: codeExecutionEnabled
                          ? 'Generate and run Python in sandboxed containers.'
                          : 'Disabled on this deployment (CODE_EXECUTION_ENABLED=false).',
                        disabled: !codeExecutionEnabled,
                      },
                      { key: 'configIntrospection', label: 'Config Introspection', desc: 'Read-only access to inspect the current configuration: list resource types, browse agents/queries/functions, read full details.' },
                      { key: 'packageManagement', label: 'Package Management', desc: 'Validate, preview, install/uninstall Sinas packages. Requires approval for writes.' },
                      { key: 'artifacts', label: 'Artifacts', desc: 'Create and update artifacts: small interactive pages shown in the chat, which the user can keep and share. Limited to the queries, functions and stores this agent has enabled.' },
                      { key: 'workbench', label: 'Workbench', desc: "A private file tree per chat: the agent reads, writes and versions files there, checks files out of collections and promotes results back. With Code Execution, runs work on the workbench's files." },
                      { key: 'askUser', label: 'Ask User', desc: 'Lets the agent stop and ask the user a question, optionally with suggested answers. The conversation waits until the user answers in the chat.' },
                      { key: 'background', label: 'Background Work', desc: 'Run code in the background, schedule wakeups and create watch URLs; results and events are delivered back into the chat when they arrive.' },
                    ];

                    return (
                      <>
                        {simpleTools.map((tool) => (
                          <label
                            key={tool.key}
                            className={`flex items-start gap-3 p-2.5 rounded ${(tool as any).disabled ? 'opacity-40 cursor-not-allowed' : 'hover:bg-hover cursor-pointer'}`}
                          >
                            <input
                              type="checkbox"
                              checked={isToolEnabled(tool.key)}
                              disabled={(tool as any).disabled}
                              onChange={(e) => toggleTool(tool.key, e.target.checked)}
                              className="mt-0.5 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                            />
                            <div>
                              <span className="text-sm font-medium text-gray-100">{tool.label}</span>
                              <p className="text-xs text-gray-500 mt-0.5">{tool.desc}</p>
                            </div>
                          </label>
                        ))}

                        {/* Database Introspection — with connection picker */}
                        <div className="p-2.5 hover:bg-hover rounded">
                          <label className="flex items-start gap-3 cursor-pointer">
                            <input
                              type="checkbox"
                              checked={isToolEnabled('databaseIntrospection')}
                              onChange={(e) => {
                                if (e.target.checked) {
                                  toggleTool('databaseIntrospection', true, { name: 'databaseIntrospection', connections: [] });
                                } else {
                                  toggleTool('databaseIntrospection', false);
                                }
                              }}
                              className="mt-0.5 w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
                            />
                            <div className="flex-1">
                              <span className="text-sm font-medium text-gray-100">Database Introspection</span>
                              <p className="text-xs text-gray-500 mt-0.5">
                                Read-only schema inspection: list tables, describe columns/indexes/foreign keys. Includes table annotations. No data access.
                              </p>
                            </div>
                          </label>
                          {isToolEnabled('databaseIntrospection') && (() => {
                            const config = getToolConfig('databaseIntrospection') || { name: 'databaseIntrospection', connections: [] };
                            const connections: string[] = config.connections || [];
                            const availableConnections = (databaseConnections || [])
                              .filter((dc: any) => dc.is_active)
                              .map((dc: any) => dc.name);
                            const unselected = availableConnections.filter((name: string) => !connections.includes(name));
                            return (
                              <div className="ml-7 mt-2 space-y-2">
                                <p className="text-xs text-gray-500">Allowed connections:</p>
                                <div className="flex flex-wrap gap-1.5">
                                  {connections.map((conn: string, idx: number) => (
                                    <span
                                      key={idx}
                                      className="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-mono bg-primary-600/15 text-primary-300 border border-primary-600/30 rounded-md"
                                    >
                                      {conn}
                                      <button
                                        type="button"
                                        onClick={() => {
                                          const updated = connections.filter((_: string, i: number) => i !== idx);
                                          toggleTool('databaseIntrospection', true, { ...config, connections: updated });
                                        }}
                                        className="text-primary-400 hover:text-red-300 -mr-0.5"
                                      >
                                        ✕
                                      </button>
                                    </span>
                                  ))}
                                </div>
                                {unselected.length > 0 && (
                                  <div className="flex flex-wrap gap-1.5">
                                    {unselected.map((name: string) => (
                                      <button
                                        key={name}
                                        type="button"
                                        onClick={() => {
                                          toggleTool('databaseIntrospection', true, {
                                            ...config,
                                            connections: [...connections, name],
                                          });
                                        }}
                                        className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-mono text-gray-500 border border-line-soft rounded-md hover:border-primary-600/30 hover:text-primary-300 transition-colors"
                                      >
                                        <span className="text-[10px]">+</span> {name}
                                      </button>
                                    ))}
                                  </div>
                                )}
                                {availableConnections.length === 0 && (
                                  <p className="text-xs text-gray-600">No database connections available.</p>
                                )}
                              </div>
                            );
                          })()}
                        </div>
                      </>
                    );
                  })()}
                </div>
              </div>
            )}
          </div>
        </div>

        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-1">Tool Approvals</h2>
          <p className="text-xs text-gray-500 mb-4">
            Which tool calls stop and wait for the user to approve them in the chat. For each call, the first of
            these that applies decides: an &ldquo;always allow&rdquo; the user gave earlier in the chat, then the
            first rule below whose pattern matches the tool name, then the tool&rsquo;s own &ldquo;requires
            approval&rdquo; setting, then the default. A rule set to Run overrides a function&rsquo;s own approval
            requirement.
          </p>

          <div className="space-y-4">
            <div>
              <label htmlFor="tool_approvals_default" className="block text-sm font-medium text-gray-300 mb-2">
                Default
              </label>
              <select
                id="tool_approvals_default"
                value={approvalsDraft.default}
                onChange={(e) => setApprovals({ ...approvalsDraft, default: e.target.value as ToolApprovalAction })}
                className="input max-w-72"
              >
                <option value="auto">Run without asking</option>
                <option value="ask">Ask for approval</option>
              </select>
              <p className="text-xs text-gray-500 mt-1">
                For tools that no rule matches and that don&rsquo;t require approval themselves.
              </p>
            </div>

            <div>
              <div className="flex items-center justify-between mb-2">
                <span className="block text-sm font-medium text-gray-300">Rules</span>
                <button
                  type="button"
                  onClick={() =>
                    setApprovals({ ...approvalsDraft, rules: [...approvalsDraft.rules, { match: '', action: 'ask' }] })
                  }
                  className="btn btn-secondary flex items-center text-xs px-2.5 py-1"
                >
                  <Plus className="w-3.5 h-3.5 mr-1" />
                  Add rule
                </button>
              </div>
              {approvalsDraft.rules.length === 0 ? (
                <div className="bg-surface-0 rounded-lg p-3 border border-line-soft">
                  <p className="text-sm text-gray-500">
                    No rules: every tool follows its own setting, then the default.
                  </p>
                </div>
              ) : (
                <div className="space-y-2 border border-line-soft rounded-lg p-3">
                  {approvalsDraft.rules.map((rule, idx) => {
                    const setRules = (rules: typeof approvalsDraft.rules) => setApprovals({ ...approvalsDraft, rules });
                    const updateRule = (patch: Partial<typeof rule>) =>
                      setRules(approvalsDraft.rules.map((r, i) => (i === idx ? { ...r, ...patch } : r)));
                    return (
                      <div key={idx} className="flex items-center gap-2">
                        <span className="shrink-0 w-6 text-right text-xs text-gray-500">{idx + 1}.</span>
                        <input
                          type="text"
                          value={rule.match}
                          onChange={(e) => updateRule({ match: e.target.value })}
                          placeholder="Tool name or glob, e.g. sinas_package_*"
                          aria-label={`Rule ${idx + 1} tool name pattern`}
                          aria-invalid={!rule.match.trim()}
                          className="input flex-1 min-w-0 font-mono text-sm"
                        />
                        {/* .input is width: 100%; the wrapper sets the width */}
                        <div className="w-28 shrink-0">
                          <select
                            value={rule.action}
                            onChange={(e) => updateRule({ action: e.target.value as ToolApprovalAction })}
                            aria-label={`Rule ${idx + 1} action`}
                            className="input"
                          >
                            <option value="ask">Ask</option>
                            <option value="auto">Run</option>
                          </select>
                        </div>
                        <button
                          type="button"
                          title="Move up"
                          aria-label={`Move rule ${idx + 1} up`}
                          disabled={idx === 0}
                          onClick={() => setRules(moveRule(approvalsDraft.rules, idx, -1))}
                          className="p-1.5 rounded text-gray-400 hover:text-gray-100 hover:bg-hover disabled:opacity-30 disabled:pointer-events-none"
                        >
                          <ArrowUp className="w-4 h-4" />
                        </button>
                        <button
                          type="button"
                          title="Move down"
                          aria-label={`Move rule ${idx + 1} down`}
                          disabled={idx === approvalsDraft.rules.length - 1}
                          onClick={() => setRules(moveRule(approvalsDraft.rules, idx, 1))}
                          className="p-1.5 rounded text-gray-400 hover:text-gray-100 hover:bg-hover disabled:opacity-30 disabled:pointer-events-none"
                        >
                          <ArrowDown className="w-4 h-4" />
                        </button>
                        <button
                          type="button"
                          title="Remove rule"
                          aria-label={`Remove rule ${idx + 1}`}
                          onClick={() => setRules(approvalsDraft.rules.filter((_, i) => i !== idx))}
                          className="p-1.5 rounded text-gray-400 hover:text-red-400 hover:bg-hover"
                        >
                          <X className="w-4 h-4" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
              {approvalsError && <p className="text-xs text-red-400 mt-1">{approvalsError}</p>}
              <p className="text-xs text-gray-500 mt-1">
                A pattern is a glob over the tool name the model calls (<code className="text-xs bg-surface-1 px-1 rounded">*</code>{' '}
                matches anything), e.g. <code className="text-xs bg-surface-1 px-1 rounded">workbench_promote</code> or{' '}
                <code className="text-xs bg-surface-1 px-1 rounded">mcp_*</code>. The first matching rule wins: use the
                arrows to order them.
              </p>
            </div>
          </div>
        </div>

        <div className="card bg-surface-0">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">Metadata</h2>
          <dl className="grid grid-cols-2 gap-4 text-sm">
            <div>
              <dt className="font-medium text-gray-300">Created</dt>
              <dd className="text-gray-400">{new Date(agent.created_at).toLocaleString()}</dd>
            </div>
            <div>
              <dt className="font-medium text-gray-300">Last Updated</dt>
              <dd className="text-gray-400">{new Date(agent.updated_at).toLocaleString()}</dd>
            </div>
            <div>
              <dt className="font-medium text-gray-300">Agent ID</dt>
              <dd className="text-gray-400 font-mono text-xs">{agent.id}</dd>
            </div>
            <div>
              <dt className="font-medium text-gray-300">User ID</dt>
              <dd className="text-gray-400 font-mono text-xs">{agent.user_id || 'N/A'}</dd>
            </div>
          </dl>
        </div>

        {/* Actions */}
        <div className="flex justify-end space-x-3">
          <Link to="/agents" className="btn btn-secondary">
            Cancel
          </Link>
          <button
            type="submit"
            disabled={updateMutation.isPending || !!approvalsError}
            title={approvalsError ?? undefined}
            className="btn btn-primary flex items-center"
          >
            {updateMutation.isPending ? (
              <>
                <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                Saving...
              </>
            ) : (
              <>
                <Save className="w-4 h-4 mr-2" />
                Save Changes
              </>
            )}
          </button>
        </div>

        {updateMutation.isSuccess && (
          <div className="p-3 bg-green-900/20 border border-green-800/30 rounded-lg text-sm text-green-400">
            Agent updated successfully!
          </div>
        )}

        {updateMutation.isError && (
          <div className="p-3 bg-red-900/20 border border-red-800/30 rounded-lg text-sm text-red-400">
            {typeof (updateMutation.error as any)?.response?.data?.detail === 'string'
              ? `Failed to update agent: ${(updateMutation.error as any).response.data.detail}`
              : 'Failed to update agent. Please try again.'}
          </div>
        )}
        </fieldset>
      </form>

    </div>
  );
}
