import axios, { type AxiosInstance, type AxiosRequestConfig } from 'axios';
import { chatListParams, type ChatListFilter, type ChatListPage } from './chatPages';
import { configApplyBody, type ConfigApplyOptions, type ConfigApplyResponse } from './configApply';
import { usageCallsParams, type UsageCallsOptions } from './usage';
import type { APIKeyUpdate } from './apiKeyEdit';
import type { Overlay, OverlayTargetInfo } from './overlays';
import type {
  AdminCreateResetLinkResponse,
  RetentionPreview,
  RetentionStatus,
  ConfigRestoreResult,
  ConfigRevision,
  ChangePasswordRequest,
  InstanceInfo,
  LoginRequest,
  LoginResponse,
  OTPVerifyRequest,
  OTPVerifyResponse,
  ResetPasswordRequest,
  SetupLinkCompleteResponse,
  SetupLinkExchangeResponse,
  User,
  UserCreate,
  APIKey,
  APIKeyCreate,
  APIKeyCreatedResponse,
  Chat,
  ChatCreate,
  ChatUpdate,
  ChatWithMessages,
  Message,
  MessageSendRequest,
  PendingInputAnswerResponse,
  PendingInputResponse,
  ToolApprovalRequest,
  ToolApprovalResponse,
  Agent,
  AgentCreate,
  AgentUpdate,
  Role,
  RoleCreate,
  UserRole,
  RolePermission,
  RolePermissionUpdate,
  Function,
  FunctionCreate,
  FunctionUpdate,
  Webhook,
  WebhookCreate,
  WebhookUpdate,
  LLMProvider,
  LLMProviderCreate,
  LLMProviderUpdate,
  Template,
  TemplateCreate,
  TemplateUpdate,
  TemplateRenderResponse,
  Skill,
  SkillCreate,
  SkillUpdate,
  Component,
  ComponentCreate,
  ComponentShare,
  ComponentShareCreate,
  SharedComponent,
  ComponentUpdate,
  Collection,
  CollectionCreate,
  CollectionUpdate,
  FileInfo,
  FileWithVersions,
  FileUploadRequest,
  FileDownloadResponse,
  FileSearchRequest,
  FileSearchResult,
  Manifest,
  ManifestCreate,
  ManifestUpdate,
  ManifestStatus,
  DatabaseConnection,
  DatabaseConnectionCreate,
  DatabaseConnectionUpdate,
  DatabaseConnectionTestResponse,
  SchemaInfo,
  DbTableInfo,
  DbTableDetail,
  DbViewInfo,
  BrowseRowsResponse,
  FilterCondition,
  CreateTableRequest,
  AlterTableRequest,
  CreateViewRequest,
  AnnotationItem,
  Query,
  QueryCreate,
  QueryUpdate,
  QueryExecuteResponse,
  Pipeline,
  PipelineCreate,
  PipelineUpdate,
  PipelineRun,
  PipelineRunOutcome,
  PipelineUserState,
  WorkbenchFile,
  WorkbenchFileContent,
  InstalledPackage,
  PackageSource,
  PackageInstallOptions,
  PackageRepository,
  PackageRepositoryCreate,
  PackageRepositoryUpdate,
  IdentityProvider,
  IdentityProviderCreate,
  IdentityProviderUpdate,
  SsoProvider,
  SsoExchangeResponse,
  PackageCatalogEntry,
  UsageCallsPage,
  UsageDimension,
  UsageFilters,
  UsageSummary,
  UsageTimeseries,
  Ratecard,
} from '../types';

/** Request config whose listed error statuses don't raise the global error
 * toast, because the caller shows them in place (e.g. a 403 explained on
 * the page). */
type QuietRequestConfig = AxiosRequestConfig & { quietStatuses?: number[] };

/** The System page's polled endpoints: a failing backend shows in place on
 * the page (and the page polls slower), not as a toast every few seconds. */
const SYSTEM_POLL_QUIET = { quietStatuses: [500, 502, 503, 504] } as QuietRequestConfig;

// Auto-detect API base URL based on environment.
// - VITE_API_URL overrides (point a dev console at any backend)
// - localhost on the console's own ports (Vite dev, nginx :51245) → the
//   conventional backend at :8000
// - localhost on ANY OTHER port → same origin: the backend itself served
//   the console (lite profile, kubectl port-forward). Blanket-routing all
//   of localhost to :8000 sent a lite console's API calls to whatever
//   other instance held that port — silently the wrong deployment.
// - real domains → same hostname, default port (console may sit on its
//   own port behind Caddy while the API is on 443)
const CONSOLE_OWN_PORTS = ['51245', ''];
export const API_BASE_URL = import.meta.env.VITE_API_URL
  ? import.meta.env.VITE_API_URL
  : window.location.hostname === 'localhost'
    ? (import.meta.env.DEV || CONSOLE_OWN_PORTS.includes(window.location.port)
        ? 'http://localhost:8000'
        : window.location.origin)
    : `${window.location.protocol}//${window.location.hostname}`;

/**
 * Build a component render URL using a signed render token.
 * Follows the same pattern as file serve tokens - purpose-scoped, short-lived JWTs
 * that allow iframe access without Authorization headers.
 */
/** iframe sandbox for rendered components: scripts run, but in an opaque
 * origin, so the component's code can't reach the console or its storage. */
export const COMPONENT_SANDBOX = 'allow-scripts allow-forms allow-popups allow-modals allow-downloads';

export function getComponentRenderUrl(renderToken: string, namespace: string, name: string, input?: Record<string, unknown>): string {
  const params = new URLSearchParams();
  params.set('token', renderToken);
  if (input) params.set('input', JSON.stringify(input));
  // Render plain, in the console's own light/dark mode.
  const theme = document.documentElement.dataset.colorMode;
  if (theme === 'light' || theme === 'dark') params.set('theme', theme);
  return `${API_BASE_URL}/components/${namespace}/${name}/render?${params.toString()}`;
}

const CONFIG_API_BASE_URL = `${API_BASE_URL}/api/v1`;
const RUNTIME_API_BASE_URL = API_BASE_URL;

/** Client-side ceiling on one file upload. Above the server's content
 * filter timeout (CONTENT_FILTER_TIMEOUT_SECONDS, 60s by default) so a slow
 * filter surfaces as the server's own message; this only catches a request
 * that never answers at all. */
const UPLOAD_TIMEOUT_MS = 90_000;

/** Encode a workbench path for a URL: each segment percent-encoded so
 * reserved characters (#, ?, %) in filenames survive, slashes preserved. */
function encodeWorkbenchPath(path: string): string {
  return path.split('/').map(encodeURIComponent).join('/');
}

class APIClient {
  private configClient: AxiosInstance;  // For management/config APIs
  private runtimeClient: AxiosInstance; // For runtime agent operations
  private errorHandler: ((message: string) => void) | null = null;
  private isRefreshing = false;
  private failedQueue: Array<{
    resolve: (value?: any) => void;
    reject: (reason?: any) => void;
  }> = [];

  constructor() {
    // Config/Management API client
    this.configClient = axios.create({
      baseURL: CONFIG_API_BASE_URL,
      headers: {
        'Content-Type': 'application/json',
      },
    });

    // Runtime API client
    this.runtimeClient = axios.create({
      baseURL: RUNTIME_API_BASE_URL,
      headers: {
        'Content-Type': 'application/json',
      },
    });

    // Add interceptors to both clients
    [this.configClient, this.runtimeClient].forEach(client => {
      this.setupInterceptors(client);
    });
  }

  private setupInterceptors(client: AxiosInstance) {
    // Add auth token interceptor
    client.interceptors.request.use((config) => {
      const token = localStorage.getItem('auth_token');
      if (token) {
        config.headers.Authorization = `Bearer ${token}`;
      }
      return config;
    });

    // Add error interceptor for 401 and detailed error messages
    client.interceptors.response.use(
      (response) => response,
      async (error) => {
        const originalRequest = error.config;

        // Handle 401 errors with token refresh
        if (error.response?.status === 401 && !originalRequest._retry) {
          if (this.isRefreshing) {
            // Wait for refresh to complete, then retry
            return new Promise((resolve, reject) => {
              this.failedQueue.push({ resolve, reject });
            })
              .then(() => client(originalRequest))
              .catch((err) => Promise.reject(err));
          }

          originalRequest._retry = true;
          this.isRefreshing = true;

          const refreshToken = localStorage.getItem('refresh_token');

          if (!refreshToken) {
            this.clearAuthAndRedirect();
            return Promise.reject(error);
          }

          try {
            // Attempt to refresh the token (use runtime API)
            const response = await axios.post(`${API_BASE_URL}/auth/refresh`, {
              refresh_token: refreshToken,
            });

            const { access_token } = response.data;
            localStorage.setItem('auth_token', access_token);

            // Retry all queued requests
            this.processQueue(null);

            // Retry the original request
            originalRequest.headers.Authorization = `Bearer ${access_token}`;
            return client(originalRequest);
          } catch (refreshError) {
            // Refresh failed, clear auth and redirect
            this.processQueue(refreshError);
            this.clearAuthAndRedirect();
            return Promise.reject(refreshError);
          } finally {
            this.isRefreshing = false;
          }
        }

        // Enhance error with detailed message from response
        let errorMessage = error.message;
        if (error.response?.data) {
          const detail = error.response.data.detail || error.response.data.message;
          if (detail) {
            errorMessage = typeof detail === 'string'
              ? detail
              : typeof detail?.message === 'string'
                ? detail.message  // a structured detail (e.g. 409 with required_by) carries its own message
                : JSON.stringify(detail, null, 2);
          } else {
            // Include the entire response body if no detail field
            errorMessage = `${error.message}\n\nResponse: ${JSON.stringify(error.response.data, null, 2)}`;
          }
          error.message = errorMessage;
        }

        // Show error toast notification (except for 401 which is handled above,
        // and statuses the caller explains in place: QuietRequestConfig)
        const quietStatuses = (originalRequest as QuietRequestConfig | undefined)?.quietStatuses;
        if (
          error.response?.status !== 401 &&
          !quietStatuses?.includes(error.response?.status) &&
          this.errorHandler
        ) {
          this.errorHandler(errorMessage);
        }

        return Promise.reject(error);
      }
    );
  }

  private processQueue(error: any) {
    this.failedQueue.forEach((prom) => {
      if (error) {
        prom.reject(error);
      } else {
        prom.resolve();
      }
    });
    this.failedQueue = [];
  }

  private clearAuthAndRedirect() {
    localStorage.removeItem('auth_token');
    localStorage.removeItem('refresh_token');
    localStorage.removeItem('user');
    window.location.href = `${import.meta.env.BASE_URL}login`;
  }

  setErrorHandler(handler: (message: string) => void) {
    this.errorHandler = handler;
  }

  // Instance info (unauthenticated discovery)
  async getInstanceInfo(): Promise<InstanceInfo> {
    const response = await this.runtimeClient.get('/info');
    return response.data;
  }

  // Authentication (Runtime API)
  async login(data: LoginRequest): Promise<LoginResponse> {
    const response = await this.runtimeClient.post('/auth/login', data);
    return response.data;
  }

  async verifyOTP(data: OTPVerifyRequest): Promise<OTPVerifyResponse> {
    const response = await this.runtimeClient.post('/auth/verify-otp', data);
    return response.data;
  }

  async getCurrentUser(): Promise<User> {
    const response = await this.runtimeClient.get('/auth/me');
    return response.data;
  }

  async refreshToken(refreshToken: string): Promise<{ access_token: string; expires_in: number }> {
    const response = await this.runtimeClient.post('/auth/refresh', { refresh_token: refreshToken });
    return response.data;
  }

  async logout(refreshToken: string): Promise<void> {
    await this.runtimeClient.post('/auth/logout', { refresh_token: refreshToken });
  }

  async changePassword(data: ChangePasswordRequest): Promise<void> {
    await this.runtimeClient.post('/auth/change-password', data);
  }

  async redeemPasswordReset(data: ResetPasswordRequest): Promise<void> {
    await this.runtimeClient.post('/auth/password-reset', data);
  }

  /** Spend a setup link's token for a short-lived setup session. */
  async exchangeSetupLink(token: string): Promise<SetupLinkExchangeResponse> {
    const response = await this.runtimeClient.post(
      '/auth/setup-link/exchange',
      { token },
      { quietStatuses: [400, 403, 422, 429] } as QuietRequestConfig,
    );
    return response.data;
  }

  /** Set the password with a setup session, then sign in per AUTH_MODE. */
  async completeSetupLink(setupToken: string, newPassword: string): Promise<SetupLinkCompleteResponse> {
    const response = await this.runtimeClient.post(
      '/auth/setup-link/complete',
      { setup_token: setupToken, new_password: newPassword },
      { quietStatuses: [400, 403, 422, 429, 503] } as QuietRequestConfig,
    );
    return response.data;
  }

  async adminCreatePasswordResetLink(userId: string): Promise<AdminCreateResetLinkResponse> {
    const response = await this.configClient.post(`/users/${userId}/password-reset`);
    return response.data;
  }

  // API Keys
  async listAPIKeys(): Promise<APIKey[]> {
    const response = await this.configClient.get('/api-keys');
    return response.data;
  }

  async createAPIKey(data: APIKeyCreate): Promise<APIKeyCreatedResponse> {
    const response = await this.configClient.post('/api-keys', data);
    return response.data;
  }

  async revokeAPIKey(keyId: string): Promise<void> {
    await this.configClient.delete(`/api-keys/${keyId}`);
  }

  /** Edit a key in place (no rotation): send only what changed. */
  async updateAPIKey(keyId: string, data: APIKeyUpdate): Promise<APIKey> {
    const response = await this.configClient.patch(`/api-keys/${keyId}`, data);
    return response.data;
  }

  // Chats (Runtime API)
  /** One page of the caller's chats, newest first; `nextCursor` is null on the last page. */
  async listChatsPage(
    options: Partial<ChatListFilter> & { limit: number; cursor?: string | null },
  ): Promise<ChatListPage<Chat>> {
    const response = await this.runtimeClient.get('/chats', { params: chatListParams(options) });
    return { chats: response.data, nextCursor: response.headers['x-next-cursor'] || null };
  }

  async getChat(chatId: string): Promise<ChatWithMessages> {
    const response = await this.runtimeClient.get(`/chats/${chatId}`);
    return response.data;
  }

  async createChatWithAgent(namespace: string, name: string, data: ChatCreate): Promise<Chat> {
    const response = await this.runtimeClient.post(`/agents/${namespace}/${name}/chats`, data);
    return response.data;
  }

  async updateChat(chatId: string, data: ChatUpdate): Promise<Chat> {
    const response = await this.runtimeClient.put(`/chats/${chatId}`, data);
    return response.data;
  }

  async deleteChat(chatId: string): Promise<void> {
    await this.runtimeClient.delete(`/chats/${chatId}`);
  }

  async sendMessage(chatId: string, data: MessageSendRequest): Promise<Message> {
    const response = await this.runtimeClient.post(`/chats/${chatId}/messages`, data);
    return response.data;
  }

  /** Stop the chat's running agent loop at its next step (cooperative). */
  async interruptChat(chatId: string): Promise<{ interrupted: boolean; was_running: boolean }> {
    const response = await this.runtimeClient.post(`/chats/${chatId}/interrupt`);
    return response.data;
  }

  /** Decide an asked tool call. `resume` is "waiting" until the round's last
   *  decision; the resuming one returns the stream channel to follow. */
  async approveToolCall(
    chatId: string,
    toolCallId: string,
    data: ToolApprovalRequest,
  ): Promise<ToolApprovalResponse> {
    const response = await this.runtimeClient.post(
      `/chats/${chatId}/approve-tool/${encodeURIComponent(toolCallId)}`,
      data,
    );
    return response.data;
  }

  /** The ask_user questions the chat is suspended on. */
  async listPendingInputs(chatId: string): Promise<PendingInputResponse[]> {
    const response = await this.runtimeClient.get(`/chats/${chatId}/pending-input`);
    return response.data;
  }

  /** Answer an ask_user question; the answer becomes the call's tool result. */
  async answerPendingInput(
    chatId: string,
    toolCallId: string,
    answer: string,
  ): Promise<PendingInputAnswerResponse> {
    const response = await this.runtimeClient.post(
      `/chats/${chatId}/pending-input/${encodeURIComponent(toolCallId)}`,
      { answer },
    );
    return response.data;
  }

  async listMessages(chatId: string): Promise<Message[]> {
    const response = await this.runtimeClient.get(`/chats/${chatId}/messages`);
    return response.data;
  }

  // Workbench (Runtime API) — a chat's private working tree
  async listWorkbenchFiles(chatId: string): Promise<WorkbenchFile[]> {
    const response = await this.runtimeClient.get(`/chats/${chatId}/workbench/files`);
    return response.data;
  }

  async readWorkbenchFile(chatId: string, path: string): Promise<WorkbenchFileContent> {
    const response = await this.runtimeClient.get(
      `/chats/${chatId}/workbench/files/${encodeWorkbenchPath(path)}`
    );
    return response.data;
  }

  async uploadWorkbenchFile(
    chatId: string,
    data: { name: string; content_base64: string; content_type?: string }
  ): Promise<WorkbenchFile> {
    const response = await this.runtimeClient.post(`/chats/${chatId}/workbench/files`, data, {
      timeout: UPLOAD_TIMEOUT_MS,
      timeoutErrorMessage: 'Upload timed out',
    });
    return response.data;
  }

  async deleteWorkbenchFile(chatId: string, path: string): Promise<void> {
    await this.runtimeClient.delete(
      `/chats/${chatId}/workbench/files/${encodeWorkbenchPath(path)}`
    );
  }

  // Agents
  async listAgents(): Promise<Agent[]> {
    const response = await this.configClient.get('/agents');
    return response.data;
  }

  async getAgent(namespace: string, name: string): Promise<Agent> {
    const response = await this.configClient.get(`/agents/${namespace}/${name}`);
    return response.data;
  }

  async createAgent(data: AgentCreate): Promise<Agent> {
    const response = await this.configClient.post('/agents', data);
    return response.data;
  }

  async updateAgent(namespace: string, name: string, data: AgentUpdate): Promise<Agent> {
    const response = await this.configClient.put(`/agents/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteAgent(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/agents/${namespace}/${name}`);
  }

  // Roles
  async listRoles(): Promise<Role[]> {
    const response = await this.configClient.get('/roles');
    return response.data;
  }

  async getRole(roleId: string): Promise<any> {
    const response = await this.configClient.get(`/roles/${roleId}`);
    return response.data;
  }

  async createRole(data: RoleCreate): Promise<Role> {
    const response = await this.configClient.post('/roles', data);
    return response.data;
  }

  async updateRole(roleName: string, data: any): Promise<Role> {
    const response = await this.configClient.patch(`/roles/${roleName}`, data);
    return response.data;
  }

  async deleteRole(roleName: string): Promise<void> {
    await this.configClient.delete(`/roles/${roleName}`);
  }

  // Role Members
  async listRoleMembers(roleName: string): Promise<UserRole[]> {
    const response = await this.configClient.get(`/roles/${roleName}/members`);
    return response.data;
  }

  async addRoleMember(roleName: string, data: any): Promise<any> {
    const response = await this.configClient.post(`/roles/${roleName}/members`, data);
    return response.data;
  }

  async removeRoleMember(roleName: string, userId: string): Promise<void> {
    await this.configClient.delete(`/roles/${roleName}/members/${userId}`);
  }

  // Role Permissions
  async listRolePermissions(roleName: string): Promise<RolePermission[]> {
    const response = await this.configClient.get(`/roles/${roleName}/permissions`);
    return response.data;
  }

  async setRolePermission(roleName: string, data: RolePermissionUpdate): Promise<RolePermission> {
    const response = await this.configClient.post(`/roles/${roleName}/permissions`, data);
    return response.data;
  }

  async deleteRolePermission(roleName: string, permissionKey: string): Promise<void> {
    await this.configClient.delete(`/roles/${roleName}/permissions`, {
      params: { permission_key: permissionKey }
    });
  }

  async getPermissionReference(): Promise<Array<{ resource: string; description: string; actions: string[]; namespaced?: boolean; adminOnly?: boolean }>> {
    const response = await this.configClient.get('/roles/permissions/reference');
    return response.data;
  }

  async getPermissionDefaults(): Promise<Record<string, Record<string, boolean>>> {
    const response = await this.configClient.get('/roles/permissions/defaults');
    return response.data;
  }

  // Users
  async listUsers(params?: { skip?: number; limit?: number; search?: string }): Promise<any[]> {
    const response = await this.configClient.get('/users', { params });
    return response.data;
  }

  async createUser(data: UserCreate): Promise<User> {
    const response = await this.configClient.post('/users', data);
    return response.data;
  }

  async getUser(userId: string): Promise<any> {
    const response = await this.configClient.get(`/users/${userId}`);
    return response.data;
  }

  async updateUser(userId: string, data: any): Promise<any> {
    const response = await this.configClient.patch(`/users/${userId}`, data);
    return response.data;
  }

  async deleteUser(userId: string): Promise<void> {
    await this.configClient.delete(`/users/${userId}`);
  }

  async getUserByIdentity(provider: string, subject: string): Promise<any> {
    const response = await this.configClient.get('/users/by-identity', { params: { provider, subject } });
    return response.data;
  }

  async addUserIdentity(userId: string, data: { provider: string; subject: string; metadata?: Record<string, any> }): Promise<any> {
    const response = await this.configClient.post(`/users/${userId}/identities`, data);
    return response.data;
  }

  async removeUserIdentity(userId: string, provider: string, subject: string): Promise<void> {
    await this.configClient.delete(`/users/${userId}/identities`, { params: { provider, subject } });
  }

  // Request Logs
  async listRequestLogs(params?: {
    user_id?: string;
    start_time?: string;
    end_time?: string;
    permission?: string;
    path_pattern?: string;
    status_code?: number;
    limit?: number;
    offset?: number;
  }): Promise<any[]> {
    // 503 = ClickHouse disabled or unreachable: the Logs page explains that
    // in place, so no error toast.
    const response = await this.configClient.get('/request-logs', { params, quietStatuses: [503] } as QuietRequestConfig);
    return response.data;
  }

  async getRequestLogStats(params?: {
    user_id?: string;
    start_time?: string;
    end_time?: string;
  }): Promise<any> {
    const response = await this.configClient.get('/request-logs/stats', { params, quietStatuses: [503] } as QuietRequestConfig);
    return response.data;
  }






  // Secrets
  async listSecrets(): Promise<any[]> {
    const response = await this.configClient.get('/secrets');
    return response.data;
  }

  async createSecret(data: { name: string; value: string; description?: string; visibility?: string }): Promise<any> {
    const response = await this.configClient.post('/secrets', data);
    return response.data;
  }

  async updateSecret(name: string, data: { value?: string; description?: string }): Promise<any> {
    const response = await this.configClient.put(`/secrets/${name}`, data);
    return response.data;
  }

  async deleteSecret(name: string): Promise<void> {
    await this.configClient.delete(`/secrets/${name}`);
  }

  // Agent invoke
  async invokeAgent(namespace: string, name: string, data: { message: string; session_key?: string; reset?: boolean; input?: Record<string, any> }): Promise<{ reply: string; chat_id: string; session_key?: string; usage?: Record<string, any> }> {
    const response = await this.runtimeClient.post(`/agents/${namespace}/${name}/invoke`, data);
    return response.data;
  }

  // Connectors
  async listConnectors(): Promise<any[]> {
    const response = await this.configClient.get('/connectors');
    return response.data;
  }

  async getConnector(namespace: string, name: string): Promise<any> {
    const response = await this.configClient.get(`/connectors/${namespace}/${name}`);
    return response.data;
  }

  async createConnector(data: any): Promise<any> {
    const response = await this.configClient.post('/connectors', data);
    return response.data;
  }

  async updateConnector(namespace: string, name: string, data: any): Promise<any> {
    const response = await this.configClient.put(`/connectors/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteConnector(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/connectors/${namespace}/${name}`);
  }

  async parseConnectorOpenAPI(data: any): Promise<any> {
    const response = await this.configClient.post('/connectors/parse-openapi', data);
    return response.data;
  }

  async importConnectorOpenAPI(namespace: string, name: string, data: any): Promise<any> {
    const response = await this.configClient.post(`/connectors/${namespace}/${name}/import-openapi`, data);
    return response.data;
  }

  async testConnectorOperation(namespace: string, name: string, operation: string, params: any): Promise<any> {
    const response = await this.configClient.post(`/connectors/${namespace}/${name}/test/${operation}`, { parameters: params });
    return response.data;
  }

  async beginConnectorOAuth(namespace: string, name: string): Promise<{ authorize_url: string }> {
    const response = await this.configClient.post(`/connectors/${namespace}/${name}/oauth/authorize`);
    return response.data;
  }

  async getConnectorOAuthStatus(namespace: string, name: string): Promise<{ connected: boolean; expires_at: string | null; scope: string | null }> {
    const response = await this.configClient.get(`/connectors/${namespace}/${name}/oauth/status`);
    return response.data;
  }

  async disconnectConnectorOAuth(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/connectors/${namespace}/${name}/oauth/token`);
  }

  // MCP servers
  async listMcpServers(): Promise<any[]> {
    const response = await this.configClient.get('/mcp-servers');
    return response.data;
  }

  async getMcpServer(namespace: string, name: string): Promise<any> {
    const response = await this.configClient.get(`/mcp-servers/${namespace}/${name}`);
    return response.data;
  }

  async createMcpServer(data: any): Promise<any> {
    const response = await this.configClient.post('/mcp-servers', data);
    return response.data;
  }

  async updateMcpServer(namespace: string, name: string, data: any): Promise<any> {
    const response = await this.configClient.put(`/mcp-servers/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteMcpServer(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/mcp-servers/${namespace}/${name}`);
  }

  async listMcpServerTools(namespace: string, name: string): Promise<any> {
    const response = await this.configClient.post(`/mcp-servers/${namespace}/${name}/tools`);
    return response.data;
  }

  // Store management (admin CRUD)
  async listStores(params?: { namespace?: string }): Promise<any[]> {
    const response = await this.configClient.get('/stores', { params });
    return response.data;
  }

  async getStore(namespace: string, name: string): Promise<any> {
    const response = await this.configClient.get(`/stores/${namespace}/${name}`);
    return response.data;
  }

  async createStore(data: any): Promise<any> {
    const response = await this.configClient.post('/stores', data);
    return response.data;
  }

  async updateStore(namespace: string, name: string, data: any): Promise<any> {
    const response = await this.configClient.put(`/stores/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteStore(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/stores/${namespace}/${name}`);
  }

  // Store-based state operations (runtime)
  async listStoreStates(namespace: string, name: string, params?: any): Promise<any[]> {
    const response = await this.runtimeClient.get(`/stores/${namespace}/${name}/states`, { params });
    return response.data;
  }

  async createStoreState(namespace: string, name: string, data: any): Promise<any> {
    const response = await this.runtimeClient.post(`/stores/${namespace}/${name}/states`, data);
    return response.data;
  }

  async updateStoreState(namespace: string, name: string, key: string, data: any): Promise<any> {
    const response = await this.runtimeClient.put(`/stores/${namespace}/${name}/states/${key}`, data);
    return response.data;
  }

  async deleteStoreState(namespace: string, name: string, key: string): Promise<void> {
    await this.runtimeClient.delete(`/stores/${namespace}/${name}/states/${key}`);
  }

  // Functions
  async listFunctions(): Promise<Function[]> {
    const response = await this.configClient.get('/functions');
    return response.data;
  }

  async getFunction(namespace: string, name: string): Promise<Function> {
    const response = await this.configClient.get(`/functions/${namespace}/${name}`);
    return response.data;
  }

  async createFunction(data: FunctionCreate): Promise<Function> {
    const response = await this.configClient.post('/functions', data);
    return response.data;
  }

  async updateFunction(namespace: string, name: string, data: FunctionUpdate): Promise<Function> {
    const response = await this.configClient.put(`/functions/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteFunction(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/functions/${namespace}/${name}`);
  }

  async executeFunction(namespace: string, name: string, inputData: any): Promise<any> {
    const response = await this.runtimeClient.post(`/functions/${namespace}/${name}/execute`, { input: inputData });
    return response.data;
  }


  // Webhooks
  async listWebhooks(): Promise<Webhook[]> {
    const response = await this.configClient.get('/webhooks');
    return response.data;
  }

  async getWebhook(path: string): Promise<Webhook> {
    const response = await this.configClient.get(`/webhooks/${path}`);
    return response.data;
  }

  async createWebhook(data: WebhookCreate): Promise<Webhook> {
    const response = await this.configClient.post('/webhooks', data);
    return response.data;
  }

  async updateWebhook(path: string, data: WebhookUpdate): Promise<Webhook> {
    const response = await this.configClient.patch(`/webhooks/${path}`, data);
    return response.data;
  }

  async deleteWebhook(path: string): Promise<void> {
    await this.configClient.delete(`/webhooks/${path}`);
  }

  // Schedules
  async listSchedules(): Promise<any[]> {
    const response = await this.configClient.get('/schedules');
    return response.data;
  }

  async getSchedule(scheduleId: string): Promise<any> {
    const response = await this.configClient.get(`/schedules/${encodeURIComponent(scheduleId)}`);
    return response.data;
  }

  async createSchedule(data: any): Promise<any> {
    const response = await this.configClient.post('/schedules', data);
    return response.data;
  }

  async updateSchedule(scheduleId: string, data: any): Promise<any> {
    const response = await this.configClient.patch(`/schedules/${encodeURIComponent(scheduleId)}`, data);
    return response.data;
  }

  async deleteSchedule(scheduleId: string): Promise<void> {
    await this.configClient.delete(`/schedules/${encodeURIComponent(scheduleId)}`);
  }

  // Database Triggers (CDC)
  async listDatabaseTriggers(): Promise<any[]> {
    const response = await this.configClient.get('/database-triggers');
    return response.data;
  }

  async getDatabaseTrigger(name: string): Promise<any> {
    const response = await this.configClient.get(`/database-triggers/${encodeURIComponent(name)}`);
    return response.data;
  }

  async createDatabaseTrigger(data: any): Promise<any> {
    const response = await this.configClient.post('/database-triggers', data);
    return response.data;
  }

  async updateDatabaseTrigger(name: string, data: any): Promise<any> {
    const response = await this.configClient.patch(`/database-triggers/${encodeURIComponent(name)}`, data);
    return response.data;
  }

  async deleteDatabaseTrigger(name: string): Promise<void> {
    await this.configClient.delete(`/database-triggers/${encodeURIComponent(name)}`);
  }

  // Executions
  async listExecutions(params?: { skip?: number; limit?: number; function_name?: string; status?: string; chat_id?: string; trigger_type?: string }): Promise<any[]> {
    const response = await this.runtimeClient.get('/executions', { params });
    return response.data;
  }

  async getExecution(executionId: string): Promise<any> {
    const response = await this.runtimeClient.get(`/executions/${executionId}`);
    return response.data;
  }

  // Dependencies (pip packages for function containers)
  async listDependencies(): Promise<any[]> {
    const response = await this.configClient.get('/dependencies');
    return response.data;
  }

  async installDependency(data: any): Promise<any> {
    const response = await this.configClient.post('/dependencies', data);
    return response.data;
  }

  async deleteDependency(dependencyId: string): Promise<void> {
    await this.configClient.delete(`/dependencies/${dependencyId}`);
  }

  async reloadWorkers(): Promise<any> {
    const response = await this.configClient.post('/workers/reload');
    return response.data;
  }

  // Packages (installable integration packages)
  async listPackages(): Promise<InstalledPackage[]> {
    // 403 (no package access) is explained on the Packages page itself.
    const response = await this.configClient.get('/packages', { quietStatuses: [403] } as QuietRequestConfig);
    return response.data;
  }

  async getPackage(name: string): Promise<InstalledPackage> {
    const response = await this.configClient.get(`/packages/${name}`);
    return response.data;
  }

  /** Install from pasted YAML ({source}) or from a package repository
   * ({repository, package}). Re-installing under the same name upgrades. */
  async installPackage(from: PackageSource, options: PackageInstallOptions = {}): Promise<any> {
    const response = await this.configClient.post('/packages/install', { ...from, ...options });
    return response.data;
  }

  async previewPackage(
    from: PackageSource,
    options: Omit<PackageInstallOptions, 'allowBroadRolePermissions'> = {},
  ): Promise<any> {
    const response = await this.configClient.post('/packages/preview', { ...from, ...options });
    return response.data;
  }

  /** Every package the active repositories offer, with what is installed of each. */
  async getPackageCatalog(): Promise<PackageCatalogEntry[]> {
    const response = await this.configClient.get('/packages/catalog', { quietStatuses: [403] } as QuietRequestConfig);
    return response.data;
  }

  // Package repositories (admin only)
  async listPackageRepositories(): Promise<PackageRepository[]> {
    // A non-admin gets 403 here; the Packages page explains that in place,
    // so no error toast on every visit.
    const response = await this.configClient.get('/package-repositories', { quietStatuses: [403] } as QuietRequestConfig);
    return response.data;
  }

  async createPackageRepository(data: PackageRepositoryCreate): Promise<PackageRepository> {
    const response = await this.configClient.post('/package-repositories', data);
    return response.data;
  }

  /** Add the Sinas team's official repository; idempotent. */
  async addOfficialPackageRepository(): Promise<PackageRepository> {
    const response = await this.configClient.post('/package-repositories/official');
    return response.data;
  }

  async updatePackageRepository(name: string, data: PackageRepositoryUpdate): Promise<PackageRepository> {
    const response = await this.configClient.put(`/package-repositories/${encodeURIComponent(name)}`, data);
    return response.data;
  }

  async deletePackageRepository(name: string): Promise<void> {
    await this.configClient.delete(`/package-repositories/${encodeURIComponent(name)}`);
  }

  async refreshPackageRepository(name: string): Promise<PackageRepository> {
    const response = await this.configClient.post(`/package-repositories/${encodeURIComponent(name)}/refresh`);
    return response.data;
  }

  // Identity providers (admin only)
  async listIdentityProviders(): Promise<IdentityProvider[]> {
    const response = await this.configClient.get('/identity-providers', { quietStatuses: [403] } as QuietRequestConfig);
    return response.data;
  }

  async createIdentityProvider(data: IdentityProviderCreate): Promise<IdentityProvider> {
    const response = await this.configClient.post('/identity-providers', data);
    return response.data;
  }

  async updateIdentityProvider(name: string, data: IdentityProviderUpdate): Promise<IdentityProvider> {
    const response = await this.configClient.put(`/identity-providers/${encodeURIComponent(name)}`, data);
    return response.data;
  }

  async deleteIdentityProvider(name: string): Promise<void> {
    await this.configClient.delete(`/identity-providers/${encodeURIComponent(name)}`);
  }

  // SSO login (public; the login page explains failures in place)
  async listSsoProviders(): Promise<SsoProvider[]> {
    const response = await this.runtimeClient.get('/auth/oidc/providers', { quietStatuses: [404] } as QuietRequestConfig);
    return response.data;
  }

  /** The provider this email's domain must sign in with, if any. */
  async discoverSsoProvider(email: string): Promise<SsoProvider | null> {
    const response = await this.runtimeClient.post(
      '/auth/oidc/discover',
      { email },
      { quietStatuses: [404, 422, 429] } as QuietRequestConfig,
    );
    return response.data.provider ?? null;
  }

  /** Trade the one-time code from the SSO redirect for tokens. */
  async exchangeSsoCode(code: string, codeVerifier: string): Promise<SsoExchangeResponse> {
    const response = await this.runtimeClient.post(
      '/auth/oidc/exchange',
      { code, code_verifier: codeVerifier },
      { quietStatuses: [400, 403, 422] } as QuietRequestConfig,
    );
    return response.data;
  }

  async createPackageYaml(data: any): Promise<any> {
    const response = await this.configClient.post('/packages/create', data);
    return response.data;
  }

  /** Detach one resource from the package that owns it: it becomes a manual
   * resource the package no longer upgrades and an uninstall leaves. */
  async detachFromPackage(installName: string, kind: string, key: string): Promise<any> {
    const response = await this.configClient.post(`/packages/${encodeURIComponent(installName)}/detach`, { kind, key });
    return response.data;
  }

  // Overlays: adapting a package's agent (shown in place, so no global toast
  // for what the editor explains next to the fields).
  async getOverlayTarget(installName: string, key: string, kind = 'agents'): Promise<OverlayTargetInfo> {
    const response = await this.configClient.get('/overlays/target', {
      params: { package: installName, key, kind },
      quietStatuses: [403],
    } as QuietRequestConfig);
    return response.data;
  }

  async getOverlay(id: string): Promise<Overlay> {
    const response = await this.configClient.get(`/overlays/${id}`);
    return response.data;
  }

  async createOverlay(body: Record<string, any>): Promise<Overlay> {
    const response = await this.configClient.post('/overlays', body, { quietStatuses: [400, 403, 409, 422] } as QuietRequestConfig);
    return response.data;
  }

  async updateOverlay(id: string, body: Record<string, any>): Promise<Overlay> {
    const response = await this.configClient.put(`/overlays/${id}`, body, { quietStatuses: [400, 403, 409, 422] } as QuietRequestConfig);
    return response.data;
  }

  /** Reset to package: the overlay goes, the agent is the package's again. */
  async deleteOverlay(id: string): Promise<void> {
    await this.configClient.delete(`/overlays/${id}`);
  }

  async uninstallPackage(name: string): Promise<any> {
    const response = await this.configClient.delete(`/packages/${name}`);
    return response.data;
  }

  async exportPackage(name: string): Promise<string> {
    const response = await this.configClient.get(`/packages/${name}/export`);
    return response.data;
  }

  // LLM Providers
  async listLLMProviders(): Promise<LLMProvider[]> {
    const response = await this.configClient.get('/llm-providers');
    return response.data;
  }

  async getLLMProvider(providerId: string): Promise<LLMProvider> {
    const response = await this.configClient.get(`/llm-providers/${providerId}`);
    return response.data;
  }

  async createLLMProvider(data: LLMProviderCreate): Promise<LLMProvider> {
    const response = await this.configClient.post('/llm-providers', data);
    return response.data;
  }

  async updateLLMProvider(providerId: string, data: LLMProviderUpdate): Promise<LLMProvider> {
    const response = await this.configClient.patch(`/llm-providers/${providerId}`, data);
    return response.data;
  }

  async deleteLLMProvider(providerId: string): Promise<void> {
    await this.configClient.delete(`/llm-providers/${providerId}`);
  }

  // Database Connections
  async listDatabaseConnections(): Promise<DatabaseConnection[]> {
    const response = await this.configClient.get('/database-connections');
    return response.data;
  }

  async getDatabaseConnection(name: string): Promise<DatabaseConnection> {
    const response = await this.configClient.get(`/database-connections/${name}`);
    return response.data;
  }

  async createDatabaseConnection(data: DatabaseConnectionCreate): Promise<DatabaseConnection> {
    const response = await this.configClient.post('/database-connections', data);
    return response.data;
  }

  async updateDatabaseConnection(id: string, data: DatabaseConnectionUpdate): Promise<DatabaseConnection> {
    const response = await this.configClient.patch(`/database-connections/${id}`, data);
    return response.data;
  }

  async deleteDatabaseConnection(id: string): Promise<void> {
    await this.configClient.delete(`/database-connections/${id}`);
  }

  async testDatabaseConnection(id: string): Promise<DatabaseConnectionTestResponse> {
    const response = await this.configClient.post(`/database-connections/${id}/test`);
    return response.data;
  }

  async testDatabaseConnectionRaw(data: {
    connection_type: string;
    host: string;
    port: number;
    database: string;
    username: string;
    password?: string;
    ssl_mode?: string;
  }): Promise<DatabaseConnectionTestResponse> {
    const response = await this.configClient.post('/database-connections/test', data);
    return response.data;
  }

  // Database Schema Browser
  async listDbSchemas(connectionName: string): Promise<SchemaInfo[]> {
    const response = await this.configClient.get(`/database-connections/${connectionName}/schemas`);
    return response.data;
  }

  async listDbTables(connectionName: string, schema: string = 'public'): Promise<DbTableInfo[]> {
    const response = await this.configClient.get(`/database-connections/${connectionName}/tables`, { params: { schema } });
    return response.data;
  }

  async getDbTableDetail(connectionName: string, table: string, schema: string = 'public'): Promise<DbTableDetail> {
    const response = await this.configClient.get(`/database-connections/${connectionName}/tables/${table}`, { params: { schema } });
    return response.data;
  }

  async listDbViews(connectionName: string, schema: string = 'public'): Promise<DbViewInfo[]> {
    const response = await this.configClient.get(`/database-connections/${connectionName}/views`, { params: { schema } });
    return response.data;
  }

  async createDbTable(connectionName: string, data: CreateTableRequest): Promise<any> {
    const response = await this.configClient.post(`/database-connections/${connectionName}/tables`, data);
    return response.data;
  }

  async alterDbTable(connectionName: string, table: string, data: AlterTableRequest): Promise<any> {
    const response = await this.configClient.patch(`/database-connections/${connectionName}/tables/${table}`, data);
    return response.data;
  }

  async dropDbTable(connectionName: string, table: string, schema: string = 'public', cascade: boolean = false): Promise<void> {
    await this.configClient.delete(`/database-connections/${connectionName}/tables/${table}`, { params: { schema, cascade } });
  }

  async createDbView(connectionName: string, data: CreateViewRequest): Promise<any> {
    const response = await this.configClient.post(`/database-connections/${connectionName}/views`, data);
    return response.data;
  }

  async dropDbView(connectionName: string, view: string, schema: string = 'public', cascade: boolean = false): Promise<void> {
    await this.configClient.delete(`/database-connections/${connectionName}/views/${view}`, { params: { schema, cascade } });
  }

  async browseDbRows(
    connectionName: string,
    table: string,
    params: { schema?: string; limit?: number; offset?: number; sort_by?: string; sort_order?: string; filters?: FilterCondition[] } = {}
  ): Promise<BrowseRowsResponse> {
    const { filters, ...rest } = params;
    const queryParams: Record<string, any> = { ...rest };
    if (filters && filters.length > 0) {
      queryParams.filters = JSON.stringify(filters);
    }
    const response = await this.configClient.get(`/database-connections/${connectionName}/tables/${table}/rows`, { params: queryParams });
    return response.data;
  }

  async insertDbRows(connectionName: string, table: string, rows: Record<string, any>[], schema: string = 'public'): Promise<any> {
    const response = await this.configClient.post(`/database-connections/${connectionName}/tables/${table}/rows`, { rows }, { params: { schema } });
    return response.data;
  }

  async updateDbRows(connectionName: string, table: string, where: Record<string, any>, set_values: Record<string, any>, schema: string = 'public'): Promise<any> {
    const response = await this.configClient.patch(`/database-connections/${connectionName}/tables/${table}/rows`, { where, set_values }, { params: { schema } });
    return response.data;
  }

  async deleteDbRows(connectionName: string, table: string, where: Record<string, any>, schema: string = 'public'): Promise<any> {
    const response = await this.configClient.delete(`/database-connections/${connectionName}/tables/${table}/rows`, { data: { where }, params: { schema } });
    return response.data;
  }

  async getDbAnnotations(connectionName: string): Promise<AnnotationItem[]> {
    const response = await this.configClient.get(`/database-connections/${connectionName}/annotations`);
    return response.data;
  }

  async upsertDbAnnotations(connectionName: string, annotations: AnnotationItem[]): Promise<any> {
    const response = await this.configClient.put(`/database-connections/${connectionName}/annotations`, { annotations });
    return response.data;
  }

  // Queries
  async listQueries(): Promise<Query[]> {
    const response = await this.configClient.get('/queries');
    return response.data;
  }

  async getQuery(namespace: string, name: string): Promise<Query> {
    const response = await this.configClient.get(`/queries/${namespace}/${name}`);
    return response.data;
  }

  async createQuery(data: QueryCreate): Promise<Query> {
    const response = await this.configClient.post('/queries', data);
    return response.data;
  }

  async updateQuery(namespace: string, name: string, data: QueryUpdate): Promise<Query> {
    const response = await this.configClient.put(`/queries/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteQuery(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/queries/${namespace}/${name}`);
  }

  async executeQuery(namespace: string, name: string, input: Record<string, any> = {}): Promise<QueryExecuteResponse> {
    const response = await this.configClient.post(`/queries/${namespace}/${name}/execute`, { input });
    return response.data;
  }

  // Pipelines
  async listPipelines(): Promise<Pipeline[]> {
    const response = await this.configClient.get('/pipelines');
    return response.data;
  }

  async getPipeline(namespace: string, name: string): Promise<Pipeline> {
    const response = await this.configClient.get(`/pipelines/${namespace}/${name}`);
    return response.data;
  }

  async createPipeline(data: PipelineCreate): Promise<Pipeline> {
    const response = await this.configClient.post('/pipelines', data);
    return response.data;
  }

  async updatePipeline(namespace: string, name: string, data: PipelineUpdate): Promise<Pipeline> {
    const response = await this.configClient.put(`/pipelines/${namespace}/${name}`, data);
    return response.data;
  }

  async deletePipeline(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/pipelines/${namespace}/${name}`);
  }

  async runPipeline(
    namespace: string,
    name: string,
    input: Record<string, any> = {},
    mode: 'sync' | 'async' = 'sync'
  ): Promise<PipelineRunOutcome> {
    const response = await this.runtimeClient.post(`/pipelines/${namespace}/${name}/run`, { input, mode });
    return response.data;
  }

  async listPipelineRuns(namespace: string, name: string, limit: number = 50): Promise<PipelineRun[]> {
    const response = await this.runtimeClient.get(`/pipelines/${namespace}/${name}/runs`, { params: { limit } });
    return response.data;
  }

  async listPipelineUserStates(namespace: string, name: string, failing: boolean = true): Promise<PipelineUserState[]> {
    const response = await this.runtimeClient.get(`/pipelines/${namespace}/${name}/users`, { params: { failing } });
    return response.data;
  }

  async resetPipelineUserState(namespace: string, name: string, userId: string): Promise<PipelineUserState> {
    const response = await this.runtimeClient.post(`/pipelines/${namespace}/${name}/users/${userId}/reset`);
    return response.data;
  }

  async replayPipelineRun(runId: string): Promise<{ run_id: string; status: string }> {
    const response = await this.runtimeClient.post(`/pipelines/runs/${runId}/replay`);
    return response.data;
  }

  // Config Management
  async validateConfig(config: string): Promise<any> {
    const response = await this.configClient.post('/config/validate', { config });
    return response.data;
  }

  async applyConfig(config: string, options: ConfigApplyOptions = {}): Promise<ConfigApplyResponse> {
    const response = await this.configClient.post('/config/apply', configApplyBody(config, options));
    return response.data;
  }

  async exportConfig(includeSecrets: boolean = false, managedOnly: boolean = false): Promise<string> {
    const response = await this.configClient.get('/config/export', {
      params: { include_secrets: includeSecrets, managed_only: managedOnly }
    });
    return response.data;
  }

  // Change history (every write to a configurable resource, any channel)
  async listConfigHistory(params: {
    kind?: string;
    key?: string;
    before?: number;
    limit?: number;
  }): Promise<ConfigRevision[]> {
    const response = await this.configClient.get('/config/history', { params });
    return response.data;
  }

  async getConfigRevision(id: number): Promise<ConfigRevision> {
    const response = await this.configClient.get(`/config/history/${id}`);
    return response.data;
  }

  async restoreConfigRevision(id: number): Promise<ConfigRestoreResult> {
    const response = await this.configClient.post(`/config/history/${id}/restore`);
    return response.data;
  }

  // Workers
  async listWorkers(): Promise<any[]> {
    // Polled by the System page, which shows failures in place: no toast
    // per poll (the same below for its other polled endpoints).
    const response = await this.configClient.get('/workers', SYSTEM_POLL_QUIET);
    return response.data;
  }

  async getWorkerCount(): Promise<{
    count: number;
    executor?: string;
    deployment?: string;
    scalable?: boolean;
    note?: string | null;
    unavailable_reason?: string | null;
    cluster_unavailable?: boolean;
    retry_after_seconds?: number | null;
  }> {
    const response = await this.configClient.get('/workers/count', SYSTEM_POLL_QUIET);
    return response.data;
  }

  async scaleWorkers(targetCount: number): Promise<any> {
    const response = await this.configClient.post('/workers/scale', { target_count: targetCount });
    return response.data;
  }

  // Queue
  async getQueueStats(): Promise<any> {
    const response = await this.configClient.get('/queue/stats');
    return response.data;
  }

  async getQueueJobs(status?: string): Promise<any[]> {
    const params = status ? { status } : {};
    const response = await this.configClient.get('/queue/jobs', { params });
    return response.data;
  }

  async getQueueDLQ(): Promise<any[]> {
    const response = await this.configClient.get('/queue/dlq');
    return response.data;
  }

  async cancelJob(jobId: string): Promise<any> {
    const response = await this.configClient.post(`/queue/jobs/${jobId}/cancel`);
    return response.data;
  }

  async retryDLQJob(jobId: string): Promise<any> {
    const response = await this.configClient.post(`/queue/dlq/${jobId}/retry`);
    return response.data;
  }

  async getQueueWorkers(): Promise<any[]> {
    const response = await this.configClient.get('/queue/workers');
    return response.data;
  }

  // Chat retention (admin)
  async getRetentionStatus(): Promise<RetentionStatus> {
    // 403 is expected for everyone but admins (the agent form and the System
    // page ask anyway, to show the default): no error toast for it.
    const response = await this.configClient.get('/retention/status', { quietStatuses: [403] } as QuietRequestConfig);
    return response.data;
  }

  /** What a run would archive and delete now; changes nothing. */
  async previewRetention(): Promise<RetentionPreview> {
    const response = await this.configClient.post('/retention/run', null, { params: { dry_run: true } });
    return response.data;
  }

  /** Queue a real run (202); follow it through getRetentionStatus. */
  async runRetention(): Promise<{ run_id: string; status: string }> {
    const response = await this.configClient.post('/retention/run', null, { params: { dry_run: false } });
    return response.data;
  }

  // Container Pool
  // System Health
  async getSystemHealth(includeStats: boolean = false): Promise<any> {
    const response = await this.configClient.get('/system/health', {
      params: { include_stats: includeStats },
      ...SYSTEM_POLL_QUIET,
    });
    return response.data;
  }

  async restartContainer(containerName: string): Promise<any> {
    const response = await this.configClient.post(`/system/containers/${containerName}/restart`);
    return response.data;
  }

  async flushDLQ(): Promise<any> {
    const response = await this.configClient.post('/queue/dlq/flush');
    return response.data;
  }

  async flushStuckJobs(): Promise<any> {
    const response = await this.configClient.post('/system/flush-stuck-jobs');
    return response.data;
  }

  async getContainerStats(): Promise<any> {
    const response = await this.configClient.get('/containers/stats', SYSTEM_POLL_QUIET);
    return response.data;
  }

  async scaleContainerPool(target: number): Promise<any> {
    const response = await this.configClient.post('/containers/scale', { target });
    return response.data;
  }

  // Skills
  async listSkills(): Promise<Skill[]> {
    const response = await this.configClient.get('/skills');
    return response.data;
  }

  async getSkill(namespace: string, name: string): Promise<Skill> {
    const response = await this.configClient.get(`/skills/${namespace}/${name}`);
    return response.data;
  }

  async createSkill(data: SkillCreate): Promise<Skill> {
    const response = await this.configClient.post('/skills', data);
    return response.data;
  }

  async updateSkill(namespace: string, name: string, data: SkillUpdate): Promise<Skill> {
    const response = await this.configClient.put(`/skills/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteSkill(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/skills/${namespace}/${name}`);
  }

  // Components
  async listComponents(): Promise<Component[]> {
    const response = await this.configClient.get('/components');
    return response.data;
  }

  async getComponent(namespace: string, name: string): Promise<Component> {
    const response = await this.configClient.get(`/components/${namespace}/${name}`);
    return response.data;
  }

  async createComponent(data: ComponentCreate): Promise<Component> {
    const response = await this.configClient.post('/components', data);
    return response.data;
  }

  async updateComponent(namespace: string, name: string, data: ComponentUpdate): Promise<Component> {
    const response = await this.configClient.put(`/components/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteComponent(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/components/${namespace}/${name}`);
  }

  async listComponentShares(namespace: string, name: string): Promise<ComponentShare[]> {
    const response = await this.configClient.get(`/components/${namespace}/${name}/shares`);
    return response.data;
  }

  async createComponentShare(namespace: string, name: string, data: ComponentShareCreate): Promise<ComponentShare> {
    const response = await this.configClient.post(`/components/${namespace}/${name}/shares`, data);
    return response.data;
  }

  async revokeComponentShare(namespace: string, name: string, token: string): Promise<void> {
    await this.configClient.delete(`/components/${namespace}/${name}/shares/${token}`);
  }

  /** A "viewer" share link, for the signed-in user. */
  async openSharedComponent(token: string): Promise<SharedComponent> {
    const response = await this.runtimeClient.post(`/components/shared/${encodeURIComponent(token)}/open`);
    return response.data;
  }

  // Templates
  async listTemplates(): Promise<Template[]> {
    const response = await this.configClient.get('/templates');
    return response.data;
  }

  async getTemplate(templateId: string): Promise<Template> {
    const response = await this.configClient.get(`/templates/${templateId}`);
    return response.data;
  }

  async getTemplateByName(templateName: string): Promise<Template> {
    const response = await this.configClient.get(`/templates/by-name/${templateName}`);
    return response.data;
  }

  async createTemplate(data: TemplateCreate): Promise<Template> {
    const response = await this.configClient.post('/templates', data);
    return response.data;
  }

  async updateTemplate(templateId: string, data: TemplateUpdate): Promise<Template> {
    const response = await this.configClient.patch(`/templates/${templateId}`, data);
    return response.data;
  }

  async deleteTemplate(templateId: string): Promise<void> {
    await this.configClient.delete(`/templates/${templateId}`);
  }

  async renderTemplate(templateId: string, variables: Record<string, any>): Promise<TemplateRenderResponse> {
    const response = await this.configClient.post(`/templates/${templateId}/render`, { variables });
    return response.data;
  }

  // Messages (analytics/search across all messages)
  async searchMessages(params?: {
    agent?: string;
    role?: string;
    search?: string;
    limit?: number;
    offset?: number;
  }): Promise<any> {
    const response = await this.configClient.get('/messages', { params });
    return response.data;
  }

  async getMessageStats(days: number = 7): Promise<any> {
    const response = await this.configClient.get('/messages/stats', { params: { days } });
    return response.data;
  }

  // LLM usage and cost. Repeated filters go out as agent=a&agent=b.
  async getUsageSummary(filters: UsageFilters, groupBy: UsageDimension[] = [], limit = 1000): Promise<UsageSummary> {
    const response = await this.configClient.get('/usage/summary', {
      params: { ...filters, group_by: groupBy, limit },
      paramsSerializer: { indexes: null },
    });
    return response.data;
  }

  async getUsageTimeseries(filters: UsageFilters, interval: 'hour' | 'day'): Promise<UsageTimeseries> {
    const response = await this.configClient.get('/usage/timeseries', {
      params: { ...filters, interval },
      paramsSerializer: { indexes: null },
    });
    return response.data;
  }

  // Individual calls, newest first. read:own callers get only their own.
  async getUsageCalls(filters: UsageFilters, options: UsageCallsOptions = {}): Promise<UsageCallsPage> {
    const response = await this.configClient.get('/usage/calls', {
      params: usageCallsParams(filters, options),
      paramsSerializer: { indexes: null },
    });
    return response.data;
  }

  /** Whether the caller holds every one of these permissions. */
  async hasPermissions(permissions: string[]): Promise<boolean> {
    const response = await this.runtimeClient.post('/auth/check-permissions', { permissions, logic: 'AND' });
    return !!response.data?.result;
  }

  // Admins only: a 403 is how the page learns to leave the ratecard out.
  async getRatecard(params: { days?: number; search?: string } = {}): Promise<Ratecard> {
    const response = await this.configClient.get('/usage/ratecard', { params, quietStatuses: [403] } as QuietRequestConfig);
    return response.data;
  }

  async refreshRatecard(): Promise<{ refreshed: boolean; models: number; fetched_at: string | null; error: string | null }> {
    const response = await this.configClient.post('/usage/ratecard/refresh');
    return response.data;
  }

  async backfillUsageCosts(range: { from?: string; to?: string }): Promise<{
    examined_calls: number;
    priced_calls: number;
    unpriced_calls: number;
  }> {
    const response = await this.configClient.post('/usage/backfill', range);
    return response.data;
  }

  // Collections
  async listCollections(params?: { namespace?: string }): Promise<Collection[]> {
    const response = await this.configClient.get('/collections', { params });
    return response.data;
  }

  async getCollection(namespace: string, name: string): Promise<Collection> {
    const response = await this.configClient.get(`/collections/${namespace}/${name}`);
    return response.data;
  }

  async createCollection(data: CollectionCreate): Promise<Collection> {
    const response = await this.configClient.post('/collections', data);
    return response.data;
  }

  async updateCollection(namespace: string, name: string, data: CollectionUpdate): Promise<Collection> {
    const response = await this.configClient.put(`/collections/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteCollection(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/collections/${namespace}/${name}`);
  }

  // Files (Runtime API)
  async listFiles(namespace: string, collection: string): Promise<FileWithVersions[]> {
    const response = await this.runtimeClient.get(`/files/${namespace}/${collection}`);
    return response.data;
  }

  async uploadFile(namespace: string, collection: string, data: FileUploadRequest): Promise<FileInfo> {
    const response = await this.runtimeClient.post(`/files/${namespace}/${collection}`, data);
    return response.data;
  }

  async downloadFile(namespace: string, collection: string, filename: string, version?: number): Promise<FileDownloadResponse> {
    const params = version ? { version } : {};
    const response = await this.runtimeClient.get(`/files/${namespace}/${collection}/${filename}`, { params });
    return response.data;
  }

  async deleteFile(namespace: string, collection: string, filename: string): Promise<void> {
    await this.runtimeClient.delete(`/files/${namespace}/${collection}/${filename}`);
  }

  async updateFileMetadata(namespace: string, collection: string, filename: string, metadata: Record<string, any>): Promise<FileInfo> {
    const response = await this.runtimeClient.patch(`/files/${namespace}/${collection}/${filename}`, { file_metadata: metadata });
    return response.data;
  }

  async searchFiles(namespace: string, collection: string, request: FileSearchRequest): Promise<FileSearchResult[]> {
    const response = await this.runtimeClient.post(`/files/${namespace}/${collection}/search`, request);
    return response.data;
  }

  async generateFileUrl(namespace: string, collection: string, filename: string, version?: number, expiresIn?: number): Promise<{ url: string; filename: string; content_type: string; version: number; expires_in: number }> {
    const params: Record<string, any> = {};
    if (version) params.version = version;
    if (expiresIn) params.expires_in = expiresIn;
    const response = await this.runtimeClient.post(`/files/${namespace}/${collection}/${filename}/url`, null, { params });
    return response.data;
  }

  // Manifests
  async listManifests(namespace?: string): Promise<Manifest[]> {
    const params = namespace ? { namespace } : {};
    const response = await this.configClient.get('/manifests', { params });
    return response.data;
  }

  async getManifest(namespace: string, name: string): Promise<Manifest> {
    const response = await this.configClient.get(`/manifests/${namespace}/${name}`);
    return response.data;
  }

  async createManifest(data: ManifestCreate): Promise<Manifest> {
    const response = await this.configClient.post('/manifests', data);
    return response.data;
  }

  async updateManifest(namespace: string, name: string, data: ManifestUpdate): Promise<Manifest> {
    const response = await this.configClient.put(`/manifests/${namespace}/${name}`, data);
    return response.data;
  }

  async deleteManifest(namespace: string, name: string): Promise<void> {
    await this.configClient.delete(`/manifests/${namespace}/${name}`);
  }

  async getManifestStatus(namespace: string, name: string): Promise<ManifestStatus> {
    const response = await this.runtimeClient.get(`/manifests/${namespace}/${name}/status`);
    return response.data;
  }
}


export const apiClient = new APIClient();

/**
 * Extract a human-readable string from an API error.
 *
 * FastAPI returns `detail` as a plain string for HTTPExceptions but as an ARRAY of
 * `{loc, msg, ...}` objects for 422 validation errors. Rendering that array directly
 * as a React child throws (React error #31), so every place that surfaces an API error
 * must funnel through here to guarantee a string.
 */
export function getApiErrorMessage(err: any, fallback = 'Something went wrong'): string {
  const detail = err?.response?.data?.detail ?? err?.response?.data?.message;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((e: any) => {
        const loc = Array.isArray(e?.loc)
          ? e.loc.filter((p: any) => p !== 'body').join('.')
          : '';
        const msg = typeof e?.msg === 'string' ? e.msg : '';
        return loc && msg ? `${loc}: ${msg}` : msg || loc;
      })
      .filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object' && typeof detail.msg === 'string') return detail.msg;
  return err?.message || fallback;
}
