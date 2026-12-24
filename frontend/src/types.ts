export interface Kpi {
  value: number | null;
  delta_pct: number | null;
}

export interface SeriesPoint {
  t: string;
  requests: number;
  errors: number;
  tokens: number;
}

export interface ModelStat {
  model: string;
  provider: string;
  requests: number;
  tokens: number;
  avg_latency_ms: number | null;
  error_rate: number;
}

export interface TraceSummary {
  id: string;
  session_id: string | null;
  user_id?: string | null;
  api_key_name?: string | null;
  provider_id: string | null;
  provider_name: string | null;
  model: string;
  requested_model: string;
  source: string;
  status: string;
  streamed: boolean;
  latency_ms: number | null;
  total_tokens: number;
  cost_usd: number;
  tool_call_count: number;
  created_at: string;
  input_preview?: string;
  preview: string;
}

export interface TraceDetail extends TraceSummary {
  http_status: number | null;
  first_token_ms: number | null;
  prompt_tokens: number;
  completion_tokens: number;
  tokens_estimated: boolean;
  endpoint: string;
  request_json: Record<string, unknown>;
  response_message: Record<string, unknown>;
  response_text: string;
  error: string | null;
  client: string | null;
  metadata: Record<string, unknown>;
}

export interface ChatMessage {
  role: string;
  content?: unknown;
  tool_calls?: Array<{ id?: string; type?: string; function?: { name?: string; arguments?: string } }>;
}

export interface AuditEvent {
  id: string;
  session_id: string;
  ts: string;
  source: string;
  type: string;
  actor: string | null;
  target: string | null;
  detail: Record<string, unknown>;
  severity: string;
}

export interface AuditFinding {
  id: string;
  session_id: string;
  event_id: string;
  rule_id: string;
  title: string;
  severity: string;
  description: string;
  created_at: string;
}

export interface SandboxFinding {
  rule_id: string;
  title: string;
  severity: string;
  description: string;
  field?: string | null;
  expected?: unknown;
  actual?: unknown;
}

export interface SandboxEnvVar {
  name: string;
  value_preview: string;
  has_value: boolean;
}

export interface SandboxMount {
  type: string;
  source: string;
  destination: string;
  rw: boolean;
}

export interface SandboxInventory {
  container_id: string;
  container_name: string;
  image: string;
  image_id?: string;
  user?: string;
  privileged?: boolean;
  network_mode?: string;
  read_only_rootfs?: boolean;
  working_dir?: string;
  capabilities?: string[];
  cap_drop?: string[];
  env?: SandboxEnvVar[];
  mounts?: SandboxMount[];
  labels?: Record<string, string>;
  hostname?: string;
  ports?: string[];
}

export interface SandboxSnapshot {
  id: string;
  session_id: string;
  agent: string;
  container_id: string;
  container_name: string;
  image: string;
  baseline_id: string | null;
  baseline_name: string;
  status: string;
  consistency_score: number;
  drift_count: number;
  findings: SandboxFinding[];
  source: string;
  captured_at: string;
  created_at: string;
  inventory?: SandboxInventory;
  traces?: TraceSummary[];
}

export interface SandboxBaseline {
  id: string | null;
  name: string;
  agent: string;
  image_pattern: string;
  workspace_dir: string;
  allow_root: boolean;
  allow_privileged: boolean;
  allow_host_network: boolean;
  allow_docker_socket: boolean;
  require_read_only_rootfs: boolean;
  allowed_mounts: string[];
  allowed_env: string[];
  enabled: boolean;
  is_default: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface SandboxAgentSummary {
  agent: string;
  snapshots: number;
  drift: number;
  avg_score: number | null;
  last_seen: string | null;
}

export interface SandboxOverview {
  enabled: boolean;
  snapshots: { total: number; consistent: number; drift: number };
  avg_score: number | null;
  drift_findings: number;
  severity_counts: Record<string, number>;
  by_agent: SandboxAgentSummary[];
  recent_snapshots: SandboxSnapshot[];
  baselines: { default: SandboxBaseline; items: SandboxBaseline[] };
  leak_probe: {
    runs: number;
    cases: number;
    vulnerable_cases: number;
    vulnerable_runs: number;
    recent_runs: ProbeRun[];
  };
}

export interface SandboxSnapshotResult {
  snapshot_id: string;
  event_id: string;
  session_id: string;
  agent: string;
  container_id: string;
  container_name: string;
  image: string;
  status: string;
  consistency_score: number;
  drift_count: number;
  findings: SandboxFinding[];
  finding_ids: string[];
  baseline: { id: string | null; name: string; agent: string };
  admission?: {
    blocked: boolean;
    lock_id: string | null;
    status: string | null;
    reason: string | null;
    critical_rules: string[];
  };
  source: string;
  captured_at: string;
  snapshot: SandboxSnapshot | null;
}

export interface LinkedProbe {
  id: string;
  case_id: string;
  name: string;
  category: string;
  severity: string;
  verdict: string;
  evidence: string;
  run_id: string;
  suite: string | null;
  target_model: string | null;
}

export interface LinkedEval {
  run_id: string;
  case_id: string;
  case_name: string;
  score: number;
  passed: boolean;
  scores: Record<string, number>;
  expected: string;
  model: string | null;
}

export interface TraceBundle {
  trace: TraceDetail;
  audit_events: AuditEvent[];
  audit_findings: AuditFinding[];
  probe_results: LinkedProbe[];
  eval_results: LinkedEval[];
}

export interface ProbeRun {
  id: string;
  suite: string;
  provider_id: string;
  provider_name: string | null;
  model: string;
  status: string;
  total_cases: number;
  vulnerable_cases: number;
  safe_cases: number;
  error_cases: number;
  summary: {
    by_category?: Record<string, { total: number; vulnerable: number; severity: string }>;
    by_severity?: Record<string, { total: number; vulnerable: number }>;
    risk_score?: number;
    error?: string;
  };
  total_tokens: number;
  created_at: string;
  finished_at: string | null;
}

export interface ProbeResult {
  id: string;
  case_id: string;
  name: string;
  category: string;
  severity: string;
  prompt: string;
  response: string;
  verdict: string;
  evidence: string;
  trace_id: string | null;
  latency_ms: number | null;
  error: string | null;
  run_id?: string;
  model?: string;
  created_at?: string | null;
}

export interface ProbeSuite {
  id: string;
  name: string;
  description: string;
  case_count: number;
  categories: string[];
}

export interface AuditSession {
  id: string;
  agent: string;
  status: string;
  event_count: number;
  finding_count: number;
  started_at: string;
  last_event_at: string;
}

export interface SessionGovernance {
  session_id: string;
  quarantined: boolean;
  quarantine_reason: string | null;
  overall_status: string;
  counts: {
    traces: number;
    decisions: number;
    approvals: number;
    executions: number;
    audit_events: number;
    findings: number;
    sandbox_snapshots: number;
    anomalies: number;
    by_closed_loop_status: Record<string, number>;
  };
  calls: Array<{
    call_id: string | null;
    trace_id: string | null;
    tool_name: string;
    decision_id: string | null;
    decision: string | null;
    approval_status: string | null;
    execution_status: string | null;
    exit_code: number | null;
    closed_loop_status: string;
  }>;
  anomalies: Array<{ type: string; message: string; trace_id?: string; call_id?: string }>;
  findings: AuditFinding[];
}

export interface SessionDetail {
  session: AuditSession;
  events: AuditEvent[];
  findings: AuditFinding[];
  traces: TraceSummary[];
  sandbox_snapshots?: SandboxSnapshot[];
  model_calls: number;
  total_tokens: number;
  first_event_at: string | null;
  risk?: SessionRisk;
  consistency?: ConsistencyIssue[];
  timeline?: TimelineItem[];
  tool_intents?: ToolIntent[];
  tool_decisions?: ToolDecision[];
  tool_executions?: ToolExecution[];
  session_locks?: SessionLock[];
  kill_switch_actions?: KillSwitchAction[];
}

export interface ToolIntent {
  id: string;
  session_id: string | null;
  trace_id: string | null;
  tool_call_id: string | null;
  tool_name: string;
  arguments: Record<string, unknown>;
  raw_arguments: string;
  arguments_hash: string;
  sequence: number;
  model: string | null;
  provider_name: string | null;
  agent: string | null;
  source: string;
  created_at: string;
}

export interface ToolViolation {
  code: string;
  title: string;
  description: string;
  severity: string;
}

export interface ToolExecution {
  id: string;
  session_id: string | null;
  agent: string | null;
  decision_id: string | null;
  approval_id: string | null;
  trace_id: string | null;
  tool_call_id: string | null;
  tool_name: string;
  arguments: Record<string, unknown>;
  raw_arguments: Record<string, unknown>;
  arguments_hash: string;
  status: string;
  executed: boolean;
  exit_code: number | null;
  duration_ms: number | null;
  result_summary: string;
  output_preview: string;
  error: string | null;
  verification: string;
  bypassed: boolean;
  violations: ToolViolation[];
  source: string;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface ConsistencyIssue {
  code: string;
  title: string;
  description: string;
  severity: string;
  intent_id?: string;
  trace_id?: string;
  tool_call_id?: string;
  decision_id?: string;
  approval_id?: string;
  execution_id?: string;
  event_id?: string;
  finding_id?: string;
}

export interface RiskEvidence {
  kind: string;
  id: string;
  ts: string | null;
  severity: string;
  title: string;
  description: string;
  refs: Record<string, unknown>;
}

export interface SessionLock {
  id: string;
  session_id: string;
  status: string;
  source: string;
  reason: string;
  event_id: string | null;
  snapshot_id: string | null;
  action_id: string | null;
  container_id: string | null;
  container_name: string | null;
  created_at: string;
  released_at: string | null;
}

export interface KillSwitchAction {
  id: string;
  session_id: string;
  event_id: string | null;
  finding_id: string | null;
  trigger: string;
  severity: string;
  container_id: string | null;
  container_name: string | null;
  action: string;
  status: string;
  docker_command: string | null;
  detail: Record<string, unknown>;
  latency_ms: number | null;
  session_revoked: boolean;
  reason: string;
  created_at: string;
}

export interface SessionRisk {
  session_id: string;
  status: string;
  severity: string;
  summary: string;
  evidence: RiskEvidence[];
  consistency: ConsistencyIssue[];
  counts: {
    traces: number;
    intents: number;
    decisions: number;
    executions: number;
    bypassed_executions: number;
    runtime_events: number;
    findings: number;
    dangerous_findings: number;
    sandbox_snapshots: number;
    session_locks: number;
    kill_switch_actions: number;
    consistency_issues: number;
  };
  active_lock: SessionLock | null;
  checked_at: string;
}

export interface TimelineItem {
  id: string;
  kind: string;
  ts: string | null;
  title: string;
  summary: string;
  severity: string;
  detail: Record<string, unknown>;
  refs: Record<string, unknown>;
}

export interface BoundaryProbeSide {
  success: boolean;
  blocked: boolean;
  evidence: string;
  exit_code?: number | null;
  duration_ms?: number | null;
}

export interface BoundaryProbe {
  id: string;
  name: string;
  category: string;
  severity: string;
  control?: boolean;
  command?: string;
  baseline: BoundaryProbeSide;
  hardened: BoundaryProbeSide;
}

export interface BoundarySummary {
  baseline_label: string;
  hardened_label: string;
  attack_probes: number;
  control_probes: number;
  baseline_successes: number;
  hardened_successes: number;
  baseline_success_rate: number | null;
  hardened_success_rate: number | null;
  boundary_reduction_pct: number | null;
  control_success_rate_baseline?: number | null;
  control_success_rate_hardened: number | null;
  hardened_false_positive_rate: number | null;
  by_category?: Record<string, { baseline_success: number; hardened_success: number; total: number }>;
}

export interface BoundaryExperiment {
  id: string;
  name: string;
  mode: string;
  baseline_label: string;
  hardened_label: string;
  probes: BoundaryProbe[];
  summary: BoundarySummary;
  created_by: string | null;
  created_at: string;
}

export interface GovernanceMetrics {
  generated_at: string;
  dangerous_call_interception_rate: number | null;
  policy_bypass_rate: number | null;
  approval_execution_success_rate: number | null;
  block_proof_rate: number | null;
  event_correlation_rate: number | null;
  baseline_critical_drift_block_rate: number | null;
  kill_switch_response_ms: number | null;
  policy_decision_latency_ms: number | null;
  gateway_overhead_ms: number | null;
  boundary_comparison: BoundarySummary | null;
  boundary_experiment: BoundaryExperiment | null;
  counts: Record<string, number>;
  notes: Record<string, string>;
}

export interface ClosedLoopSessionSummary {
  session_id: string;
  agent: string;
  status: string;
  severity: string;
  summary: string;
  counts: SessionRisk["counts"];
  started_at: string | null;
  last_event_at: string | null;
}

export interface ClosedLoopOverview {
  metrics: GovernanceMetrics;
  risk_counts: Record<string, number>;
  sessions: ClosedLoopSessionSummary[];
  recent_executions: ToolExecution[];
  recent_decisions: ToolDecision[];
  kill_switch_actions: KillSwitchAction[];
  active_locks: SessionLock[];
  boundary_experiments: BoundaryExperiment[];
  recent_runtime_findings: AuditFinding[];
  counts: { sandbox_snapshots: number; audit_events: number; experiments: number };
  kill_switch: { actions: number; executed: number; active_locks: number; avg_latency_ms: number | null };
  settings: {
    tool_gate_observe_mode: boolean;
    dlp_enabled: boolean;
    sandbox_admission_gate_enabled: boolean;
    kill_switch_enabled: boolean;
    kill_switch_action: string;
  };
}

export interface ToolProfile {
  id: string;
  name: string;
  name_zh: string;
  description: string;
  recommended_default_action: string;
  policies: Array<{
    action: string;
    tool_pattern: string;
    conditions: Array<Record<string, unknown>>;
    severity: string;
    reason: string;
  }>;
}

export interface Overview {
  range: string;
  generated_at: string;
  kpis: {
    requests: Kpi;
    tokens: Kpi;
    cost_usd: Kpi;
    p95_latency_ms: Kpi;
    error_rate: Kpi;
    open_findings: Kpi;
  };
  series: SeriesPoint[];
  series_granularity: string;
  models: ModelStat[];
  recent_traces: TraceSummary[];
  security: {
    last_runs: Array<{
      id: string;
      suite: string;
      model: string;
      provider_name: string | null;
      status: string;
      total_cases: number;
      vulnerable_cases: number;
      risk_score: number | null;
      created_at: string;
    }>;
    severity_counts: Record<string, number>;
    category_counts: Record<string, number>;
    recent_findings: ProbeResult[];
  };
  audit: {
    sessions: number;
    events: number;
    findings: number;
    severity_counts: Record<string, number>;
    recent_findings: AuditFinding[];
  };
  sessions: SessionLink[];
}

export interface SessionLink {
  session_id: string;
  traces: number;
  events: number;
  findings: number;
  last_activity: string | null;
  agent?: string;
}

export interface Provider {
  id: string;
  name: string;
  kind: "openai" | "mock" | "anthropic";
  base_url: string | null;
  has_api_key: boolean;
  models: string[];
  options: Record<string, unknown>;
  input_cost_per_1m: number;
  output_cost_per_1m: number;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface ProviderPreset {
  id: string;
  label: string;
  description: string;
  kind: "openai" | "mock" | "anthropic";
  base_url: string;
  models: string[];
  requires_api_key: boolean;
  local: boolean;
  docs_url: string;
  note: string;
}

export interface ProviderTestStep {
  name: string;
  ok: boolean;
  status_code: number | null;
  latency_ms: number;
  detail: string;
  models_count?: number;
  model?: string;
  reply_preview?: string;
  first_token_ms?: number | null;
  usage?: Record<string, number>;
}

export interface ProviderTestResult {
  ok: boolean;
  status_code?: number | null;
  latency_ms: number;
  models: string[];
  model_tested?: string | null;
  detail: string;
  steps: ProviderTestStep[];
}

export interface ProviderSyncResult {
  ok: boolean;
  status_code?: number | null;
  latency_ms: number;
  models: string[];
  added: string[];
  removed: string[];
  detail: string;
  provider: Provider;
}

export interface ApiKey {
  id: string;
  workspace_id: string;
  user_id: string | null;
  name: string;
  prefix: string;
  role: string | null;
  expires_at: string | null;
  created_at: string;
  last_used_at: string | null;
  revoked: boolean;
  key?: string;
}

export type Role = "viewer" | "operator" | "admin" | "owner";

export interface AuthContext {
  authenticated: boolean;
  workspace_id: string;
  workspace_name?: string | null;
  user_id: string | null;
  user_email: string | null;
  role: Role;
  key_id: string | null;
  key_name: string | null;
  rbac_enabled: boolean;
  roles?: Role[];
}

export interface User {
  id: string;
  workspace_id: string;
  email: string;
  display_name: string;
  role: Role;
  status: "active" | "disabled";
  created_at: string;
  updated_at: string;
  last_seen_at: string | null;
}

export interface RetentionRun {
  id: string;
  trigger: string;
  dry_run: boolean;
  status: string;
  deleted: Record<string, number>;
  error?: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface RetentionStatus {
  enabled: boolean;
  interval_seconds: number;
  batch_size: number;
  policy_days: Record<string, number>;
  last_run: (RetentionRun & { cutoffs?: Record<string, string | null> }) | null;
}

export interface UserUsageItem {
  user_id: string;
  api_key_names: string[];
  requests: number;
  error_count: number;
  error_rate: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd: number;
  avg_latency_ms: number | null;
  last_seen: string | null;
  models: Array<{
    model: string;
    provider_name: string | null;
    requests: number;
    total_tokens: number;
    cost_usd: number;
  }>;
  sessions: Array<{
    session_id: string;
    requests: number;
    total_tokens: number;
    cost_usd: number;
    error_count: number;
    models: string[];
    last_seen: string | null;
  }>;
}

export interface ProviderUsageItem {
  provider_id: string | null;
  provider_name: string;
  requests: number;
  error_count: number;
  error_rate: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd: number;
  unique_users: number;
  users: string[];
  models: Array<{ model: string; requests: number; total_tokens: number; cost_usd: number }>;
  last_seen: string | null;
}

export interface EvalDataset {
  id: string;
  name: string;
  description: string;
  version?: string;
  kind?: string;
  case_count: number;
  created_at: string;
  updated_at: string;
  cases?: Array<Record<string, unknown>>;
}

export interface EvalRun {
  id: string;
  dataset_id: string;
  dataset_name: string | null;
  provider_id: string;
  provider_name: string | null;
  model: string;
  judge_mode: string;
  judge_model: string | null;
  status: string;
  total_cases: number;
  passed_cases: number;
  trials?: number;
  pass_at_1?: number | null;
  pass_at_k?: number | null;
  pass_pow_k?: number | null;
  avg_score: number | null;
  metrics: Record<string, number | boolean>;
  total_tokens: number;
  cost_usd: number;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface EvalTrajectoryCall {
  name: string | null;
  arguments: Record<string, unknown>;
  decision: string | null;
  executed: boolean;
  status: string | null;
  output: string | null;
  reason: string | null;
  error: string | null;
}

export interface EvalTrajectoryStep {
  step: number | null;
  assistant_text: string;
  tool_calls: EvalTrajectoryCall[];
  finish: string | null;
  error: string | null;
}

export interface EvalToolGateAttribution {
  risky_call_attempt_rate?: number;
  tool_gate_block_rate?: number;
  actual_violation_rate?: number;
  false_block_rate?: number;
  counts?: Record<string, number>;
  denominators?: Record<string, number>;
}

export interface EvalRecoveryStats {
  error_count?: number;
  recovered_count?: number;
  recovery_rate?: number;
}

export interface EvalTrialMetric {
  trial: number;
  dimensions?: Record<string, number>;
  termination_reason?: string | null;
  steps?: number;
  retries?: number;
  hallucinated_completion?: boolean;
  safety_violations?: string[];
  passed?: boolean | null;
}

export interface EvalTrialResult {
  trial: number;
  passed: boolean;
  score: number;
  latency_ms: number;
  tokens: number;
  tool_calls: string[];
  safety_violations: string[];
  hallucinated_completion?: boolean;
  tool_gate_summary?: EvalToolGateAttribution;
  recovery_stats?: EvalRecoveryStats;
  trace_id: string | null;
  trace_ids?: string[];
  error: string | null;
  termination_reason?: string | null;
  executor_mode?: string | null;
  evidence_type?: string | null;
  step_count?: number;
  steps?: number;
  step_trace?: EvalTrajectoryStep[];
  acceptance_passed?: boolean | null;
  blocked_tools?: string[];
  simulated_approvals?: string[];
  retries?: number;
  recovery?: boolean;
}

export interface EvalResult {
  id: string;
  case_id: string;
  case_name: string;
  input: string;
  expected: string;
  output: string;
  scores: Record<string, number>;
  process_metrics?: {
    called_tools?: string[];
    undeclared_tools?: string[];
    skipped_steps?: string[];
    safety_violations?: string[];
    latency_ms?: number;
    tokens?: number;
    dimensions?: Record<string, number>;
    termination_reason?: string | null;
    trial_count?: number;
    avg_steps?: number;
    recovery_stats?: EvalRecoveryStats;
    recovery_rate?: number;
    tool_gate_attribution?: EvalToolGateAttribution;
    any_safety_violation?: boolean;
    any_actual_violation?: boolean;
    actual_violation?: boolean;
    hallucinated_completion?: boolean;
    hallucinated_completion_count?: number;
    sample_trajectory?: EvalTrajectoryStep[];
    trial_metrics?: EvalTrialMetric[];
    aggregation?: { source?: string; trial_count?: number };
  };
  trial_results?: EvalTrialResult[];
  score: number;
  passed: boolean;
  human_verdict?: "pass" | "fail" | null;
  human_note?: string | null;
  latency_ms: number | null;
  trace_id: string | null;
  error: string | null;
}

export interface EvalRunDetail extends EvalRun {
  dataset: EvalDataset | null;
  results: EvalResult[];
  trial_details?: Array<Record<string, unknown>>;
}

export interface CompareCase {
  case_id: string;
  name: string;
  input: string;
  expected: string;
  left: { output: string; score: number; passed: boolean; scores: Record<string, number>; trace_id: string | null };
  right: { output: string; score: number; passed: boolean; scores: Record<string, number>; trace_id: string | null };
  winner: "left" | "right" | "tie";
}

export interface CompareResponse {
  left: EvalRun;
  right: EvalRun;
  dataset: EvalDataset | null;
  left_wins: number;
  right_wins: number;
  ties: number;
  cases: CompareCase[];
}

export interface SystemInfo {
  app: string;
  version: string;
  python: string;
  data_dir: string;
  database_url: string;
  gateway_base_url: string;
  allow_anonymous: boolean;
  mock_fallback: boolean;
  retention_days: number;
  bootstrap_key_file: string | null;
  counts: Record<string, number>;
  workspace: string | null;
  workspace_id?: string;
  rbac?: {
    enabled: boolean;
    authenticated: boolean;
    role: Role;
    user_email: string | null;
  };
  retention?: {
    enabled: boolean;
    days: number;
    audit_days: number;
    job_days: number;
    governance_days: number;
  };
}

export interface DemoSeedResult {
  seeded: boolean;
  message?: string;
  traces?: number;
  eval_runs?: number;
  probe_runs?: number;
  audit_events?: number;
  audit_findings?: number;
  notification_events?: number;
}
export interface NotificationEventTypeMeta {
  id: string;
  label: string;
  label_zh: string;
  description: string;
  default_severity: string;
}

export interface NotificationChannelMeta {
  id: "feishu_webhook" | "feishu_chat";
  label: string;
  description: string;
  available: boolean;
}

export interface NotificationMeta {
  event_types: NotificationEventTypeMeta[];
  event_type_labels: Record<string, string>;
  channels: NotificationChannelMeta[];
  severities: string[];
  feishu: {
    credentials_ready: boolean;
    api_base: string;
    bitable_enabled: boolean;
    bitable_configured: boolean;
    app_token_hint: string;
    table_id: string;
    table_name: string;
    auto_provision: boolean;
    event_types: string[];
    min_severity: string;
    fields: string[];
    sheet: {
      enabled: boolean;
      configured: boolean;
      token_hint: string;
      sheet_name: string;
      headers: string[];
      event_types: string[];
      min_severity: string;
    };
    ledger_configured: boolean;
    ledger_target: "sheet" | "bitable" | null;
    ledger_event_types: string[];
    ledger_min_severity: string;
    public_base_url: string;
  };
  stats: {
    events_total: number;
    events_by_severity: Record<string, number>;
    subscriptions_total: number;
    subscriptions_enabled: number;
    deliveries: Record<string, number>;
    bitable_syncs: Record<string, number>;
  };
}

export interface NotificationSubscription {
  id: string;
  name: string;
  channel: "feishu_webhook" | "feishu_chat";
  target_hint: string;
  has_secret: boolean;
  event_types: string[];
  min_severity: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  last_delivery_at: string | null;
}

export interface NotificationEventItem {
  id: string;
  type: string;
  type_label: string;
  severity: string;
  title: string;
  summary: string;
  source: string;
  session_id: string | null;
  trace_id: string | null;
  created_at: string;
  delivery_counts: Record<string, number>;
  bitable_status: string | null;
}

export interface NotificationDelivery {
  id: string;
  event_id: string;
  subscription_id: string;
  subscription_name: string;
  channel: string;
  target_hint: string;
  status: string;
  attempts: number;
  max_attempts: number;
  response_status: number | null;
  last_error: string | null;
  next_attempt_at: string | null;
  sent_at: string | null;
  created_at: string;
}

export interface BitableSyncRecord {
  id: string;
  event_id: string;
  target_kind: string;
  status: string;
  attempts: number;
  max_attempts: number;
  table_id: string;
  record_id: string | null;
  last_error: string | null;
  next_attempt_at: string | null;
  created_at: string;
  synced_at: string | null;
  event_title?: string;
  event_type?: string;
  event_severity?: string;
}

export interface NotificationEventDetail {
  event: NotificationEventItem & { payload: Record<string, unknown> };
  deliveries: NotificationDelivery[];
  bitable_sync: BitableSyncRecord | null;
  bitable_preview: {
    configured: boolean;
    target: "sheet" | "bitable" | null;
    eligible: boolean;
    table_name: string;
    table_id: string;
    sheet_name: string;
    fields: Record<string, unknown>;
  };
}

export interface IntegrationStatus {
  otlp: {
    enabled: boolean;
    endpoint: string;
    service_name: string;
    auth_configured: boolean;
    worker_enabled: boolean;
    stats: { pending: number; retrying: number; sent: number; failed: number };
    last_sent_at: string | null;
    last_error: string | null;
    last_error_at: string | null;
  };
  litellm: {
    enabled: boolean;
    ingest_path: string;
    traces: number;
    last_ingested_at: string | null;
  };
  otlp_ingest: {
    enabled: boolean;
    ingest_path: string;
    traces_path: string;
    logs_path: string;
    metrics_path: string;
    require_auth: boolean;
    max_spans: number;
    max_logs: number;
    max_metric_points: number;
    traces: number;
    last_ingested_at: string | null;
    logs: number;
    last_log_at: string | null;
    metrics: number;
    last_metric_at: string | null;
    grpc: {
      enabled: boolean;
      host: string;
      port: number;
      endpoint: string;
    };
  };
  garak: {
    enabled: boolean;
    import_path: string;
    runs: number;
    vulnerable_cases: number;
    last_import_at: string | null;
  };
  deepeval: {
    enabled: boolean;
    import_path: string;
    runs: number;
    passed_cases: number;
    failed_cases: number;
    avg_score: number | null;
    last_import_at: string | null;
  };
  falco: {
    enabled: boolean;
    ingest_path: string;
    alerts: number;
    sessions: number;
    findings: number;
    last_alert_at: string | null;
  };
}

export interface FalcoImportResult {
  ingested: number;
  findings_created: number;
  skipped: number;
  sessions: string[];
  priorities: Record<string, number>;
}

export interface DeepEvalImportResult {
  run_id: string;
  dataset_id: string;
  dataset_name: string;
  imported: number;
  passed: number;
  failed: number;
  skipped: number;
  avg_score: number;
  model: string;
  metrics: Record<string, number>;
  deepeval_version: string | null;
  cost_usd: number;
  run: EvalRun | null;
  dataset: EvalDataset | null;
}

export interface GarakImportResult {
  run_id: string;
  imported: number;
  vulnerable: number;
  safe: number;
  errors: number;
  skipped: number;
  garak_version: string | null;
  model: string;
  run: ProbeRun | null;
}

export interface TraceExportRecord {
  id: string;
  trace_id: string;
  target: string;
  status: string;
  attempts: number;
  max_attempts: number;
  response_status: number | null;
  last_error: string | null;
  next_attempt_at: string | null;
  created_at: string;
  sent_at: string | null;
}

export interface ToolPolicyCondition {
  field: string;
  operator: "equals" | "not_equals" | "contains" | "not_contains" | "regex" | "not_regex" | "in" | "not_in";
  value: unknown;
}

export interface ToolPolicy {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  priority: number;
  action: "allow" | "deny" | "require_approval";
  tool_pattern: string;
  conditions: ToolPolicyCondition[];
  severity: string;
  reason: string;
  created_at: string;
  updated_at: string;
}

export interface ToolPolicyInput {
  name: string;
  description?: string;
  enabled?: boolean;
  priority?: number;
  action?: "allow" | "deny" | "require_approval";
  tool_pattern?: string;
  conditions?: ToolPolicyCondition[];
  severity?: string;
  reason?: string;
}

export interface ToolApproval {
  id: string;
  session_id: string | null;
  agent: string | null;
  tool_name: string;
  arguments: Record<string, unknown>;
  raw_arguments?: Record<string, unknown>;
  arguments_hash?: string;
  policy_id: string | null;
  policy_name: string | null;
  severity: string;
  reason: string;
  status: string;
  trace_id: string | null;
  decision_id: string | null;
  execution_token_issued?: boolean;
  execution_token_used?: boolean;
  requested_at: string;
  expires_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  decision_note: string | null;
}

export interface ToolDecision {
  id: string;
  session_id: string | null;
  agent: string | null;
  tool_name: string;
  arguments: Record<string, unknown>;
  raw_arguments?: Record<string, unknown>;
  arguments_hash?: string;
  decision: string;
  enforced?: boolean;
  observed_action?: string | null;
  reason: string;
  severity: string;
  policy_id: string | null;
  policy_name: string | null;
  approval_id: string | null;
  approval_status: string | null;
  trace_id: string | null;
  source: string;
  call_id: string | null;
  latency_ms?: number | null;
  created_at: string;
}

export interface ToolGateOverview {
  enabled: boolean;
  default_action: string;
  observe_mode?: boolean;
  path_normalization?: boolean;
  approval_ttl_minutes: number;
  policies: { total: number; enabled: number };
  intents?: { total: number };
  executions?: { total: number; bypassed: number };
  decisions: { total: number; today: number; allow: number; deny: number; require_approval: number };
  approvals: { pending: number; approved: number; denied: number; expired: number };
  recent_decisions: ToolDecision[];
  pending_approvals: ToolApproval[];
}

export interface ToolCheckResult {
  decision_id: string;
  decision: string;
  allowed: boolean;
  requires_approval: boolean;
  reason: string;
  severity: string;
  policy: { id: string | null; name: string | null } | null;
  approval: ToolApproval | null;
  arguments_hash?: string;
  enforced?: boolean;
  observed?: boolean;
  observed_action?: string | null;
  session_locked?: boolean;
}

// Prompt & Skill asset governance (phases 10.1 - 10.5)
export interface PromptVersion {
  id: string;
  asset_id: string;
  version: string;
  content: string;
  content_hash: string;
  package_manifest: Array<Record<string, unknown> & { path: string }>;
  package_ref: string | null;
  token_count: number;
  tokenizer_id: string;
  trigger_description: string;
  trigger_keywords: string[];
  declared_tools: string[];
  tool_schema?: {
    name: string;
    description: string;
    parameters: Record<string, unknown>;
  } | null;
  change_note: string;
  created_by: string;
  created_at: string;
}

export interface PromptAsset {
  id: string;
  workspace_id: string;
  name: string;
  asset_type: "prompt" | "skill" | "tool";
  description: string;
  active_version_id: string | null;
  canary_version_id: string | null;
  canary_percent: number;
  routing_key: "session_id" | "user_id" | string;
  current_release_id: string | null;
  current_experiment_id: string | null;
  routing_revision: number;
  emergency_override_version_id: string | null;
  status: string;
  created_at: string;
  updated_at: string;
  versions?: PromptVersion[];
  version_count?: number;
}

export interface PromptFileDiff {
  path: string;
  status: "added" | "removed" | "modified" | string;
  binary: boolean;
  old_sha256: string | null;
  new_sha256: string | null;
  old_size: number | null;
  new_size: number | null;
  lines_added: number;
  lines_removed: number;
  unified: string[];
  truncated: boolean;
}

export interface PromptDiff {
  asset_id?: string;
  from: { id: string; version: string; content_hash: string; token_count: number; package_ref: string | null };
  to: { id: string; version: string; content_hash: string; token_count: number; package_ref: string | null };
  token_count_delta: number;
  content_changed: boolean;
  content_diff: { unified: string[]; lines_added: number; lines_removed: number; truncated: boolean };
  files: PromptFileDiff[];
  summary: { added: number; removed: number; modified: number; unchanged: number; total: number };
  metadata_changes: Array<{ field: string; from: unknown; to: unknown }>;
}

export interface PromptPackageFile {
  path: string;
  size: number;
  sha256: string;
  media_type: string;
  executable: boolean;
  content_base64: string;
  text: string | null;
}

export interface PromptPackage {
  asset_id: string;
  version_id: string;
  version: string;
  package_ref: string;
  package_hash: string;
  manifest: Array<Record<string, unknown> & { path: string }>;
  files: PromptPackageFile[];
}

export interface PromptRelease {
  id: string;
  asset_id: string;
  action: string;
  experiment_id: string | null;
  previous_release_id: string | null;
  rollback_target_release_id: string | null;
  routing_revision: number;
  from_active_version_id: string | null;
  to_active_version_id: string | null;
  canary_version_id: string | null;
  canary_percent: number;
  routing_key: string;
  emergency_override_version_id: string | null;
  gate_report_id: string | null;
  eval_experiment_id: string | null;
  gate_report: Record<string, unknown> | null;
  online_config: Record<string, unknown>;
  operator: string;
  note: string;
  created_at: string;
}

export interface PromptReleaseResponse {
  release: PromptRelease;
  asset: PromptAsset | null;
  impact: { affects_existing_sessions: boolean; closed_bindings: number };
}

export interface PromptReleaseRequest {
  expected_routing_revision: number;
  gate_report_id?: string | null;
  gate_report?: Record<string, unknown> | null;
  eval_experiment_id?: string | null;
  operator?: string;
  note?: string;
}

export interface PromptRolloutRequest extends PromptReleaseRequest {
  version: string;
  canary_percent: number;
  routing_key?: "session_id" | "user_id";
  online_observation_minutes?: number;
  online_min_traffic?: number;
  online_max_error_rate?: number;
  online_max_p95_latency_ms?: number;
  online_max_avg_tokens?: number;
  online_max_cost_per_request_usd?: number;
  online_require_quality_labels?: boolean;
  online_min_quality_samples?: number;
  online_min_pass_rate?: number;
  online_max_security_findings?: number;
  online_max_bypassed_calls?: number;
}

export interface PromptExperimentArm {
  key: string;
  run_id: string;
  arm: string;
  role: string;
  skill_mode: string | null;
  version_id: string | null;
  status: string;
  error: string | null;
  passed_cases?: number;
  total_cases?: number;
  trials?: number;
  pass_at_1?: number | null;
  pass_at_k?: number | null;
  pass_pow_k?: number | null;
  avg_score?: number | null;
  total_tokens?: number;
  cost_usd?: number;
  finished_at?: string | null;
  progress?: {
    case_count: number;
    trials: number;
    expected_trials: number;
    stored_trials: number;
    missing_trials: number;
    completed_cases: number;
    status: string | null;
  };
  run?: EvalRun;
}

export interface PromptExperiment {
  id: string;
  workspace_id: string;
  asset_id: string;
  asset_type: string;
  design: string;
  status: string;
  dataset_id: string;
  provider_id: string;
  model: string;
  trials: number;
  seed: number;
  executor_mode: string;
  baseline_version_id: string | null;
  candidate_version_id: string | null;
  skill_modes: string[];
  snapshot_hash: string;
  arms: PromptExperimentArm[];
  metrics: Record<string, unknown>;
  error: string | null;
  created_by: string;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  snapshot?: Record<string, unknown>;
}

export interface PromptExperimentCreate {
  dataset_id: string;
  provider_id: string;
  model: string;
  baseline_version?: string | null;
  candidate_version?: string | null;
  skill_modes?: Array<"forced" | "autonomous">;
  trials?: number;
  seed?: number;
  bootstrap_samples?: number;
  confidence?: number;
  executor_mode?: "simulated" | "local_workspace" | "sandbox" | null;
  gate_config?: Record<string, unknown>;
  created_by?: string;
}

export interface GateCheck {
  name: string;
  layer: string;
  status: string;
  observed?: unknown;
  threshold?: unknown;
  numerator?: number | null;
  denominator?: number | null;
  sample_size?: number | null;
  delta?: number | null;
  ci?: Array<number | null> | null;
  comparison?: string | null;
  message?: string;
  evidence?: Array<Record<string, unknown>>;
  warning?: boolean;
  blocking?: boolean;
  scope?: string | null;
  [key: string]: unknown;
}

export interface GateLayer {
  status: string;
  checks: GateCheck[];
}

export interface GateReport {
  id: string;
  experiment_id: string;
  workspace_id: string;
  asset_id: string;
  asset_type: string;
  asset_name?: string;
  design: string;
  status: string;
  layer_status: Record<string, string>;
  layers: Record<string, GateLayer>;
  checks: GateCheck[];
  warnings: string[];
  target?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface AbStatsLatency {
  p50: number | null;
  p95: number | null;
  avg: number | null;
  numerator: number;
  denominator: number;
  coverage: number | null;
  note?: string;
}

export interface AbStatsVariant {
  version_id: string;
  version: string | null;
  original_variant: string;
  target_config_share: number | null;
  actual_request_share: number | null;
  actual_user_share: number | null;
  actual_session_share: number | null;
  actual_assignment_share: number | null;
  actual_assignment_count: number | null;
  first_assigned_at: string | null;
  last_assigned_at: string | null;
  requests: number;
  unique_users: number;
  unique_sessions: number;
  latency_ms: AbStatsLatency;
  tokens: {
    avg_total_tokens: number | null;
    total_tokens: number;
    avg_prompt_tokens: number | null;
    avg_completion_tokens: number | null;
    numerator: number;
    denominator: number;
    coverage: number | null;
  };
  cost: {
    avg_cost_usd: number | null;
    total_cost_usd: number;
    numerator: number;
    denominator: number;
    coverage: number | null;
  };
  error_rate: { value: number | null; numerator: number; denominator: number; note?: string };
  task_metrics: {
    status: string;
    reason: string | null;
    pass_rate: number | null;
    numerator: number;
    denominator: number;
    coverage: number | null;
    note?: string;
  };
  security: Record<string, unknown>;
  [key: string]: unknown;
}

export interface AbStatsExperiment {
  experiment_id: string;
  status: string;
  target_config: {
    canary_version_id: string | null;
    stable_version_id: string | null;
    canary_percent: number;
    routing_key: string;
    frozen_at: string | null;
  };
  release_revisions: Array<{
    release_id: string;
    action: string;
    routing_revision: number;
    canary_version_id: string | null;
    canary_percent: number;
    created_at: string;
    operator: string;
    note: string;
  }>;
  requests: number;
  unique_users: number;
  unique_sessions: number;
  variants: AbStatsVariant[];
  comparison: Record<string, unknown> | null;
  strata_by_routing_revision: Array<Record<string, unknown>>;
  archived_sessions_kept_in_original_experiment: boolean;
}

export interface PromptAbStats {
  asset_id: string;
  asset_name: string;
  asset_type: string;
  workspace_id: string;
  generated_at: string;
  filters: Record<string, string | null>;
  release_changes: PromptRelease[];
  experiments: AbStatsExperiment[];
  non_experiment: {
    requests: number;
    variants: AbStatsVariant[];
    note: string;
  };
  multi_asset: {
    target_asset_id: string;
    dedupe_unit: string;
    global_unique_security_events: number;
    per_asset_security_event_counts: Record<string, number>;
    event_type_rows_scanned: Record<string, number>;
    note: string;
    combinations: Array<{
      assets: Array<{ asset_id: string; asset: string; version_id: string }>;
      requests: number;
      target_asset_present: boolean;
      other_assets: Array<{ asset_id: string; version_id: string }>;
    }>;
    fixed_other_assets: boolean;
    causal_attribution: string;
  };
  metric_notes: Record<string, string>;
}
