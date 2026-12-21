import type {
  ApiKey,
  AuditEvent,
  AuditSession,
  AuthContext,
  BoundaryExperiment,
  ClosedLoopOverview,
  CompareResponse,
  DeepEvalImportResult,
  DemoSeedResult,
  EvalDataset,
  EvalRun,
  EvalRunDetail,
  FalcoImportResult,
  GarakImportResult,
  GovernanceMetrics,
  IntegrationStatus,
  KillSwitchAction,
  NotificationDelivery,
  TraceExportRecord,
  NotificationEventDetail,
  NotificationEventItem,
  NotificationMeta,
  NotificationSubscription,
  BitableSyncRecord,
  Overview,
  PromptAbStats,
  PromptAsset,
  PromptDiff,
  PromptExperiment,
  PromptExperimentCreate,
  PromptPackage,
  PromptRelease,
  PromptReleaseRequest,
  PromptReleaseResponse,
  PromptRolloutRequest,
  PromptVersion,
  ProbeRun,
  ProbeSuite,
  Provider,
  ProviderPreset,
  ProviderSyncResult,
  ProviderTestResult,
  GateReport,
  ProviderUsageItem,
  RetentionRun,
  RetentionStatus,
  Role,
  SandboxBaseline,
  SandboxOverview,
  SandboxSnapshot,
  SessionDetail,
  SessionGovernance,
  SessionLock,
  SessionRisk,
  SystemInfo,
  TimelineItem,
  ToolApproval,
  ToolCheckResult,
  ToolDecision,
  ToolExecution,
  ToolGateOverview,
  ToolPolicy,
  ToolPolicyInput,
  ToolProfile,
  TraceBundle,
  TraceSummary,
  User,
  UserUsageItem,
} from "./types";

const API_KEY_STORAGE = "modelguard_api_key";

export function getApiKey(): string {
  try {
    return localStorage.getItem(API_KEY_STORAGE) || "";
  } catch {
    return "";
  }
}

export function setApiKey(value: string): void {
  try {
    if (value.trim()) localStorage.setItem(API_KEY_STORAGE, value.trim());
    else localStorage.removeItem(API_KEY_STORAGE);
  } catch {
    /* localStorage unavailable */
  }
}

function authHeaders(): Record<string, string> {
  const key = getApiKey();
  return key ? { Authorization: `Bearer ${key}` } : {};
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function http<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...authHeaders(),
    ...((options.headers as Record<string, string>) || {}),
  };
  let response: Response;
  try {
    response = await fetch(path, { ...options, headers });
  } catch {
    throw new ApiError(`Cannot reach the ModelGuard API at ${path}`, 0);
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") detail = body.detail;
      else if (body.detail) detail = JSON.stringify(body.detail);
    } catch {
      /* keep default */
    }
    throw new ApiError(detail, response.status);
  }
  return (await response.json()) as T;
}

function queryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  });
  const text = search.toString();
  return text ? `?${text}` : "";
}

export async function downloadFile(path: string, filename: string): Promise<void> {
  const response = await fetch(path, { headers: authHeaders() });
  if (!response.ok) throw new ApiError(`Download failed: ${response.status}`, response.status);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

export const api = {
  overview: (range: string) => http<Overview>(`/api/overview?range=${encodeURIComponent(range)}`),
  system: () => http<SystemInfo>("/api/system"),

  traces: (params: Record<string, string | number | undefined>) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    return http<{ items: TraceSummary[]; total: number; limit: number; offset: number }>(
      `/api/traces?${search.toString()}`,
    );
  },
  traceModels: () => http<{ items: string[] }>("/api/traces/models"),
  traceUsers: (source?: string) =>
    http<{ items: UserUsageItem[]; total_users: number }>(
      source ? `/api/traces/users?source=${encodeURIComponent(source)}` : "/api/traces/users",
    ),
  providerUsage: () => http<{ items: ProviderUsageItem[] }>("/api/traces/provider-usage"),
  trace: (id: string) => http<TraceBundle>(`/api/traces/${id}`),

  providers: () => http<{ items: Provider[] }>("/api/providers"),
  providerPresets: () => http<{ items: ProviderPreset[] }>("/api/providers/presets"),
  createProvider: (body: Record<string, unknown>) =>
    http<Provider>("/api/providers", { method: "POST", body: JSON.stringify(body) }),
  updateProvider: (id: string, body: Record<string, unknown>) =>
    http<Provider>(`/api/providers/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteProvider: (id: string) =>
    http<{ deleted: string }>(`/api/providers/${id}`, { method: "DELETE" }),
  testProviderConnection: (body: Record<string, unknown>) =>
    http<ProviderTestResult>("/api/providers/test-connection", { method: "POST", body: JSON.stringify(body) }),
  testProvider: (id: string, body?: { stream?: boolean; model?: string | null }) =>
    http<ProviderTestResult>(`/api/providers/${id}/test`, {
      method: "POST",
      body: JSON.stringify(body || {}),
    }),
  syncProviderModels: (id: string) =>
    http<ProviderSyncResult>(`/api/providers/${id}/sync-models`, { method: "POST" }),

  keys: () => http<{ items: ApiKey[] }>("/api/keys"),
  createKey: (name: string, options: { user_id?: string; role?: Role; expires_at?: string } = {}) =>
    http<ApiKey>("/api/keys", { method: "POST", body: JSON.stringify({ name, ...options }) }),
  revokeKey: (id: string) => http<{ revoked: string }>(`/api/keys/${id}`, { method: "DELETE" }),

  authMe: () => http<AuthContext>("/api/auth/me"),
  users: () => http<{ items: User[] }>("/api/users"),
  createUser: (body: { email: string; display_name?: string; role: Role; workspace_id?: string }) =>
    http<User>("/api/users", { method: "POST", body: JSON.stringify(body) }),
  updateUser: (id: string, body: { display_name?: string; role?: Role; status?: "active" | "disabled" }) =>
    http<User>(`/api/users/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  disableUser: (id: string) => http<{ disabled: string }>(`/api/users/${id}`, { method: "DELETE" }),
  userKeys: (id: string) => http<{ items: ApiKey[] }>(`/api/users/${id}/keys`),

  retention: () => http<RetentionStatus>("/api/system/retention"),
  retentionRuns: (limit = 20) => http<{ items: RetentionRun[] }>(`/api/system/retention/runs?limit=${limit}`),
  runRetention: (dryRun = false) =>
    http<RetentionRun & { cutoffs: Record<string, string | null> }>(
      `/api/system/retention/run?dry_run=${dryRun ? "true" : "false"}`,
      { method: "POST" },
    ),

  datasets: () => http<{ items: EvalDataset[] }>("/api/datasets"),
  dataset: (id: string) => http<EvalDataset>(`/api/datasets/${id}`),
  createDataset: (body: { name: string; description: string; cases: unknown[]; kind?: string; version?: string }) =>
    http<EvalDataset>("/api/datasets", { method: "POST", body: JSON.stringify(body) }),
  importBenchmark: (body: { name: string; benchmark: string; description?: string; payload: unknown }) =>
    http<EvalDataset>("/api/datasets/import-benchmark", { method: "POST", body: JSON.stringify(body) }),
  evolveFromFailure: (body: {
    dataset_id?: string;
    dataset_name?: string;
    trace_id?: string;
    session_id?: string;
    case_name?: string;
    expected?: string;
    extra_forbidden?: string[];
  }) =>
    http<{ dataset: EvalDataset; case: Record<string, unknown>; idempotent_replay: boolean }>(
      "/api/datasets/evolve-from-failure",
      { method: "POST", body: JSON.stringify(body) },
    ),
  deleteDataset: (id: string) =>
    http<{ deleted: string }>(`/api/datasets/${id}`, { method: "DELETE" }),

  evalRuns: () => http<{ items: EvalRun[] }>("/api/eval-runs"),
  evalRun: (id: string) => http<EvalRunDetail>(`/api/eval-runs/${id}`),
  createEvalRun: (body: Record<string, unknown>) =>
    http<EvalRun>("/api/eval-runs", { method: "POST", body: JSON.stringify(body) }),
  reviewEvalResult: (runId: string, resultId: string, verdict: "pass" | "fail", note = "") =>
    http<import("./types").EvalResult>(`/api/eval-runs/${runId}/results/${resultId}/review`, {
      method: "POST",
      body: JSON.stringify({ verdict, note }),
    }),
  deleteEvalRun: (id: string) =>
    http<{ deleted: string }>(`/api/eval-runs/${id}`, { method: "DELETE" }),
  compareRuns: (left: string, right: string) =>
    http<CompareResponse>(`/api/eval-runs/${left}/compare/${right}`),

  probeSuites: () => http<{ items: ProbeSuite[] }>("/api/probe-suites"),
  probeRuns: () => http<{ items: ProbeRun[] }>("/api/probe-runs"),
  probeRun: (id: string) => http<ProbeRun & { suite_detail: ProbeSuite | null; results: import("./types").ProbeResult[] }>(`/api/probe-runs/${id}`),
  createProbeRun: (body: Record<string, unknown>) =>
    http<ProbeRun>("/api/probe-runs", { method: "POST", body: JSON.stringify(body) }),
  deleteProbeRun: (id: string) =>
    http<{ deleted: string }>(`/api/probe-runs/${id}`, { method: "DELETE" }),

  auditSessions: () => http<{ items: AuditSession[] }>("/api/audit/sessions"),
  auditSession: (id: string) => http<SessionDetail>(`/api/audit/sessions/${encodeURIComponent(id)}`),
  sessionGovernance: (id: string) =>
    http<SessionGovernance>(`/api/audit/sessions/${encodeURIComponent(id)}/governance`),
  auditEvents: (params: Record<string, string | number | undefined> = {}) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    return http<{ items: AuditEvent[] }>(`/api/audit/events?${search.toString()}`);
  },
  auditFindings: (limit = 100) => http<{ items: import("./types").AuditFinding[] }>(`/api/audit/findings?limit=${limit}`),

  sandboxOverview: () => http<SandboxOverview>("/api/sandbox/overview"),
  sandboxSnapshots: (params: Record<string, string | number | undefined> = {}) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    return http<{ items: SandboxSnapshot[] }>(`/api/sandbox/snapshots?${search.toString()}`);
  },
  sandboxSnapshot: (id: string) => http<SandboxSnapshot>(`/api/sandbox/snapshots/${encodeURIComponent(id)}`),
  sandboxLeakProbes: (limit = 20) => http<{ items: ProbeRun[] }>(`/api/sandbox/leak-probes?limit=${limit}`),
  sandboxBaselines: () => http<{ items: SandboxBaseline[]; default: SandboxBaseline }>("/api/sandbox/baselines"),
  createSandboxBaseline: (body: Record<string, unknown>) =>
    http<SandboxBaseline>("/api/sandbox/baselines", { method: "POST", body: JSON.stringify(body) }),
  deleteSandboxBaseline: (id: string) =>
    http<{ deleted: string }>(`/api/sandbox/baselines/${id}`, { method: "DELETE" }),

  notificationMeta: () => http<NotificationMeta>("/api/notifications/meta"),
  subscriptions: () => http<{ items: NotificationSubscription[] }>("/api/notifications/subscriptions"),
  createSubscription: (body: Record<string, unknown>) =>
    http<NotificationSubscription>("/api/notifications/subscriptions", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateSubscription: (id: string, body: Record<string, unknown>) =>
    http<NotificationSubscription>(`/api/notifications/subscriptions/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteSubscription: (id: string) =>
    http<{ deleted: string }>(`/api/notifications/subscriptions/${id}`, { method: "DELETE" }),
  testSubscription: (id: string) =>
    http<NotificationDelivery>(`/api/notifications/subscriptions/${id}/test`, { method: "POST" }),
  notificationEvents: (params: Record<string, string | number | undefined> = {}) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    return http<{ items: NotificationEventItem[]; total: number; limit: number; offset: number }>(
      `/api/notifications/events?${search.toString()}`,
    );
  },
  notificationEvent: (id: string) =>
    http<NotificationEventDetail>(`/api/notifications/events/${id}`),
  notificationDeliveries: (params: Record<string, string | number | undefined> = {}) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    return http<{ items: NotificationDelivery[] }>(`/api/notifications/deliveries?${search.toString()}`);
  },
  retryDelivery: (id: string) =>
    http<NotificationDelivery>(`/api/notifications/deliveries/${id}/retry`, { method: "POST" }),
  bitableSyncs: (limit = 50) => http<{ items: BitableSyncRecord[] }>(`/api/notifications/bitable-syncs?limit=${limit}`),
  retryBitableSync: (id: string) =>
    http<BitableSyncRecord>(`/api/notifications/bitable-syncs/${id}/retry`, { method: "POST" }),

  integrations: () => http<IntegrationStatus>("/api/integrations"),
  integrationExports: (limit = 50) =>
    http<{ items: TraceExportRecord[]; enabled: boolean }>(`/api/integrations/exports?limit=${limit}`),
  retryExports: () => http<{ requeued: number }>("/api/integrations/exports/retry", { method: "POST" }),
  importGarakReport: (text: string, target?: string) => {
    const query = target && target.trim() ? `?target=${encodeURIComponent(target.trim())}` : "";
    return http<GarakImportResult>(`/api/integrations/garak/import${query}`, {
      method: "POST",
      headers: { "Content-Type": "text/plain" },
      body: text,
    });
  },
  importDeepEvalReport: (text: string, target?: string) => {
    const query = target && target.trim() ? `?target=${encodeURIComponent(target.trim())}` : "";
    return http<DeepEvalImportResult>(`/api/integrations/deepeval/import${query}`, {
      method: "POST",
      headers: { "Content-Type": "text/plain" },
      body: text,
    });
  },
  importFalcoAlerts: (text: string, sessionId?: string) => {
    const query = sessionId && sessionId.trim() ? `?session_id=${encodeURIComponent(sessionId.trim())}` : "";
    return http<FalcoImportResult>(`/api/integrations/falco/alerts${query}`, {
      method: "POST",
      headers: { "Content-Type": "text/plain" },
      body: text,
    });
  },

  toolGateOverview: () => http<ToolGateOverview>("/api/tool-gate/overview"),
  toolPolicies: () => http<{ items: ToolPolicy[] }>("/api/tool-gate/policies"),
  createToolPolicy: (payload: ToolPolicyInput) =>
    http<ToolPolicy>("/api/tool-gate/policies", { method: "POST", body: JSON.stringify(payload) }),
  updateToolPolicy: (id: string, payload: Partial<ToolPolicyInput>) =>
    http<ToolPolicy>(`/api/tool-gate/policies/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteToolPolicy: (id: string) =>
    http<{ deleted: string }>(`/api/tool-gate/policies/${id}`, { method: "DELETE" }),
  checkToolCall: (payload: {
    tool: string;
    arguments?: unknown;
    session_id?: string;
    agent?: string;
    trace_id?: string;
  }) => http<ToolCheckResult>("/api/tool-gate/check", { method: "POST", body: JSON.stringify(payload) }),
  toolDecisions: (params: Record<string, string | number | undefined> = {}) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    const suffix = search.toString() ? `?${search.toString()}` : "";
    return http<{ items: ToolDecision[] }>(`/api/tool-gate/decisions${suffix}`);
  },
  toolApprovals: (status?: string, limit = 100) => {
    const search = new URLSearchParams({ limit: String(limit) });
    if (status) search.set("status", status);
    return http<{ items: ToolApproval[] }>(`/api/tool-approvals?${search.toString()}`);
  },
  decideToolApproval: (id: string, approve: boolean, payload: { decided_by?: string; note?: string } = {}) =>
    http<ToolApproval>(`/api/tool-approvals/${id}/${approve ? "approve" : "deny"}`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  claimToolApproval: (id: string, payload: { tool: string; arguments?: unknown; session_id?: string; agent?: string }) =>
    http<{ approval_id: string; decision_id: string | null; execution_token: string; arguments_hash: string }>(
      `/api/tool-approvals/${id}/claim`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  toolExecutions: (params: Record<string, string | number | boolean | undefined> = {}) => {
    const search = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
      if (value !== undefined && value !== "") search.set(key, String(value));
    });
    const suffix = search.toString() ? `?${search.toString()}` : "";
    return http<{ items: ToolExecution[] }>(`/api/tool-gate/executions${suffix}`);
  },
  toolProfiles: () => http<{ items: ToolProfile[] }>("/api/tool-gate/profiles"),
  applyToolProfile: (id: string) =>
    http<{ profile_id: string; policies: ToolPolicy[] }>(`/api/tool-gate/profiles/${encodeURIComponent(id)}/apply`, {
      method: "POST",
    }),

  closedLoopOverview: () => http<ClosedLoopOverview>("/api/closed-loop/overview"),
  closedLoopMetrics: () => http<GovernanceMetrics>("/api/closed-loop/metrics"),
  sessionRisk: (sessionId: string) =>
    http<SessionRisk>(`/api/closed-loop/sessions/${encodeURIComponent(sessionId)}/risk`),
  sessionTimeline: (sessionId: string) =>
    http<{ session_id: string; status: string; risk: SessionRisk; timeline: TimelineItem[] }>(
      `/api/closed-loop/sessions/${encodeURIComponent(sessionId)}/timeline`,
    ),
  sessionControl: (sessionId: string) =>
    http<{
      session_id: string;
      active_lock: SessionLock | null;
      locks: SessionLock[];
      kill_switch_actions: KillSwitchAction[];
    }>(`/api/closed-loop/sessions/${encodeURIComponent(sessionId)}/control`),
  revokeSession: (sessionId: string, payload: { reason?: string; status?: "revoked" | "frozen" }) =>
    http<{
      session_id: string;
      active_lock: SessionLock | null;
      locks: SessionLock[];
      kill_switch_actions: KillSwitchAction[];
      lock: SessionLock;
    }>(`/api/closed-loop/sessions/${encodeURIComponent(sessionId)}/revoke`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  releaseSession: (sessionId: string) =>
    http<{
      session_id: string;
      active_lock: SessionLock | null;
      locks: SessionLock[];
      kill_switch_actions: KillSwitchAction[];
      released: number;
    }>(`/api/closed-loop/sessions/${encodeURIComponent(sessionId)}/release`, {
      method: "POST",
    }),
  killSwitchActions: (sessionId?: string, limit = 50) => {
    const search = new URLSearchParams({ limit: String(limit) });
    if (sessionId) search.set("session_id", sessionId);
    return http<{
      items: KillSwitchAction[];
      summary: { actions: number; executed: number; active_locks: number; avg_latency_ms: number | null };
    }>(`/api/closed-loop/kill-switch/actions?${search.toString()}`);
  },
  boundaryExperiments: (limit = 20) =>
    http<{ items: BoundaryExperiment[] }>(`/api/closed-loop/experiments?limit=${limit}`),
  createBoundaryExperiment: (payload: Record<string, unknown>) =>
    http<BoundaryExperiment>("/api/closed-loop/experiments", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  simulateBoundaryExperiment: (name?: string) => {
    const query = name && name.trim() ? `?name=${encodeURIComponent(name.trim())}` : "";
    return http<BoundaryExperiment>(`/api/closed-loop/experiments/simulate${query}`, { method: "POST" });
  },

  promptAssets: (params: { asset_type?: string; status?: string } = {}) =>
    http<{ items: PromptAsset[] }>(`/api/prompts${queryString(params)}`),
  createPromptAsset: (body: {
    name: string;
    asset_type: "prompt" | "skill";
    description?: string;
    workspace_id?: string;
  }) => http<PromptAsset>("/api/prompts", { method: "POST", body: JSON.stringify(body) }),
  promptAsset: (id: string) => http<PromptAsset>(`/api/prompts/${encodeURIComponent(id)}`),
  createPromptVersion: (
    assetId: string,
    body: {
      content?: string;
      change_note?: string;
      created_by?: string;
      trigger_description?: string;
      trigger_keywords?: string[];
      declared_tools?: string[];
      package_files?: Array<{
        path: string;
        content?: string;
        content_base64?: string;
        executable?: boolean;
      }>;
    },
  ) =>
    http<{ version: PromptVersion; asset: PromptAsset }>(`/api/prompts/${encodeURIComponent(assetId)}/versions`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  promptVersionPackage: (assetId: string, version: string) =>
    http<PromptPackage>(
      `/api/prompts/${encodeURIComponent(assetId)}/versions/${encodeURIComponent(version)}/package`,
    ),
  parsePromptPackageArchive: (file: File) =>
    http<{
      files: Array<{
        path: string;
        content_base64: string;
        size: number;
        sha256: string;
        kind: string;
        executable: boolean;
      }>;
      count: number;
      total_bytes: number;
    }>("/api/prompts/package-files/parse", {
      method: "POST",
      headers: { "Content-Type": "application/zip" },
      body: file,
    }),
  promptDiff: (assetId: string, fromVersion?: string, toVersion?: string) =>
    http<PromptDiff>(
      `/api/prompts/${encodeURIComponent(assetId)}/diff${queryString({
        from_version: fromVersion,
        to_version: toVersion,
      })}`,
    ),
  promptReleases: (assetId: string) =>
    http<{ asset_id: string; items: PromptRelease[] }>(
      `/api/prompts/${encodeURIComponent(assetId)}/releases`,
    ),
  rolloutPrompt: (assetId: string, body: PromptRolloutRequest) =>
    http<PromptReleaseResponse>(`/api/prompts/${encodeURIComponent(assetId)}/rollout`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  promotePrompt: (assetId: string, body: PromptReleaseRequest) =>
    http<PromptReleaseResponse>(`/api/prompts/${encodeURIComponent(assetId)}/promote`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  rollbackPrompt: (
    assetId: string,
    body: PromptReleaseRequest & { target_version?: string; mode?: "normal" | "emergency" },
  ) =>
    http<PromptReleaseResponse>(`/api/prompts/${encodeURIComponent(assetId)}/rollback`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  clearPromptOverride: (assetId: string, body: PromptReleaseRequest) =>
    http<PromptReleaseResponse>(`/api/prompts/${encodeURIComponent(assetId)}/clear-override`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  promptExperiments: (assetId?: string) =>
    http<{ items: PromptExperiment[] }>(
      `/api/prompt-experiments${queryString({ asset_id: assetId })}`,
    ),
  promptExperiment: (id: string) =>
    http<PromptExperiment>(`/api/prompt-experiments/${encodeURIComponent(id)}`),
  createPromptExperiment: (assetId: string, body: PromptExperimentCreate) =>
    http<PromptExperiment>(`/api/prompts/${encodeURIComponent(assetId)}/ablation-eval`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  retryPromptExperiment: (id: string) =>
    http<PromptExperiment>(`/api/prompt-experiments/${encodeURIComponent(id)}/retry`, {
      method: "POST",
    }),
  promptGateReport: (experimentId: string) =>
    http<GateReport>(`/api/prompt-experiments/${encodeURIComponent(experimentId)}/gate-report`),
  promptAbStats: (
    assetId: string,
    params: {
      experiment_id?: string;
      version_id?: string;
      variant?: string;
      model?: string;
      app?: string;
      provider_id?: string;
      start_time?: string;
      end_time?: string;
    } = {},
  ) =>
    http<PromptAbStats>(`/api/prompts/${encodeURIComponent(assetId)}/ab-stats${queryString(params)}`),

  seedDemo: (force = false) =>
    http<DemoSeedResult>("/api/demo/seed", { method: "POST", body: JSON.stringify({ force }) }),
};