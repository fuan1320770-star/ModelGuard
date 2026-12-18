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

export interface SessionDetail {
  session: AuditSession;
  events: AuditEvent[];
  findings: AuditFinding[];
  traces: TraceSummary[];
  model_calls: number;
  total_tokens: number;
  first_event_at: string | null;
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
  kind: "openai" | "mock";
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

export interface ApiKey {
  id: string;
  name: string;
  prefix: string;
  created_at: string;
  last_used_at: string | null;
  revoked: boolean;
  key?: string;
}

export interface EvalDataset {
  id: string;
  name: string;
  description: string;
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
  avg_score: number | null;
  metrics: Record<string, number>;
  total_tokens: number;
  cost_usd: number;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface EvalResult {
  id: string;
  case_id: string;
  case_name: string;
  input: string;
  expected: string;
  output: string;
  scores: Record<string, number>;
  score: number;
  passed: boolean;
  latency_ms: number | null;
  trace_id: string | null;
  error: string | null;
}

export interface EvalRunDetail extends EvalRun {
  dataset: EvalDataset | null;
  results: EvalResult[];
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
}

export interface DemoSeedResult {
  seeded: boolean;
  message?: string;
  traces?: number;
  eval_runs?: number;
  probe_runs?: number;
  audit_events?: number;
  audit_findings?: number;
}