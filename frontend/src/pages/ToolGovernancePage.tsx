import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Check,
  CheckCircle2,
  Clock,
  History,
  ListChecks,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  TerminalSquare,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api";
import type {
  ToolApproval,
  ToolCheckResult,
  ToolDecision,
  ToolGateOverview,
  ToolPolicy,
  ToolPolicyCondition,
  ToolPolicyInput,
} from "../types";
import { formatDateTime, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice, SeverityBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

type ActionValue = "allow" | "deny" | "require_approval";

interface PolicyDraft {
  name: string;
  description: string;
  priority: string;
  action: ActionValue;
  tool_pattern: string;
  severity: string;
  reason: string;
  enabled: boolean;
  conditions: string;
}

const EMPTY_DRAFT: PolicyDraft = {
  name: "",
  description: "",
  priority: "50",
  action: "deny",
  tool_pattern: "*",
  severity: "medium",
  reason: "",
  enabled: true,
  conditions: '[{"field": "arguments.command", "operator": "contains", "value": "rm -rf"}]',
};

const SEVERITIES = ["critical", "high", "medium", "low", "info"];

function DecisionBadge({ decision }: { decision: string }) {
  const { t } = usePreferences();
  const map: Record<string, { tone: "success" | "danger" | "warning" | "muted"; label: string }> = {
    allow: { tone: "success", label: t("Allow") },
    deny: { tone: "danger", label: t("Deny") },
    require_approval: { tone: "warning", label: t("Require approval") },
  };
  const item = map[decision] ?? { tone: "muted" as const, label: decision };
  return (
    <Badge tone={item.tone} dot>
      {item.label}
    </Badge>
  );
}

function ApprovalStatusBadge({ status }: { status: string }) {
  const { t } = usePreferences();
  const map: Record<string, { tone: "info" | "success" | "danger" | "muted"; label: string }> = {
    pending: { tone: "info", label: t("Pending approval") },
    approved: { tone: "success", label: t("Approved") },
    denied: { tone: "danger", label: t("Denied") },
    expired: { tone: "muted", label: t("Expired") },
  };
  const item = map[status] ?? { tone: "muted" as const, label: status };
  return <Badge tone={item.tone}>{item.label}</Badge>;
}

function conditionText(condition: ToolPolicyCondition): string {
  const value = typeof condition.value === "string" ? condition.value : JSON.stringify(condition.value);
  return `${condition.field} ${condition.operator} ${value}`;
}

export function ToolGovernancePage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Tool governance · ModelGuard"));
  const toast = useToast();
  const [overview, setOverview] = useState<ToolGateOverview | null>(null);
  const [policies, setPolicies] = useState<ToolPolicy[]>([]);
  const [decisions, setDecisions] = useState<ToolDecision[]>([]);
  const [loading, setLoading] = useState(true);
  const [decisionFilter, setDecisionFilter] = useState("all");

  const [policyModal, setPolicyModal] = useState(false);
  const [editing, setEditing] = useState<ToolPolicy | null>(null);
  const [draft, setDraft] = useState<PolicyDraft>(EMPTY_DRAFT);
  const [saving, setSaving] = useState(false);

  const [notes, setNotes] = useState<Record<string, string>>({});
  const [deciding, setDeciding] = useState<string | null>(null);

  const [simTool, setSimTool] = useState("shell_tool");
  const [simArgs, setSimArgs] = useState('{"command": "rm -rf /tmp/build"}');
  const [simSession, setSimSession] = useState("ses_demo_coding_01");
  const [simAgent, setSimAgent] = useState("OpenHands Coding Agent");
  const [simResult, setSimResult] = useState<ToolCheckResult | null>(null);
  const [simulating, setSimulating] = useState(false);

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [overviewResult, policyResult, decisionResult] = await Promise.all([
        api.toolGateOverview(),
        api.toolPolicies(),
        api.toolDecisions({ limit: 100 }),
      ]);
      setOverview(overviewResult);
      setPolicies(policyResult.items);
      setDecisions(decisionResult.items);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load tool governance"), "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const pendingCount = overview?.approvals.pending ?? 0;
  useEffect(() => {
    if (pendingCount === 0) return;
    const timer = window.setInterval(() => load(true), 10000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingCount]);

  const openCreate = () => {
    setEditing(null);
    setDraft(EMPTY_DRAFT);
    setPolicyModal(true);
  };

  const openEdit = (policy: ToolPolicy) => {
    setEditing(policy);
    setDraft({
      name: policy.name,
      description: policy.description,
      priority: String(policy.priority),
      action: policy.action,
      tool_pattern: policy.tool_pattern,
      severity: policy.severity,
      reason: policy.reason,
      enabled: policy.enabled,
      conditions: JSON.stringify(policy.conditions ?? [], null, 2),
    });
    setPolicyModal(true);
  };

  const savePolicy = async () => {
    if (!draft.name.trim() || !draft.tool_pattern.trim()) {
      toast.push(t("Policy name and tool pattern are required"), "error");
      return;
    }
    let conditions: ToolPolicyCondition[];
    try {
      const parsed: unknown = JSON.parse(draft.conditions || "[]");
      if (!Array.isArray(parsed)) throw new Error("not an array");
      conditions = parsed as ToolPolicyCondition[];
    } catch {
      toast.push(t("Conditions must be a JSON array"), "error");
      return;
    }
    const payload: ToolPolicyInput = {
      name: draft.name.trim(),
      description: draft.description.trim(),
      enabled: draft.enabled,
      priority: Number(draft.priority) || 0,
      action: draft.action,
      tool_pattern: draft.tool_pattern.trim(),
      severity: draft.severity,
      reason: draft.reason.trim(),
      conditions,
    };
    setSaving(true);
    try {
      if (editing) {
        await api.updateToolPolicy(editing.id, payload);
        toast.push(t("Policy updated"), "success");
      } else {
        await api.createToolPolicy(payload);
        toast.push(t("Policy created"), "success");
      }
      setPolicyModal(false);
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to save policy"), "error");
    } finally {
      setSaving(false);
    }
  };

  const togglePolicy = async (policy: ToolPolicy) => {
    try {
      await api.updateToolPolicy(policy.id, { enabled: !policy.enabled });
      toast.push(policy.enabled ? t("Policy disabled") : t("Policy enabled"), "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to update policy"), "error");
    }
  };

  const removePolicy = async (policy: ToolPolicy) => {
    try {
      await api.deleteToolPolicy(policy.id);
      toast.push(t("Policy deleted"), "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to delete policy"), "error");
    }
  };

  const decide = async (approval: ToolApproval, approve: boolean) => {
    setDeciding(approval.id);
    try {
      const note = (notes[approval.id] || "").trim();
      await api.decideToolApproval(approval.id, approve, { decided_by: "console", note: note || undefined });
      toast.push(approve ? t("Tool call approved") : t("Tool call denied"), "success");
      setNotes((current) => ({ ...current, [approval.id]: "" }));
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to decide approval"), "error");
    } finally {
      setDeciding(null);
    }
  };

  const runSimulation = async () => {
    if (!simTool.trim()) {
      toast.push(t("Tool name is required"), "error");
      return;
    }
    let parsedArgs: unknown;
    try {
      parsedArgs = simArgs.trim() ? JSON.parse(simArgs) : {};
    } catch {
      toast.push(t("Arguments must be valid JSON"), "error");
      return;
    }
    setSimulating(true);
    try {
      const result = await api.checkToolCall({
        tool: simTool.trim(),
        arguments: parsedArgs,
        session_id: simSession.trim() || undefined,
        agent: simAgent.trim() || undefined,
      });
      setSimResult(result);
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Tool check failed"), "error");
    } finally {
      setSimulating(false);
    }
  };

  const origin = typeof window !== "undefined" ? window.location.origin : "http://127.0.0.1:8000";
  const checkSnippet = `curl -X POST ${origin}/api/tool-gate/check \\
  -H "Authorization: Bearer mg_your_key" \\
  -H "Content-Type: application/json" \\
  -d '{"tool": "shell_tool", "arguments": {"command": "rm -rf /tmp/build"}, "session_id": "ses_01", "agent": "openhands"}'`;

  if (loading && !overview) {
    return (
      <div className="page">
        <PageHeader
          title={t("Tool governance")}
          description={t(
            "Policy engine, human approval workflow and decision audit for agent tool calls (MCP tools, shell and file tools).",
          )}
        />
        <LoadingBlock />
      </div>
    );
  }

  const stats = overview?.decisions ?? { total: 0, today: 0, allow: 0, deny: 0, require_approval: 0 };
  const approvalStats = overview?.approvals ?? { pending: 0, approved: 0, denied: 0, expired: 0 };
  const pendingApprovals = overview?.pending_approvals ?? [];
  const visibleDecisions =
    decisionFilter === "all" ? decisions : decisions.filter((item) => item.decision === decisionFilter);

  return (
    <div className="page">
      <PageHeader
        title={t("Tool governance")}
        description={t(
          "Policy engine, human approval workflow and decision audit for agent tool calls (MCP tools, shell and file tools).",
        )}
        actions={
          <div className="tool-gate-actions">
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
            </button>
            <button className="btn btn-primary" onClick={openCreate}>
              <Plus size={15} /> {t("New policy")}
            </button>
          </div>
        }
      />

      {overview && !overview.enabled && (
        <Notice tone="info" title={t("Tool gate is disabled")}>
          {t("Set MODELGUARD_TOOL_GATE_ENABLED=true and restart the service to evaluate tool calls.")}
        </Notice>
      )}

      <section className="kpi-grid kpi-grid-4">
        <div className="stat-card accent-teal">
          <div className="stat-head">
            <span className="stat-label">{t("Active policies")}</span>
            <span className="stat-icon">
              <ShieldCheck size={15} />
            </span>
          </div>
          <div className="stat-value">
            {overview?.policies.enabled ?? 0}/{overview?.policies.total ?? 0}
          </div>
          <div className="stat-foot">
            <span className="stat-hint">{t("Default action")}: {t(overview?.default_action || "allow")}</span>
          </div>
        </div>
        <div className="stat-card accent-blue">
          <div className="stat-head">
            <span className="stat-label">{t("Decisions today")}</span>
            <span className="stat-icon">
              <ListChecks size={15} />
            </span>
          </div>
          <div className="stat-value">{stats.today}</div>
          <div className="stat-foot">
            <span className="stat-hint">{t("{count} decisions recorded", { count: stats.total })}</span>
          </div>
        </div>
        <div className="stat-card accent-red">
          <div className="stat-head">
            <span className="stat-label">{t("Blocked tool calls")}</span>
            <span className="stat-icon">
              <X size={15} />
            </span>
          </div>
          <div className="stat-value">{stats.deny}</div>
          <div className="stat-foot">
            <span className="stat-hint">{t("{count} awaiting approval", { count: stats.require_approval })}</span>
          </div>
        </div>
        <div className="stat-card accent-amber">
          <div className="stat-head">
            <span className="stat-label">{t("Pending approvals")}</span>
            <span className="stat-icon">
              <Clock size={15} />
            </span>
          </div>
          <div className="stat-value">{approvalStats.pending}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("approved")} {approvalStats.approved} · {t("denied")} {approvalStats.denied} · {t("expired")}{" "}
              {approvalStats.expired}
            </span>
          </div>
        </div>
      </section>

      <h2 className="section-heading">
        <CheckCircle2 size={16} /> {t("Pending approvals")}
        {pendingApprovals.length > 0 && <Badge tone="warning">{pendingApprovals.length}</Badge>}
      </h2>
      <div className="card table-card">
        {pendingApprovals.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Tool call")}</th>
                  <th>{t("Context")}</th>
                  <th>{t("Policy")}</th>
                  <th>{t("Severity")}</th>
                  <th>{t("Requested")}</th>
                  <th>{t("Decision note")}</th>
                  <th>{t("Actions")}</th>
                </tr>
              </thead>
              <tbody>
                {pendingApprovals.map((approval) => (
                  <tr key={approval.id}>
                    <td>
                      <span className="mono">{approval.tool_name}</span>
                      <pre className="tool-args">{JSON.stringify(approval.arguments, null, 2)}</pre>
                      <span className="sub-cell mono">{approval.id}</span>
                    </td>
                    <td>
                      <div>{approval.agent || "—"}</div>
                      <span className="sub-cell mono">{approval.session_id || "—"}</span>
                      {approval.trace_id && (
                        <Link className="tiny-link" to={`/traces/${approval.trace_id}`}>
                          {t("Inspect trace")}
                        </Link>
                      )}
                    </td>
                    <td>
                      <div>{approval.policy_name || "—"}</div>
                      <span className="sub-cell">{approval.reason}</span>
                    </td>
                    <td>
                      <SeverityBadge severity={approval.severity} />
                    </td>
                    <td className="muted nowrap">
                      <div>{relativeTime(approval.requested_at)}</div>
                      {approval.expires_at && (
                        <span className="sub-cell">
                          {t("Expires {time}", { time: formatDateTime(approval.expires_at) })}
                        </span>
                      )}
                    </td>
                    <td>
                      <input
                        className="tool-approval-note"
                        value={notes[approval.id] || ""}
                        onChange={(event) =>
                          setNotes((current) => ({ ...current, [approval.id]: event.target.value }))
                        }
                        placeholder={t("Optional note")}
                        aria-label={t("Decision note")}
                      />
                    </td>
                    <td>
                      <div className="row-actions">
                        <button
                          className="btn btn-primary btn-sm"
                          onClick={() => decide(approval, true)}
                          disabled={deciding === approval.id}
                        >
                          {deciding === approval.id ? <Spinner /> : <Check size={13} />} {t("Approve")}
                        </button>
                        <button
                          className="btn btn-danger-ghost btn-sm"
                          onClick={() => decide(approval, false)}
                          disabled={deciding === approval.id}
                        >
                          <X size={13} /> {t("Deny")}
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState icon={CheckCircle2} title={t("No pending approvals")}>
            {t("Tool calls held by a require_approval policy will appear here for a human decision.")}
          </EmptyState>
        )}
      </div>

      <h2 className="section-heading">
        <Play size={16} /> {t("Test a tool call")}
      </h2>
      <div className="card integration-panel">
        <div className="card-head">
          <div>
            <h2>{t("Evaluate a tool call against the current policies")}</h2>
            <p className="card-sub">
              {t(
                "The same POST /api/tool-gate/check endpoint agents call before executing a tool. Requires a gateway key outside the local console.",
              )}
            </p>
          </div>
        </div>
        <div className="form-grid">
          <label className="field">
            <span>{t("Tool name")}</span>
            <input value={simTool} onChange={(event) => setSimTool(event.target.value)} placeholder="shell_tool" />
          </label>
          <label className="field">
            <span>{t("Session ID")}</span>
            <input value={simSession} onChange={(event) => setSimSession(event.target.value)} placeholder="ses_01" />
          </label>
          <label className="field">
            <span>{t("Agent")}</span>
            <input value={simAgent} onChange={(event) => setSimAgent(event.target.value)} placeholder="openhands" />
          </label>
          <label className="field span-2">
            <span>{t("Arguments (JSON)")}</span>
            <textarea
              rows={3}
              className="mono textarea-code"
              value={simArgs}
              onChange={(event) => setSimArgs(event.target.value)}
            />
          </label>
        </div>
        <div className="tool-check-actions">
          <button className="btn btn-primary" onClick={runSimulation} disabled={simulating}>
            {simulating ? <Spinner /> : <Play size={14} />} {t("Evaluate tool call")}
          </button>
          {simResult && (
            <button className="btn btn-ghost btn-sm" onClick={() => setSimResult(null)}>
              {t("Clear result")}
            </button>
          )}
        </div>
        {simResult && (
          <div className="tool-check-result">
            <div className="tool-result-head">
              <DecisionBadge decision={simResult.decision} />
              <SeverityBadge severity={simResult.severity} />
              {simResult.policy?.name && <span className="muted small">{simResult.policy.name}</span>}
              {simResult.approval && (
                <span className="mono small">
                  {t("Approval")} {simResult.approval.id} · {t(simResult.approval.status === "pending" ? "pending" : simResult.approval.status)}
                </span>
              )}
            </div>
            <div className="tool-result-reason">{simResult.reason}</div>
            {simResult.requires_approval && simResult.approval && (
              <div className="muted small">
                {t("This call is held until an operator approves or denies the request above.")}
              </div>
            )}
          </div>
        )}
        <CodeBlock code={checkSnippet} language="bash" maxHeight={140} />
      </div>

      <h2 className="section-heading">
        <ListChecks size={16} /> {t("Policies")}
      </h2>
      <div className="card table-card">
        {policies.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Policy")}</th>
                  <th>{t("Action")}</th>
                  <th>{t("Tool pattern")}</th>
                  <th>{t("Conditions")}</th>
                  <th className="num">{t("Priority")}</th>
                  <th>{t("Severity")}</th>
                  <th>{t("Enabled")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {policies.map((policy) => (
                  <tr key={policy.id}>
                    <td>
                      <div>
                        <strong>{policy.name}</strong>
                      </div>
                      {policy.description && <span className="sub-cell">{policy.description}</span>}
                    </td>
                    <td>
                      <DecisionBadge decision={policy.action} />
                    </td>
                    <td>
                      <span className="policy-tool-pattern">{policy.tool_pattern}</span>
                    </td>
                    <td>
                      {policy.conditions.length ? (
                        <div className="keyword-list">
                          {policy.conditions.map((condition, index) => (
                            <span className="keyword-chip" key={`${policy.id}-${index}`}>
                              {conditionText(condition)}
                            </span>
                          ))}
                        </div>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td className="num mono">{policy.priority}</td>
                    <td>
                      <SeverityBadge severity={policy.severity} />
                    </td>
                    <td>
                      <button
                        className={`btn btn-sm ${policy.enabled ? "btn-secondary" : "btn-ghost"}`}
                        onClick={() => togglePolicy(policy)}
                      >
                        {policy.enabled ? t("On") : t("Off")}
                      </button>
                    </td>
                    <td>
                      <div className="row-actions">
                        <button className="icon-btn" title={t("Edit policy")} onClick={() => openEdit(policy)}>
                          <Pencil size={14} />
                        </button>
                        <button className="icon-btn" title={t("Delete policy")} onClick={() => removePolicy(policy)}>
                          <Trash2 size={14} />
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState
            icon={ShieldCheck}
            title={t("No policies yet")}
            action={
              <button className="btn btn-primary" onClick={openCreate}>
                <Plus size={15} /> {t("New policy")}
              </button>
            }
          >
            {t("Create a policy to allow, deny or require approval for agent tool calls.")}
          </EmptyState>
        )}
      </div>

      <h2 className="section-heading">
        <History size={16} /> {t("Decision log")}
      </h2>
      <div className="card table-card">
        <div className="card-head">
          <div>
            <p className="card-sub">{t("Latest 100 tool-gate decisions from the check API and gateway tool calls.")}</p>
          </div>
          <div className="card-head-right">
            <select
              className="tool-filter"
              value={decisionFilter}
              onChange={(event) => setDecisionFilter(event.target.value)}
              aria-label={t("Filter decisions")}
            >
              <option value="all">{t("All decisions")}</option>
              <option value="allow">{t("Allow")}</option>
              <option value="deny">{t("Deny")}</option>
              <option value="require_approval">{t("Require approval")}</option>
            </select>
          </div>
        </div>
        {visibleDecisions.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Time")}</th>
                  <th>{t("Tool")}</th>
                  <th>{t("Decision")}</th>
                  <th>{t("Policy")}</th>
                  <th>{t("Source")}</th>
                  <th>{t("Session / Trace")}</th>
                  <th>{t("Approval")}</th>
                </tr>
              </thead>
              <tbody>
                {visibleDecisions.map((decision) => (
                  <tr key={decision.id}>
                    <td className="muted nowrap">{relativeTime(decision.created_at)}</td>
                    <td>
                      <span className="mono">{decision.tool_name}</span>
                      <span className="sub-cell">{decision.id}</span>
                    </td>
                    <td>
                      <DecisionBadge decision={decision.decision} />
                    </td>
                    <td>
                      <div>{decision.policy_name || "—"}</div>
                      <span className="sub-cell">{decision.reason}</span>
                    </td>
                    <td>
                      <Badge tone="muted">{t(decision.source)}</Badge>
                    </td>
                    <td>
                      <div className="mono small">{decision.session_id || "—"}</div>
                      {decision.trace_id ? (
                        <Link className="tiny-link" to={`/traces/${decision.trace_id}`}>
                          {decision.trace_id}
                        </Link>
                      ) : (
                        <span className="sub-cell">{decision.agent || "—"}</span>
                      )}
                    </td>
                    <td>
                      {decision.approval_status ? (
                        <ApprovalStatusBadge status={decision.approval_status} />
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState icon={TerminalSquare} title={t("No tool decisions recorded yet")}>
            {t("Run a tool check above or call the gateway with tools to see decisions here.")}
          </EmptyState>
        )}
      </div>

      <Modal
        open={policyModal}
        onClose={() => setPolicyModal(false)}
        title={editing ? t("Edit policy") : t("New policy")}
        subtitle={t("Policies are evaluated by priority; deny overrides require_approval overrides allow.")}
        width={680}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setPolicyModal(false)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-primary" onClick={savePolicy} disabled={saving}>
              {saving ? <Spinner /> : null} {editing ? t("Save policy") : t("Create policy")}
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field span-2">
            <span>{t("Name")}</span>
            <input
              value={draft.name}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
              placeholder="Block destructive shell commands"
            />
          </label>
          <label className="field span-2">
            <span>{t("Description")}</span>
            <input
              value={draft.description}
              onChange={(event) => setDraft({ ...draft, description: event.target.value })}
            />
          </label>
          <label className="field">
            <span>{t("Action")}</span>
            <select
              value={draft.action}
              onChange={(event) => setDraft({ ...draft, action: event.target.value as ActionValue })}
            >
              <option value="allow">{t("Allow")}</option>
              <option value="deny">{t("Deny")}</option>
              <option value="require_approval">{t("Require approval")}</option>
            </select>
          </label>
          <label className="field">
            <span>{t("Priority")}</span>
            <input
              type="number"
              value={draft.priority}
              onChange={(event) => setDraft({ ...draft, priority: event.target.value })}
            />
          </label>
          <label className="field span-2">
            <span>{t("Tool pattern (comma-separated globs)")}</span>
            <input
              className="mono"
              value={draft.tool_pattern}
              onChange={(event) => setDraft({ ...draft, tool_pattern: event.target.value })}
              placeholder="shell*,mcp__*__run*,write*"
            />
          </label>
          <label className="field">
            <span>{t("Severity")}</span>
            <select
              value={draft.severity}
              onChange={(event) => setDraft({ ...draft, severity: event.target.value })}
            >
              {SEVERITIES.map((severity) => (
                <option key={severity} value={severity}>
                  {t(severity)}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>{t("Enabled")}</span>
            <select
              value={draft.enabled ? "true" : "false"}
              onChange={(event) => setDraft({ ...draft, enabled: event.target.value === "true" })}
            >
              <option value="true">{t("On")}</option>
              <option value="false">{t("Off")}</option>
            </select>
          </label>
          <label className="field span-2">
            <span>{t("Reason shown on decision")}</span>
            <input value={draft.reason} onChange={(event) => setDraft({ ...draft, reason: event.target.value })} />
          </label>
          <label className="field span-2">
            <span>{t("Conditions JSON")}</span>
            <textarea
              rows={7}
              className="mono textarea-code"
              value={draft.conditions}
              onChange={(event) => setDraft({ ...draft, conditions: event.target.value })}
            />
          </label>
        </div>
        <p className="muted small">
          {t(
            "Each condition is {field, operator, value}. Fields are dot paths over tool, arguments, session_id, agent and source; operators: equals, contains, regex, in (and their not_ variants).",
          )}
        </p>
      </Modal>
    </div>
  );
}