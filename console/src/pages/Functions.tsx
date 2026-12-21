import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { apiClient } from '../lib/api';
import { packageOf, packageOwnedHint } from '../lib/packageOwnership';
import { Code, Plus, Trash2, Edit2, PackageOpen, ChevronDown, ChevronRight, Search, Filter, Upload, Play, X } from 'lucide-react';
import { useState, useMemo } from 'react';
import { Link } from 'react-router-dom';
import { SchemaFormField } from '../components/SchemaFormField';
import { useAuth } from '../lib/auth-context';

export function Functions() {
  const queryClient = useQueryClient();
  const { instanceInfo } = useAuth();
  // Absent flag (older backend) = enabled; only an explicit false greys out.
  const codeExecutionEnabled = instanceInfo?.features?.code_execution !== false;
  const [showDependencyModal, setShowDependencyModal] = useState(false);
  const [dependencyName, setDependencyName] = useState('');
  const [dependencyVersion, setDependencyVersion] = useState('');
  const [expandedFunctions, setExpandedFunctions] = useState<Set<string>>(new Set());
  const [searchFilter, setSearchFilter] = useState('');
  const [showExecuteModal, setShowExecuteModal] = useState(false);
  const [executeFunc, setExecuteFunc] = useState<any>(null);
  const [executeInputParams, setExecuteInputParams] = useState<Record<string, any>>({});
  const [executeResult, setExecuteResult] = useState<any>(null);

  const { data: functions, isLoading } = useQuery({
    queryKey: ['functions'],
    queryFn: () => apiClient.listFunctions(),
    retry: false,
  });

  const { data: dependencies } = useQuery({
    queryKey: ['dependencies'],
    queryFn: () => apiClient.listDependencies(),
    retry: false,
  });

  const { data: collections } = useQuery({
    queryKey: ['collections'],
    queryFn: () => apiClient.listCollections(),
    retry: false,
  });

  // Build lookup: function identifier -> collection trigger roles
  const functionTriggerRoles = useMemo(() => {
    const roles: Record<string, { contentFilter: string[]; postUpload: string[] }> = {};
    if (!collections) return roles;
    for (const coll of collections) {
      const collName = `${coll.namespace}/${coll.name}`;
      if (coll.content_filter_function) {
        if (!roles[coll.content_filter_function]) roles[coll.content_filter_function] = { contentFilter: [], postUpload: [] };
        roles[coll.content_filter_function].contentFilter.push(collName);
      }
      if (coll.post_upload_function) {
        if (!roles[coll.post_upload_function]) roles[coll.post_upload_function] = { contentFilter: [], postUpload: [] };
        roles[coll.post_upload_function].postUpload.push(collName);
      }
    }
    return roles;
  }, [collections]);

  const deleteMutation = useMutation({
    mutationFn: ({ namespace, name }: { namespace: string; name: string }) => apiClient.deleteFunction(namespace, name),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['functions'] });
    },
  });

  const installDependencyMutation = useMutation({
    mutationFn: (data: any) => apiClient.installDependency(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['dependencies'] });
      setShowDependencyModal(false);
      setDependencyName('');
    },
  });

  const deleteDependencyMutation = useMutation({
    mutationFn: (dependencyId: string) => apiClient.deleteDependency(dependencyId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['dependencies'] });
    },
  });

  const reloadWorkersMutation = useMutation({
    mutationFn: () => apiClient.reloadWorkers(),
  });

  const executeMutation = useMutation({
    mutationFn: ({ namespace, name, input }: { namespace: string; name: string; input: any }) =>
      apiClient.executeFunction(namespace, name, input),
    onSuccess: (data: any) => {
      setExecuteResult(data);
    },
    onError: (error: any) => {
      setExecuteResult({ status: 'error', error: error?.response?.data?.detail || 'Function execution failed' });
    },
  });

  const handleExecute = (func: any) => {
    const inputSchema = func.input_schema;
    const hasInputParams = inputSchema?.properties && Object.keys(inputSchema.properties).length > 0;
    setExecuteResult(null);

    if (hasInputParams) {
      setExecuteFunc(func);
      setExecuteInputParams({});
      setShowExecuteModal(true);
    } else {
      // Open modal immediately to show output
      setExecuteFunc(func);
      setExecuteInputParams({});
      setShowExecuteModal(true);
      executeMutation.mutate({ namespace: func.namespace, name: func.name, input: {} });
    }
  };

  const handleExecuteModalSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!executeFunc) return;
    setExecuteResult(null);
    executeMutation.mutate({
      namespace: executeFunc.namespace,
      name: executeFunc.name,
      input: executeInputParams,
    });
  };

  const closeExecuteModal = () => {
    setShowExecuteModal(false);
    setExecuteFunc(null);
    setExecuteInputParams({});
    setExecuteResult(null);
  };

  const handleInstallDependency = (e: React.FormEvent) => {
    e.preventDefault();
    if (dependencyName.trim()) {
      installDependencyMutation.mutate({
        package_name: dependencyName.trim(),
        version: dependencyVersion.trim() || undefined,
      });
      setDependencyVersion('');
    }
  };

  const toggleFunctionExpanded = (funcId: string) => {
    const newExpanded = new Set(expandedFunctions);
    if (newExpanded.has(funcId)) {
      newExpanded.delete(funcId);
    } else {
      newExpanded.add(funcId);
    }
    setExpandedFunctions(newExpanded);
  };

  // Filter functions based on search
  const filteredFunctions = useMemo(() => {
    if (!functions) return [];
    if (!searchFilter.trim()) return functions;

    const search = searchFilter.toLowerCase();
    return functions.filter((func: any) =>
      `${func.namespace}/${func.name}`.toLowerCase().includes(search) ||
      func.description?.toLowerCase().includes(search)
    );
  }, [functions, searchFilter]);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-bold text-gray-100">Functions</h1>
          <p className="text-gray-400 mt-1">Create and manage Python functions</p>
        </div>
        <div className="flex space-x-3">
          <button
            onClick={() => setShowDependencyModal(true)}
            className="btn btn-secondary flex items-center"
          >
            <PackageOpen className="w-5 h-5 mr-2" />
            Dependencies
          </button>
          <Link
            to="/functions/new/new"
            className={`btn btn-primary flex items-center ${!codeExecutionEnabled ? 'opacity-40 pointer-events-none' : ''}`}
            aria-disabled={!codeExecutionEnabled}
          >
            <Plus className="w-5 h-5 mr-2" />
            New Function
          </Link>
        </div>
      </div>

      {!codeExecutionEnabled && (
        <div className="px-4 py-3 rounded-md bg-yellow-900/20 border border-yellow-800/30 text-sm text-yellow-400">
          Code execution is disabled on this deployment
          (<span className="font-mono">CODE_EXECUTION_ENABLED=false</span>).
          Functions can be viewed but not created or executed.
        </div>
      )}

      {/* Search Bar */}
      {functions && functions.length > 0 && (
        <div className="relative">
          <Search className="absolute left-3 top-1/2 transform -translate-y-1/2 w-5 h-5 text-gray-500 pointer-events-none" />
          <input
            type="text"
            value={searchFilter}
            onChange={(e) => setSearchFilter(e.target.value)}
            placeholder="Search functions by name, namespace, or description..."
            className="input w-full !pl-11"
          />
        </div>
      )}

      {/* Dependencies Section */}
      {dependencies && dependencies.length > 0 && (
        <div className="card bg-surface-0">
          <div className="flex items-center justify-between mb-2">
            <h3 className="text-sm font-medium text-gray-300">Installed Dependencies ({dependencies.length})</h3>
            <button
              onClick={() => reloadWorkersMutation.mutate()}
              disabled={reloadWorkersMutation.isPending}
              className="btn btn-secondary text-xs py-1 px-3"
            >
              {reloadWorkersMutation.isPending ? 'Reloading...' : 'Reload Workers'}
            </button>
          </div>
          <div className="flex flex-wrap gap-2">
            {dependencies.map((dep: any) => (
              <div key={dep.id} className="flex items-center bg-surface-1 px-3 py-1 rounded border border-line-soft">
                <span className="text-sm font-mono">{dep.package_name}</span>
                <span className="text-xs text-gray-500 ml-2">{dep.version}</span>
                <button
                  onClick={() => deleteDependencyMutation.mutate(dep.id)}
                  className="ml-2 text-red-600 hover:text-red-400 disabled:opacity-40 disabled:cursor-not-allowed"
                  disabled={deleteDependencyMutation.isPending || !!packageOf(dep)}
                  title={packageOf(dep) ? packageOwnedHint(packageOf(dep)!) : 'Remove'}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
          {reloadWorkersMutation.isSuccess && (
            <div className="mt-2 text-sm text-green-600">Workers reloaded successfully</div>
          )}
          {reloadWorkersMutation.isError && (
            <div className="mt-2 text-sm text-red-600">Failed to reload workers</div>
          )}
        </div>
      )}

      {/* Functions List */}
      {isLoading ? (
        <div className="text-center py-12">
          <div className="inline-block animate-spin rounded-full h-8 w-8 border-b-2 border-primary-600"></div>
        </div>
      ) : filteredFunctions && filteredFunctions.length > 0 ? (
        <div className="space-y-3">
          {filteredFunctions.map((func: any) => {
            const isExpanded = expandedFunctions.has(func.id);
            const triggerRoles = functionTriggerRoles[`${func.namespace}/${func.name}`];
            return (
              <div key={func.id} className="card">
                <div className="flex items-center gap-4">
                  {/* Icon */}
                  <div className="flex-shrink-0">
                    {func.icon_url ? (
                      <img src={func.icon_url} alt="" className="w-8 h-8 rounded-lg object-cover" />
                    ) : (
                      <Code className="w-8 h-8 text-gray-500" />
                    )}
                  </div>
                  <button
                    onClick={() => toggleFunctionExpanded(func.id)}
                    className="flex-shrink-0 text-gray-500 hover:text-gray-400 transition-colors"
                    title={isExpanded ? "Hide code" : "Show code"}
                  >
                    {isExpanded ? <ChevronDown className="w-5 h-5" /> : <ChevronRight className="w-5 h-5" />}
                  </button>

                  {/* Info */}
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2 flex-wrap">
                      <h3 className="font-semibold text-gray-100 truncate">
                        <span className="text-gray-500">{func.namespace}/</span>{func.name}
                      </h3>
                      {func.shared_pool && (
                        <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-blue-900/30 text-blue-300 flex-shrink-0">
                          Shared
                        </span>
                      )}
                      {func.requires_approval && (
                        <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-yellow-900/30 text-yellow-300 flex-shrink-0">
                          Requires Approval
                        </span>
                      )}
                      {triggerRoles?.contentFilter.length > 0 && (
                        <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-orange-900/30 text-orange-300 flex-shrink-0" title={`Content filter for: ${triggerRoles.contentFilter.join(', ')}`}>
                          <Filter className="w-3 h-3 mr-1" />
                          Content Filter
                        </span>
                      )}
                      {triggerRoles?.postUpload.length > 0 && (
                        <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-green-900/30 text-green-300 flex-shrink-0" title={`Post-upload for: ${triggerRoles.postUpload.join(', ')}`}>
                          <Upload className="w-3 h-3 mr-1" />
                          Post-Upload
                        </span>
                      )}
                    </div>
                    <p className="text-sm text-gray-400 truncate mt-0.5">{func.description || 'No description'}</p>
                    <div className="flex flex-wrap gap-x-3 gap-y-1 mt-1">
                      <span className="text-xs text-gray-500">
                        Created {new Date(func.created_at).toLocaleDateString()}
                      </span>
                    </div>
                  </div>

                  {/* Actions */}
                  <div className="flex items-center gap-1 flex-shrink-0">
                    <button
                      onClick={() => handleExecute(func)}
                      disabled={executeMutation.isPending || !codeExecutionEnabled}
                      className="inline-flex items-center px-3 py-1.5 text-sm font-medium text-green-400 bg-green-900/20 hover:bg-green-900/30 rounded-md transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                      title={codeExecutionEnabled ? 'Execute function' : 'Code execution is disabled on this deployment (CODE_EXECUTION_ENABLED=false)'}
                    >
                      <Play className="w-4 h-4 mr-1.5" />
                      Run
                    </button>
                    <Link
                      to={`/functions/${func.namespace}/${func.name}`}
                      className="p-2 text-gray-500 hover:text-primary-600 hover:bg-hover-strong rounded-md transition-colors"
                      title="Edit"
                    >
                      <Edit2 className="w-4 h-4" />
                    </Link>
                    <button
                      onClick={() => {
                        if (confirm('Are you sure you want to delete this function?')) {
                          deleteMutation.mutate({ namespace: func.namespace, name: func.name });
                        }
                      }}
                      className="p-2 text-gray-500 hover:text-red-600 hover:bg-hover-strong rounded-md transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                      disabled={deleteMutation.isPending || !!packageOf(func)}
                      title={packageOf(func) ? packageOwnedHint(packageOf(func)!) : 'Delete'}
                    >
                      <Trash2 className="w-4 h-4" />
                    </button>
                  </div>
                </div>

                {/* Expandable Code Section */}
                {isExpanded && (
                  <div className="mt-4 bg-gray-900 rounded-lg p-4 overflow-x-auto">
                    <pre className="text-sm text-gray-100 font-mono">{func.code}</pre>
                  </div>
                )}
              </div>
            );
          })}
          {searchFilter && filteredFunctions.length === 0 && (
            <div className="text-center py-8 text-gray-500">No functions match your search</div>
          )}
        </div>
      ) : (
        <div className="text-center py-12 card">
          <Code className="w-16 h-16 text-gray-500 mx-auto mb-4" />
          <h3 className="text-lg font-medium text-gray-100 mb-2">No functions yet</h3>
          <p className="text-gray-400 mb-4">Create Python functions to extend your AI capabilities</p>
          {codeExecutionEnabled && (
            <Link to="/functions/new/new" className="btn btn-primary">
              <Plus className="w-5 h-5 mr-2 inline" />
              Create Function
            </Link>
          )}
        </div>
      )}

      {/* Execute Function Modal */}
      {showExecuteModal && executeFunc && (
        <div className="fixed inset-0 backdrop-blur-sm flex items-center justify-center z-50 p-4">
          <div className="bg-surface-1 rounded-lg max-w-lg w-full p-6 max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between mb-4">
              <div>
                <h2 className="text-xl font-semibold text-gray-100">Execute Function</h2>
                <p className="text-sm text-gray-500 font-mono">{executeFunc.namespace}/{executeFunc.name}</p>
              </div>
              <button onClick={closeExecuteModal} className="p-1 text-gray-500 hover:text-gray-400">
                <X className="w-5 h-5" />
              </button>
            </div>

            {/* Input form (only show if function has input_schema and no result yet) */}
            {!executeResult && !executeMutation.isPending && (() => {
              const inputSchema = executeFunc.input_schema;
              const hasInputParams = inputSchema?.properties && Object.keys(inputSchema.properties).length > 0;
              if (!hasInputParams) return null;

              const properties = inputSchema?.properties || {};
              const requiredFields = inputSchema?.required || [];

              return (
                <form onSubmit={handleExecuteModalSubmit} className="space-y-4">
                  {Object.entries(properties).map(([key, prop]: [string, any]) => (
                    <SchemaFormField
                      key={key}
                      name={key}
                      schema={prop}
                      value={executeInputParams[key]}
                      onChange={(value) => setExecuteInputParams({ ...executeInputParams, [key]: value })}
                      required={requiredFields.includes(key)}
                    />
                  ))}
                  <div className="flex items-center justify-between pt-4">
                    <Link
                      to="/functions/execute"
                      className="text-sm text-primary-600 hover:text-primary-700"
                      onClick={closeExecuteModal}
                    >
                      Open full executor
                    </Link>
                    <button type="submit" className="btn btn-primary">
                      Execute
                    </button>
                  </div>
                </form>
              );
            })()}

            {/* Loading state */}
            {executeMutation.isPending && (
              <div className="flex items-center justify-center py-8">
                <div className="inline-block animate-spin rounded-full h-6 w-6 border-b-2 border-primary-600 mr-3"></div>
                <span className="text-gray-400">Executing...</span>
              </div>
            )}

            {/* Result */}
            {executeResult && (
              <div className="space-y-3">
                <div className={`inline-flex items-center px-2.5 py-1 rounded text-sm font-medium ${
                  executeResult.status === 'success'
                    ? 'bg-green-900/30 text-green-400'
                    : 'bg-red-900/30 text-red-400'
                }`}>
                  {executeResult.status === 'success' ? 'Success' : 'Error'}
                </div>

                {executeResult.execution_id && (
                  <p className="text-xs text-gray-500 font-mono">Execution: {executeResult.execution_id}</p>
                )}

                {/* Output */}
                <div className="bg-gray-900 rounded-lg p-4 overflow-x-auto max-h-80">
                  <pre className="text-sm text-gray-100 font-mono whitespace-pre-wrap break-words">
                    {executeResult.error
                      ? executeResult.error
                      : JSON.stringify(executeResult.result, null, 2)}
                  </pre>
                </div>

                <div className="flex items-center justify-between pt-2">
                  <Link
                    to="/functions/execute"
                    className="text-sm text-primary-600 hover:text-primary-700"
                    onClick={closeExecuteModal}
                  >
                    Open full executor
                  </Link>
                  <div className="flex gap-2">
                    <button
                      onClick={() => {
                        setExecuteResult(null);
                        executeMutation.reset();
                      }}
                      className="btn btn-secondary text-sm"
                    >
                      Run Again
                    </button>
                    <button onClick={closeExecuteModal} className="btn btn-primary text-sm">
                      Done
                    </button>
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* Dependency Management Modal */}
      {showDependencyModal && (
        <div className="fixed inset-0 backdrop-blur-sm flex items-center justify-center z-50 p-4">
          <div className="bg-surface-1 rounded-lg max-w-2xl w-full p-6">
            <h2 className="text-xl font-semibold text-gray-100 mb-4">Manage Dependencies</h2>

            <form onSubmit={handleInstallDependency} className="mb-6">
              <label htmlFor="dependency" className="block text-sm font-medium text-gray-300 mb-2">
                Install Dependency
              </label>
              <div className="space-y-2">
                <input
                  id="dependency"
                  type="text"
                  value={dependencyName}
                  onChange={(e) => setDependencyName(e.target.value)}
                  placeholder="Package name (e.g. pandas)"
                  className="input w-full"
                />
                <div className="flex space-x-2">
                  <input
                    type="text"
                    value={dependencyVersion}
                    onChange={(e) => setDependencyVersion(e.target.value)}
                    placeholder="Version constraint (optional, e.g. 2.0.0 or >=1.5)"
                    className="input flex-1"
                  />
                  <button
                    type="submit"
                    className="btn btn-primary shrink-0"
                    disabled={installDependencyMutation.isPending || !dependencyName.trim()}
                  >
                    {installDependencyMutation.isPending ? 'Installing...' : 'Install'}
                  </button>
                </div>
              </div>
            </form>

            <div className="border-t border-line-soft pt-4">
              <h3 className="text-sm font-medium text-gray-300 mb-3">Installed Dependencies</h3>
              {dependencies && dependencies.length > 0 ? (
                <div className="space-y-2 max-h-64 overflow-y-auto">
                  {dependencies.map((dep: any) => (
                    <div key={dep.id} className="flex items-center justify-between p-2 bg-surface-0 rounded">
                      <div>
                        <span className="font-mono text-sm">{dep.package_name}</span>
                        {dep.version && <span className="text-xs text-gray-500 ml-2">=={dep.version}</span>}
                      </div>
                      <button
                        onClick={() => deleteDependencyMutation.mutate(dep.id)}
                        className="text-red-600 hover:text-red-400 text-sm"
                        disabled={deleteDependencyMutation.isPending}
                      >
                        Uninstall
                      </button>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-sm text-gray-500">No dependencies installed</p>
              )}
            </div>

            <div className="flex justify-end mt-6">
              <button
                onClick={() => setShowDependencyModal(false)}
                className="btn btn-secondary"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

    </div>
  );
}
