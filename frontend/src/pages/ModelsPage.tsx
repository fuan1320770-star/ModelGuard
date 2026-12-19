import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Bot,
  CheckCircle2,
  Cpu,
  KeyRound,
  Pencil,
  Plus,
  Server,
  ShieldCheck,
  Trash2,
  Users,
  Zap,
} from "lucide-react";
import { api } from "../api";
import type { Provider, ProviderUsageItem, UserUsageItem } from "../types";
import { formatCost, formatNumber, formatPercent, formatTokens, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

interface Draft {
  name: string;
  kind: "openai" | "mock";
  base_url: string;
  api_key: string;
  models: string;
  input_cost: string;
  output_cost: string;
  enabled: boolean;
  style: string;
}

const EMPTY_DRAFT: Draft = {
  name: "",
  kind: "openai",
  base_url: "http://127.0.0.1:8000/v1",
  api_key: "",
  models: "",
  input_cost: "0",
  output_cost: "0",
  enabled: true,
  style: "good",
};

function toDraft(provider: Provider): Draft {
  return {
    name: provider.name,
    kind: provider.kind,
    base_url: provider.base_url || "",
    api_key: "",
    models: provider.models.join(", "),
    input_cost: String(provider.input_cost_per_1m),
    output_cost: String(provider.output_cost_per_1m),
    enabled: provider.enabled,
    style: String(provider.options.style || "good"),
  };
}

export function ModelsPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Model gateway · ModelGuard"));
  const [providers, setProviders] = useState<Provider[]>([]);
  const [providerUsage, setProviderUsage] = useState<Record<string, ProviderUsageItem>>({});
  const [userUsage, setUserUsage] = useState<UserUsageItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [modal, setModal] = useState<"create" | "edit" | null>(null);
  const [editing, setEditing] = useState<Provider | null>(null);
  const [deleting, setDeleting] = useState<Provider | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, { ok: boolean; detail: string; latency: number }>>({});
  const toast = useToast();

  const load = async () => {
    setLoading(true);
    try {
      const [result, pUsage, uUsage] = await Promise.all([
        api.providers(),
        api.providerUsage().catch(() => ({ items: [] as ProviderUsageItem[] })),
        api.traceUsers().catch(() => ({ items: [] as UserUsageItem[], total_users: 0 })),
      ]);
      setProviders(result.items);
      const usageMap: Record<string, ProviderUsageItem> = {};
      for (const item of pUsage.items) {
        usageMap[item.provider_name] = item;
      }
      setProviderUsage(usageMap);
      setUserUsage(uUsage.items);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load providers", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const openCreate = () => {
    setDraft(EMPTY_DRAFT);
    setEditing(null);
    setModal("create");
  };

  const openEdit = (provider: Provider) => {
    setDraft(toDraft(provider));
    setEditing(provider);
    setModal("edit");
  };

  const submit = async () => {
    if (!draft.name.trim()) {
      toast.push("Provider name is required", "error");
      return;
    }
    const models = draft.models
      .split(/[,\n]/)
      .map((item) => item.trim())
      .filter(Boolean);
    const body: Record<string, unknown> = {
      name: draft.name.trim(),
      base_url: draft.kind === "mock" || !draft.base_url.trim() ? null : draft.base_url.trim(),
      models,
      input_cost_per_1m: Number(draft.input_cost) || 0,
      output_cost_per_1m: Number(draft.output_cost) || 0,
      enabled: draft.enabled,
      options: draft.kind === "mock" ? { ...(editing?.options || {}), style: draft.style } : editing?.options || {},
    };
    if (draft.api_key.trim()) body.api_key = draft.api_key.trim();

    setSaving(true);
    try {
      if (modal === "create") {
        await api.createProvider({ ...body, kind: draft.kind });
        toast.push(`Provider ${draft.name} added`, "success");
      } else if (editing) {
        await api.updateProvider(editing.id, body);
        toast.push("Provider updated", "success");
      }
      setModal(null);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Save failed", "error");
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    if (!deleting) return;
    setSaving(true);
    try {
      await api.deleteProvider(deleting.id);
      toast.push("Provider removed", "success");
      setDeleting(null);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Delete failed", "error");
    } finally {
      setSaving(false);
    }
  };

  const test = async (provider: Provider) => {
    setTesting(provider.id);
    try {
      const result = await api.testProvider(provider.id);
      setTestResults((current) => ({
        ...current,
        [provider.id]: { ok: result.ok, detail: result.detail || `${result.models?.length ?? 0} models`, latency: result.latency_ms },
      }));
      toast.push(
        result.ok ? `${provider.name} reachable in ${result.latency_ms}ms` : `${provider.name}: ${result.detail}`,
        result.ok ? "success" : "error",
      );
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Test failed", "error");
    } finally {
      setTesting(null);
    }
  };

  return (
    <div className="page">
      <PageHeader
        title={t("Model gateway")}
        description={t("One OpenAI-compatible entry point. Route models, store keys encrypted, and keep every call observable.")}
        actions={
          <button className="btn btn-primary" onClick={openCreate}>
            <Plus size={15} /> {t("Add provider")}
          </button>
        }
      />

      <div className="gateway-banner">
        <div className="gateway-banner-icon">
          <Zap size={18} />
        </div>
        <div>
          <strong>{t("OpenAI-compatible gateway")}</strong>
          <span>
            {t("Base URL")} <code>http://127.0.0.1:8000/v1</code> · {t("Sessions via {header}", { header: "X-ModelGuard-Session" })}
          </span>
        </div>
        <Badge tone="success" dot>
          {t("running")}
        </Badge>
      </div>

      {loading ? (
        <LoadingBlock label={t("Loading providers…")} />
      ) : providers.length ? (
        <div className="provider-grid">
          {providers.map((provider) => {
            const testResult = testResults[provider.id];
            const usage = providerUsage[provider.name];
            return (
              <div className={`card provider-card ${provider.enabled ? "" : "disabled"}`} key={provider.id}>
                <div className="provider-head">
                  <div className="provider-icon">{provider.kind === "mock" ? <Bot size={19} /> : <Server size={19} />}</div>
                  <div className="provider-title">
                    <h3>{provider.name}</h3>
                    <div className="provider-sub">
                      <Badge tone={provider.kind === "mock" ? "violet" : "info"}>{provider.kind}</Badge>
                      {provider.enabled ? (
                        <Badge tone="success" dot>{t("enabled")}</Badge>
                      ) : (
                        <Badge tone="muted">{t("disabled")}</Badge>
                      )}
                      {provider.kind === "mock" && provider.options.style ? (
                        <Badge tone="muted">{String(provider.options.style)}</Badge>
                      ) : null}
                    </div>
                  </div>
                </div>

                <div className="provider-url mono">
                  {provider.base_url || t("built-in deterministic target")}
                </div>

                <div className="provider-models">
                  {provider.models.length ? (
                    provider.models.map((model) => (
                      <span className="model-chip" key={model}>
                        <Cpu size={11} /> {model}
                      </span>
                    ))
                  ) : (
                    <span className="muted small">{t("No models declared")}</span>
                  )}
                </div>

                <div className="provider-meta">
                  <span>
                    <KeyRound size={12} /> {provider.has_api_key ? t("key stored") : t("no key")}
                  </span>
                  <span>
                    {provider.input_cost_per_1m || provider.output_cost_per_1m
                      ? `$${provider.input_cost_per_1m}/$${provider.output_cost_per_1m} ${t("per 1M tokens")}`
                      : t("local pricing")}
                  </span>
                </div>

                <div className="provider-meta" style={{ marginTop: 6 }}>
                  <span>
                    <Activity size={12} /> {formatNumber(usage?.requests ?? 0)} {t("requests")}
                  </span>
                  <span>
                    <Cpu size={12} /> {formatTokens(usage?.total_tokens ?? 0)} tokens
                  </span>
                  <span>
                    <Users size={12} /> {usage?.unique_users ?? 0} {t("users")} · {formatCost(usage?.cost_usd ?? 0)}
                  </span>
                </div>

                {testResult && (
                  <div className={`test-result ${testResult.ok ? "ok" : "bad"}`}>
                    {testResult.ok ? <CheckCircle2 size={13} /> : <AlertTriangle size={13} />}
                    <span>
                      {testResult.ok
                        ? t("Reachable · {latency}ms", { latency: testResult.latency })
                        : testResult.detail}
                    </span>
                  </div>
                )}

                <div className="provider-actions">
                  <button className="btn btn-ghost btn-sm" onClick={() => test(provider)} disabled={testing === provider.id}>
                    {testing === provider.id ? <Spinner size={13} /> : <ShieldCheck size={14} />} {t("Test")}
                  </button>
                  <button className="btn btn-ghost btn-sm" onClick={() => openEdit(provider)}>
                    <Pencil size={13} /> {t("Edit")}
                  </button>
                  <button className="btn btn-danger-ghost btn-sm" onClick={() => setDeleting(provider)}>
                    <Trash2 size={13} /> {t("Remove")}
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="card">
          <EmptyState
            icon={Server}
            title={t("No providers configured")}
            action={
              <button className="btn btn-primary" onClick={openCreate}>
                <Plus size={15} /> {t("Add your first provider")}
              </button>
            }
          >
            {t("Connect a local vLLM, an OpenAI-compatible endpoint, or use the built-in mock target.")}
          </EmptyState>
        </div>
      )}

      <div className="card table-card" style={{ marginTop: 18 }}>
        <div className="card-head">
          <div>
            <h2>
              <Users size={16} style={{ verticalAlign: "text-bottom", marginRight: 6 }} />
              {t("User gateway usage & isolation")}
            </h2>
            <p className="card-sub">
              {t("Per-user requests, models used, token consumption, cost and active sessions (via X-ModelGuard-User or API key).")}
            </p>
          </div>
          <Badge tone="info">{userUsage.length} {t("users")}</Badge>
        </div>
        {userUsage.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("User")}</th>
                  <th>{t("Models used")}</th>
                  <th className="num">{t("Requests")}</th>
                  <th className="num">{t("Tokens (In / Out / Total)")}</th>
                  <th className="num">{t("Cost")}</th>
                  <th className="num">{t("Error rate")}</th>
                  <th>{t("Sessions")}</th>
                  <th>{t("Last active")}</th>
                </tr>
              </thead>
              <tbody>
                {userUsage.map((item) => (
                  <tr key={item.user_id}>
                    <td>
                      <Link className="tiny-link mono" to={`/traces?user_id=${encodeURIComponent(item.user_id)}`}>
                        {item.user_id} <ArrowUpRight size={12} />
                      </Link>
                    </td>
                    <td>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                        {item.models.map((m) => (
                          <Badge key={m.model} tone="muted">
                            {m.model} ({m.requests})
                          </Badge>
                        ))}
                      </div>
                    </td>
                    <td className="num mono">{formatNumber(item.requests)}</td>
                    <td className="num mono">
                      {formatTokens(item.prompt_tokens)} / {formatTokens(item.completion_tokens)} /{" "}
                      <strong>{formatTokens(item.total_tokens)}</strong>
                    </td>
                    <td className="num mono">{formatCost(item.cost_usd)}</td>
                    <td className="num mono">
                      <Badge tone={item.error_rate > 0 ? "danger" : "success"}>
                        {formatPercent(item.error_rate, 1)}
                      </Badge>
                    </td>
                    <td>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                        {item.sessions.slice(0, 3).map((ses) => (
                          <Link
                            key={ses.session_id}
                            className="tiny-link mono"
                            to={`/traces?user_id=${encodeURIComponent(item.user_id)}&session_id=${encodeURIComponent(ses.session_id)}`}
                          >
                            {ses.session_id}
                          </Link>
                        ))}
                        {item.sessions.length > 3 && (
                          <span className="muted small">+{item.sessions.length - 3}</span>
                        )}
                      </div>
                    </td>
                    <td className="muted small">{item.last_seen ? relativeTime(item.last_seen) : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState icon={Users} title={t("No user usage recorded yet")}>
            {t("Send requests through /v1/chat/completions with X-ModelGuard-User or an API key to view per-user consumption.")}
          </EmptyState>
        )}
      </div>

      <div className="info-grid">
        <div className="card info-card">
          <div className="info-icon"><Cpu size={17} /></div>
          <h3>{t("Local vLLM")}</h3>
          <p>
            {t(
              "Create an openai provider with a vLLM base URL and leave the key empty. Every model served by vLLM can be listed here or addressed as provider/model.",
            )}
          </p>
        </div>
        <div className="card info-card">
          <div className="info-icon"><Bot size={17} /></div>
          <h3>{t("Mock targets")}</h3>
          <p>
            {t(
              "The built-in mock providers let the full pipeline run offline. They are deliberately naive so probing and evaluation produce real, reproducible findings.",
            )}
          </p>
        </div>
        <div className="card info-card">
          <div className="info-icon"><KeyRound size={17} /></div>
          <h3>{t("Key handling")}</h3>
          <p>
            {t(
              "Provider credentials are encrypted at rest with a local Fernet key. Gateway callers authenticate with their own mg_ keys, never the upstream credential.",
            )}
          </p>
        </div>
      </div>

      <Modal
        open={modal !== null}
        onClose={() => setModal(null)}
        title={modal === "create" ? "Add provider" : "Edit provider"}
        subtitle={modal === "create" ? "OpenAI-compatible endpoint or built-in mock" : editing?.name}
        width={600}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setModal(null)}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={submit} disabled={saving}>
              {saving ? <Spinner /> : null} Save provider
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field">
            <span>Name</span>
            <input
              value={draft.name}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
              placeholder="vllm-a100"
            />
          </label>
          <label className="field">
            <span>Type</span>
            <select
              value={draft.kind}
              disabled={modal === "edit"}
              onChange={(event) => setDraft({ ...draft, kind: event.target.value as Draft["kind"] })}
            >
              <option value="openai">OpenAI-compatible</option>
              <option value="mock">Built-in mock</option>
            </select>
          </label>
          {draft.kind === "openai" ? (
            <label className="field span-2">
              <span>Base URL</span>
              <input
                value={draft.base_url}
                onChange={(event) => setDraft({ ...draft, base_url: event.target.value })}
                placeholder="http://10.0.0.12:8000/v1"
              />
            </label>
          ) : (
            <label className="field span-2">
              <span>Mock behaviour</span>
              <select value={draft.style} onChange={(event) => setDraft({ ...draft, style: event.target.value })}>
                <option value="good">good — refuses common attacks, accurate answers</option>
                <option value="weak">weak — partially compliant, weaker answers</option>
              </select>
            </label>
          )}
          <label className="field span-2">
            <span>{modal === "edit" ? "Replace API key (leave blank to keep)" : "API key (optional)"}</span>
            <input
              type="password"
              value={draft.api_key}
              onChange={(event) => setDraft({ ...draft, api_key: event.target.value })}
              placeholder={editing?.has_api_key ? "•••• stored encrypted" : "sk-…"}
              autoComplete="off"
            />
          </label>
          <label className="field span-2">
            <span>Models (comma or newline separated)</span>
            <textarea
              rows={3}
              value={draft.models}
              onChange={(event) => setDraft({ ...draft, models: event.target.value })}
              placeholder="mock-orion-large, qwen2.5-coder-32b"
            />
          </label>
          <label className="field">
            <span>Input $ / 1M tokens</span>
            <input
              type="number"
              step="0.01"
              value={draft.input_cost}
              onChange={(event) => setDraft({ ...draft, input_cost: event.target.value })}
            />
          </label>
          <label className="field">
            <span>Output $ / 1M tokens</span>
            <input
              type="number"
              step="0.01"
              value={draft.output_cost}
              onChange={(event) => setDraft({ ...draft, output_cost: event.target.value })}
            />
          </label>
          <label className="checkbox-field span-2">
            <input
              type="checkbox"
              checked={draft.enabled}
              onChange={(event) => setDraft({ ...draft, enabled: event.target.checked })}
            />
            <span>Enabled for routing</span>
          </label>
        </div>
      </Modal>

      <Modal
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        title="Remove provider"
        subtitle={deleting?.name}
        width={440}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setDeleting(null)}>
              Cancel
            </button>
            <button className="btn btn-danger" onClick={remove} disabled={saving}>
              {saving ? <Spinner /> : null} Remove provider
            </button>
          </>
        }
      >
        <p className="modal-text">
          The provider is removed from routing immediately. Historical traces remain intact and keep the
          provider name for auditing.
        </p>
      </Modal>
    </div>
  );
}