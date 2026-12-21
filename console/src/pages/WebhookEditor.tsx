import { useState, useEffect } from 'react';
import { useParams, useNavigate, Link } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { apiClient, API_BASE_URL, getApiErrorMessage } from '../lib/api';
import { ArrowLeft, Save, Trash2 } from 'lucide-react';
import { packageOf, packageOwnedHint } from '../lib/packageOwnership';
import { PackageOwnership } from '../components/packages/PackageOwnership';
import { ApiUsage } from '../components/ApiUsage';

export function WebhookEditor() {
  const { '*': webhookPath } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isNew = webhookPath === 'new';

  const [formData, setFormData] = useState({
    path: '',
    target_type: 'function' as 'function' | 'agent' | 'pipeline',
    function_name: '',
    agent_name: '',
    pipeline_name: '',
    message_template: '',
    session_key_template: '',
    http_method: 'POST',
    description: '',
    default_values: {} as Record<string, any>,
    requires_auth: true,
    response_mode: 'sync',
    dedup_enabled: false,
    dedup_key: '',
    dedup_ttl: 300,
  });

  const [defaultKey, setDefaultKey] = useState('');
  const [defaultValue, setDefaultValue] = useState('');

  const { data: webhook, isLoading } = useQuery({
    queryKey: ['webhook', webhookPath],
    queryFn: () => apiClient.getWebhook(webhookPath!),
    enabled: !isNew && !!webhookPath,
  });
  // A package's webhook is read-only here (detach it to edit).
  const owner = isNew ? null : packageOf(webhook);

  // Load webhook data when available
  useEffect(() => {
    if (webhook && !isNew) {
      setFormData({
        path: webhook.path || '',
        target_type: webhook.target_type || 'function',
        function_name: webhook.function_namespace && webhook.function_name
          ? `${webhook.function_namespace}/${webhook.function_name}`
          : '',
        pipeline_name: webhook.pipeline_namespace && webhook.pipeline_name
          ? `${webhook.pipeline_namespace}/${webhook.pipeline_name}`
          : '',
        agent_name: webhook.agent_namespace && webhook.agent_name
          ? `${webhook.agent_namespace}/${webhook.agent_name}`
          : '',
        message_template: webhook.message_template || '',
        session_key_template: webhook.session_key_template || '',
        http_method: webhook.http_method || 'POST',
        description: webhook.description || '',
        default_values: webhook.default_values || {},
        requires_auth: webhook.requires_auth ?? true,
        response_mode: webhook.response_mode || 'sync',
        dedup_enabled: !!webhook.dedup,
        dedup_key: webhook.dedup?.key || '',
        dedup_ttl: webhook.dedup?.ttl_seconds || 300,
      });
    }
  }, [webhook, isNew]);

  // Fetch available functions and agents for dropdowns
  const { data: functions } = useQuery({
    queryKey: ['functions'],
    queryFn: () => apiClient.listFunctions(),
    retry: false,
  });

  const { data: pipelines } = useQuery({
    queryKey: ['pipelines'],
    queryFn: () => apiClient.listPipelines(),
  });

  const { data: agents } = useQuery({
    queryKey: ['agents'],
    queryFn: () => apiClient.listAgents(),
    retry: false,
  });

  const saveMutation = useMutation({
    mutationFn: (data: any) => {
      const payload: any = {
        path: data.path,
        target_type: data.target_type,
        http_method: data.http_method,
        description: data.description,
        default_values: data.default_values,
        requires_auth: data.requires_auth,
        response_mode: data.response_mode,
        dedup: data.dedup_enabled ? { key: data.dedup_key, ttl_seconds: data.dedup_ttl } : null,
      };
      if (data.target_type === 'agent') {
        const [agentNamespace, agentName] = data.agent_name.split('/');
        payload.agent_namespace = agentNamespace;
        payload.agent_name = agentName;
        payload.message_template = data.message_template;
        // '' rather than null: the API treats null as 'leave unchanged',
        // so sending null made clearing the field a silent no-op.
        payload.session_key_template = data.session_key_template || '';
      } else if (data.target_type === 'pipeline') {
        const [pipelineNamespace, pipelineName] = data.pipeline_name.split('/');
        payload.pipeline_namespace = pipelineNamespace;
        payload.pipeline_name = pipelineName;
      } else {
        const [namespace, name] = data.function_name.split('/');
        payload.function_namespace = namespace;
        payload.function_name = name;
      }
      return isNew
        ? apiClient.createWebhook(payload)
        : apiClient.updateWebhook(webhookPath!, payload);
    },
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['webhooks'] });
      queryClient.invalidateQueries({ queryKey: ['webhook', webhookPath] });
      if (isNew) {
        navigate(`/webhooks/${encodeURIComponent(data.path.replace(/^\//, ''))}`);
      } else if (data.path !== `/${webhookPath}`) {
        // Path changed, navigate to new URL
        navigate(`/webhooks/${encodeURIComponent(data.path.replace(/^\//, ''))}`);
      }
    },
  });

  const deleteMutation = useMutation({
    mutationFn: () => apiClient.deleteWebhook(webhookPath!),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['webhooks'] });
      navigate('/webhooks');
    },
  });

  const handleSave = (e: React.FormEvent) => {
    e.preventDefault();
    saveMutation.mutate(formData);
  };

  const addDefaultValue = () => {
    if (defaultKey.trim()) {
      let parsedValue: any = defaultValue.trim();
      // Try to parse as JSON
      try {
        parsedValue = JSON.parse(defaultValue.trim());
      } catch {
        // Keep as string if not valid JSON
      }
      setFormData({
        ...formData,
        default_values: { ...formData.default_values, [defaultKey.trim()]: parsedValue },
      });
      setDefaultKey('');
      setDefaultValue('');
    }
  };

  const removeDefaultValue = (key: string) => {
    const newDefaults = { ...formData.default_values };
    delete newDefaults[key];
    setFormData({ ...formData, default_values: newDefaults });
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-96">
        <div className="inline-block animate-spin rounded-full h-8 w-8 border-b-2 border-primary-600"></div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center">
          <Link to="/webhooks" className="mr-4 text-gray-400 hover:text-gray-100">
            <ArrowLeft className="w-5 h-5" />
          </Link>
          <div>
            <h1 className="text-3xl font-bold text-gray-100">
              {isNew ? 'New Webhook' : formData.path || 'Edit Webhook'}
            </h1>
            <p className="text-gray-400 mt-1">
              {isNew ? 'Create a web-accessible endpoint to trigger a function or agent' : 'Edit webhook endpoint configuration'}
            </p>
          </div>
        </div>
        <div className="flex space-x-3">
          {!isNew && (
            <button
              onClick={() => {
                if (confirm('Are you sure you want to delete this webhook?')) {
                  deleteMutation.mutate();
                }
              }}
              className="btn btn-danger flex items-center"
              disabled={deleteMutation.isPending || !!owner}
              title={owner ? packageOwnedHint(owner) : undefined}
            >
              <Trash2 className="w-4 h-4 mr-2" />
              Delete
            </button>
          )}
          <button
            onClick={handleSave}
            disabled={saveMutation.isPending || !!owner}
            title={owner ? packageOwnedHint(owner) : undefined}
            className="btn btn-primary flex items-center"
          >
            <Save className="w-4 h-4 mr-2" />
            {saveMutation.isPending ? 'Saving...' : 'Save'}
          </button>
        </div>
      </div>

      {!isNew && formData.path && (
        <ApiUsage
          curl={[
            {
              label: 'Trigger the webhook',
              language: 'bash',
              code: `curl -X ${formData.http_method} ${API_BASE_URL}/webhooks/${formData.path}${formData.requires_auth ? ` \\
  -H "Authorization: Bearer $TOKEN"` : ''} \\
  -H "Content-Type: application/json" \\
  -d '{"key": "value"}'`,
            },
          ]}
          sdk={[
            {
              label: 'Trigger via SDK',
              language: 'python',
              code: `from sinas import SinasClient

client = SinasClient(base_url="${API_BASE_URL}", api_key="sk-...")

result = client.webhooks.run(
    "${formData.path}",
    method="${formData.http_method}",
    body={"key": "value"}
)
print(result["execution_id"], result["result"])`,
            },
          ]}
        />
      )}

      {!isNew && webhook && (
        <PackageOwnership row={webhook} kind="webhooks" resourceKey={webhook.path} label="webhook" />
      )}

      <form onSubmit={handleSave}>
        <fieldset disabled={!!owner} className="space-y-6 border-0 p-0 m-0 min-w-0">
        {/* Basic Info */}
        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">Webhook Configuration</h2>
          <div className="space-y-4">
            {/* Target Type Toggle */}
            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">Target</label>
              <div className="flex rounded-lg border border-line overflow-hidden w-fit">
                <button type="button"
                  onClick={() => setFormData({
                    ...formData,
                    target_type: 'function',
                    agent_name: '',
                    message_template: '',
                    session_key_template: '',
                  })}
                  className={`px-4 py-2 text-sm font-medium ${
                    formData.target_type === 'function'
                      ? 'bg-blue-600 text-white'
                      : 'bg-surface-1 text-gray-300 hover:bg-hover'}`}>
                  Function
                </button>
                <button type="button"
                  onClick={() => setFormData({
                    ...formData,
                    target_type: 'agent',
                    function_name: '',
                    // raw is function-only
                    response_mode: formData.response_mode === 'raw' ? 'sync' : formData.response_mode,
                  })}
                  className={`px-4 py-2 text-sm font-medium border-l border-line ${
                    formData.target_type === 'agent'
                      ? 'bg-blue-600 text-white'
                      : 'bg-surface-1 text-gray-300 hover:bg-hover'}`}>
                  Agent
                </button>
                <button type="button"
                  onClick={() => setFormData({
                    ...formData,
                    target_type: 'pipeline',
                    function_name: '',
                    agent_name: '',
                    message_template: '',
                    session_key_template: '',
                    // raw is function-only
                    response_mode: formData.response_mode === 'raw' ? 'sync' : formData.response_mode,
                  })}
                  className={`px-4 py-2 text-sm font-medium border-l border-line ${
                    formData.target_type === 'pipeline'
                      ? 'bg-blue-600 text-white'
                      : 'bg-surface-1 text-gray-300 hover:bg-hover'}`}>
                  Pipeline
                </button>
              </div>
              <p className="text-xs text-gray-500 mt-1">
                Execute a function, send a message to an agent, or fire a pipeline
              </p>
            </div>

            {formData.target_type === 'pipeline' ? (
              <div>
                <label className="block text-sm font-medium text-gray-300 mb-2">
                  Pipeline to Fire *
                </label>
                <select
                  value={formData.pipeline_name}
                  onChange={(e) => setFormData({ ...formData, pipeline_name: e.target.value })}
                  required
                  className="input"
                >
                  <option value="">Select a pipeline...</option>
                  {pipelines?.map((p: any) => (
                    <option key={p.id} value={`${p.namespace}/${p.name}`}>
                      {p.namespace}/{p.name}
                    </option>
                  ))}
                </select>
                <p className="text-xs text-gray-500 mt-1">
                  The webhook payload becomes the run input
                </p>
              </div>
            ) : formData.target_type === 'function' ? (
              <div>
                <label className="block text-sm font-medium text-gray-300 mb-2">
                  Function to Execute *
                </label>
                <select
                  value={formData.function_name}
                  onChange={(e) => {
                    const selectedFunc = functions?.find((f: any) => `${f.namespace}/${f.name}` === e.target.value);
                    setFormData({
                      ...formData,
                      function_name: e.target.value,
                      path: formData.path || (selectedFunc ? selectedFunc.name : ''),
                      description: formData.description || selectedFunc?.description || '',
                    });
                  }}
                  required
                  className="input"
                >
                  <option value="">Select a function...</option>
                  {functions?.map((func: any) => (
                    <option key={func.id} value={`${func.namespace}/${func.name}`}>
                      {func.namespace}/{func.name} {func.description ? `- ${func.description}` : ''}
                    </option>
                  ))}
                </select>
                <p className="text-xs text-gray-500 mt-1">
                  The function that will be called when this webhook is triggered
                </p>
              </div>
            ) : (
              <>
                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Agent to Trigger *
                  </label>
                  <select
                    value={formData.agent_name}
                    onChange={(e) => {
                      const selectedAgent = agents?.find((a: any) => `${a.namespace}/${a.name}` === e.target.value);
                      setFormData({
                        ...formData,
                        agent_name: e.target.value,
                        path: formData.path || (selectedAgent ? selectedAgent.name : ''),
                        description: formData.description || selectedAgent?.description || '',
                      });
                    }}
                    required
                    className="input"
                  >
                    <option value="">Select an agent...</option>
                    {agents?.map((agent: any) => (
                      <option key={agent.id} value={`${agent.namespace}/${agent.name}`}>
                        {agent.namespace}/{agent.name} {agent.description ? `- ${agent.description}` : ''}
                      </option>
                    ))}
                  </select>
                  <p className="text-xs text-gray-500 mt-1">
                    The agent that will receive a message when this webhook is triggered
                  </p>
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Message Template *
                  </label>
                  <textarea
                    value={formData.message_template}
                    onChange={(e) => setFormData({ ...formData, message_template: e.target.value })}
                    placeholder={'New issue {{ issue.key }}: {{ issue.fields.summary }}'}
                    rows={4}
                    required
                    className="input font-mono text-sm"
                  />
                  <p className="text-xs text-gray-500 mt-1">
                    Jinja2 template rendered against the request payload — the result is sent to the agent as the user message
                  </p>
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Session Key Template
                  </label>
                  <input
                    type="text"
                    value={formData.session_key_template}
                    onChange={(e) => setFormData({ ...formData, session_key_template: e.target.value })}
                    placeholder={'jira-{{ issue.key }}'}
                    className="input font-mono text-sm"
                  />
                  <p className="text-xs text-gray-500 mt-1">
                    Optional Jinja2 template — events rendering the same key continue the same conversation
                  </p>
                </div>
              </>
            )}

            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">
                URL Path *
              </label>
              <div className="flex items-stretch">
                <span className="inline-flex items-center px-3 rounded-l-md border border-r-0 border-line bg-surface-0 text-gray-500 text-sm font-mono">
                  /h/
                </span>
                <input
                  type="text"
                  value={formData.path}
                  onChange={(e) => setFormData({ ...formData, path: e.target.value })}
                  placeholder="my_function"
                  pattern="^[a-zA-Z0-9_/-]+$"
                  title="Only letters, numbers, underscores, hyphens and forward slashes allowed"
                  required
                  className="input rounded-l-none flex-1"
                />
              </div>
              <p className="text-xs text-gray-500 mt-1">
                The URL path where this webhook will be accessible (will be available at /h/{formData.path || 'your-path'})
              </p>
            </div>

            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">
                HTTP Method *
              </label>
              <select
                value={formData.http_method}
                onChange={(e) => setFormData({ ...formData, http_method: e.target.value })}
                className="input"
              >
                <option value="GET">GET</option>
                <option value="POST">POST</option>
                <option value="PUT">PUT</option>
                <option value="PATCH">PATCH</option>
                <option value="DELETE">DELETE</option>
              </select>
            </div>

            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">
                Description
              </label>
              <textarea
                value={formData.description}
                onChange={(e) => setFormData({ ...formData, description: e.target.value })}
                placeholder="What does this webhook do?"
                rows={3}
                className="input"
              />
            </div>

            <div className="flex items-center">
              <input
                type="checkbox"
                id="requires_auth"
                checked={formData.requires_auth}
                onChange={(e) => setFormData({ ...formData, requires_auth: e.target.checked })}
                className="w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500"
              />
              <label htmlFor="requires_auth" className="ml-2 text-sm text-gray-300">
                Requires Authentication
              </label>
            </div>

            <div>
              <label className="block text-sm font-medium text-gray-300 mb-2">Response Mode</label>
              <div className="flex gap-4">
                <label className="flex items-center gap-2 cursor-pointer">
                  <input type="radio" name="response_mode" value="sync"
                    checked={formData.response_mode === 'sync'}
                    onChange={() => setFormData({ ...formData, response_mode: 'sync' })}
                    className="text-primary-600" />
                  <div>
                    <span className="text-sm text-gray-200">Sync</span>
                    <p className="text-xs text-gray-500">Wait for result, return in response</p>
                  </div>
                </label>
                <label className="flex items-center gap-2 cursor-pointer">
                  <input type="radio" name="response_mode" value="async"
                    checked={formData.response_mode === 'async'}
                    onChange={() => setFormData({ ...formData, response_mode: 'async' })}
                    className="text-primary-600" />
                  <div>
                    <span className="text-sm text-gray-200">Async</span>
                    <p className="text-xs text-gray-500">Return 202 immediately, run in background</p>
                  </div>
                </label>
                {formData.target_type === 'function' && (
                  <label className="flex items-center gap-2 cursor-pointer">
                    <input type="radio" name="response_mode" value="raw"
                      checked={formData.response_mode === 'raw'}
                      onChange={() => setFormData({ ...formData, response_mode: 'raw' })}
                      className="text-primary-600" />
                    <div>
                      <span className="text-sm text-gray-200">Raw</span>
                      <p className="text-xs text-gray-500">Function return value becomes the response body</p>
                    </div>
                  </label>
                )}
              </div>
            </div>

            <div className="border border-line-soft rounded-lg p-4 space-y-3">
              <div className="flex items-center justify-between">
                <label className="text-sm font-medium text-gray-300">Deduplication</label>
                <input type="checkbox"
                  checked={formData.dedup_enabled}
                  onChange={(e) => setFormData({ ...formData, dedup_enabled: e.target.checked })}
                  className="w-4 h-4 text-primary-600 border-line rounded focus:ring-primary-500" />
              </div>
              {formData.dedup_enabled && (
                <div className="space-y-3">
                  <div>
                    <label className="block text-xs text-gray-400 mb-1">Key</label>
                    <input type="text"
                      value={formData.dedup_key}
                      onChange={(e) => setFormData({ ...formData, dedup_key: e.target.value })}
                      placeholder="$.event.client_msg_id or header:X-Idempotency-Key"
                      className="input text-sm" />
                    <p className="text-xs text-gray-600 mt-1">JSONPath expression (body) or header:Name</p>
                  </div>
                  <div>
                    <label className="block text-xs text-gray-400 mb-1">TTL (seconds)</label>
                    <input type="number"
                      value={formData.dedup_ttl}
                      onChange={(e) => setFormData({ ...formData, dedup_ttl: parseInt(e.target.value) || 300 })}
                      min={1} max={86400}
                      className="input text-sm !w-32" />
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Default Values */}
        <div className="card">
          <h2 className="text-lg font-semibold text-gray-100 mb-4">Default Input Values</h2>
          <p className="text-sm text-gray-400 mb-4">
            Provide default values that will be merged with incoming request data when the function is executed.
          </p>
          <div className="space-y-2 mb-4">
            <div className="flex space-x-2">
              <input
                type="text"
                value={defaultKey}
                onChange={(e) => setDefaultKey(e.target.value)}
                placeholder="Parameter name"
                className="input flex-1"
              />
              <input
                type="text"
                value={defaultValue}
                onChange={(e) => setDefaultValue(e.target.value)}
                placeholder="Value (JSON or string)"
                className="input flex-1"
              />
              <button
                type="button"
                onClick={addDefaultValue}
                className="btn btn-secondary"
              >
                Add
              </button>
            </div>
          </div>
          {Object.keys(formData.default_values).length > 0 && (
            <div className="space-y-2">
              {Object.entries(formData.default_values).map(([key, value]) => (
                <div
                  key={key}
                  className="flex items-center justify-between p-3 bg-surface-0 rounded"
                >
                  <div className="flex-1">
                    <span className="font-mono text-sm font-medium">{key}</span>
                    <span className="text-gray-500 mx-2">:</span>
                    <span className="font-mono text-sm">{JSON.stringify(value)}</span>
                  </div>
                  <button
                    type="button"
                    onClick={() => removeDefaultValue(key)}
                    className="text-red-600 hover:text-red-400 text-sm"
                  >
                    Remove
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        {saveMutation.isError && (
          <div className="p-4 bg-red-900/20 border border-red-800/30 rounded-lg text-sm text-red-400">
            {getApiErrorMessage(saveMutation.error, 'Failed to save webhook. Please check your configuration.')}
          </div>
        )}

        {saveMutation.isSuccess && (
          <div className="p-4 bg-green-900/20 border border-green-800/30 rounded-lg text-sm text-green-400">
            Webhook saved successfully!
          </div>
        )}
        </fieldset>
      </form>

    </div>
  );
}
