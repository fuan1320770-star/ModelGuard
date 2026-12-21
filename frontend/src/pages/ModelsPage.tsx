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
  RefreshCw,
  Server,
  ShieldCheck,
  Trash2,
  Users,
  Zap,
} from "lucide-react";
import { api } from "../api";
import type {
  Provider,
  ProviderPreset,
  ProviderTestResult,
  ProviderTestStep,
  ProviderUsageItem,
  UserUsageItem,
} from "../types";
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
  kind: "openai" | "mock" | "anthropic";
  base_url: string;
  api_key: string;
  models: string;
  input_cost: string;
  output_cost: string;
  enabled: boolean;
  style: string;
  accept_any_model: boolean;
}

const EMPTY_DRAFT: Draft = {
  name: "",
  kind: "openai",
  base_url: "",
  api_key: "",
  models: "",
  input_cost: "0",
  output_cost: "0",
  enabled: true,
  style: "good",
  accept_any_model: false,
};

function parseModels(value: string): string[] {
  return value
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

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
    accept_any_model: Boolean(provider.options.accept_any_model),
  };
}

function stepSummary(step: ProviderTestStep): string {
  const status = step.ok ? "OK" : "FAILED";
  const code = step.status_code ? ` HTTP ${step.status_code}` : "";
  const latency = ` · ${step.latency_ms}ms`;
  const model = step.model ? ` · ${step.model}` : "";
  const extra = step.detail
    ? ` — ${step.detail}`
    : step.reply_preview
      ? ` — "${step.reply_preview}"`
      : "";
  return `${step.name}: ${status}${code}${latency}${model}${extra}`;
}

export function ModelsPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Model gateway · ModelGuard"));
  const [providers, setProviders] = useState<Provider[]>([]);
  const [presets, setPresets] = useState<ProviderPreset[]>([]);
  const [providerUsage, setProviderUsage] = useState<Record<string, ProviderUsageItem>>({});
  const [userUsage, setUserUsage] = useState<UserUsageItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [modal, setModal] = useState<"create" | "edit" | null>(null);
  const [editing, setEditing] = useState<Provider | null>(null);
  const [deleting, setDeleting] = useState<Provider | null>(null);
  const [presetId, setPresetId] = useState("custom");
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState<string | null>(null);
  const [syncing, setSyncing] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, ProviderTestResult>>({});
  const [draftTesting, setDraftTesting] = useState(false);
  const [draftTest, setDraftTest] = useState<ProviderTestResult | null>(null);
  const [testStream, setTestStream] = useState(false);
  const toast = useToast();

  const load = async () => {
    setLoading(true);
    try {
      const [result, pUsage, uUsage, presetResult] = await Promise.all([
        api.providers(),
        api.providerUsage().catch(() => ({ items: [] as ProviderUsageItem[] })),
        api.traceUsers().catch(() => ({ items: [] as UserUsageItem[], total_users: 0 })),
        api.providerPresets().catch(() => ({ items: [] as ProviderPreset[] })),
      ]);
      setProviders(result.items);
      setPresets(presetResult.items);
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
    setPresetId("custom");
    setDraftTest(null);
    setTestStream(false);
    setEditing(null);
    setModal("create");
  };

  const openEdit = (provider: Provider) => {
    setDraft(toDraft(provider));
    setPresetId("");
    setDraftTest(null);
    setTestStream(false);
    setEditing(provider);
    setModal("edit");
  };

  const selectedPreset = presets.find((preset) => preset.id === presetId) || null;

  const applyPreset = (nextPresetId: string) => {
    setPresetId(nextPresetId);
    const preset = presets.find((item) => item.id === nextPresetId);
    if (!preset) return;
    setDraft((current) => ({
      ...current,
      name: current.name.trim() ? current.name : preset.id === "custom" ? "" : preset.id,
      kind: preset.kind,
      base_url: preset.base_url,
      models: preset.models.join(", "),
      accept_any_model: false,
    }));
    setDraftTest(null);
  };

  const submit = async () => {
    if (!draft.name.trim()) {
      toast.push("Provider name is required", "error");
      return;
    }
    if ((draft.kind === "openai" || draft.kind === "anthropic") && !draft.base_url.trim()) {
      toast.push("Base URL is required for this provider type", "error");
      return;
    }
    const models = parseModels(draft.models);
    const options =
      draft.kind === "mock"
        ? { ...(editing?.options || {}), style: draft.style }
        : { ...(editing?.options || {}), accept_any_model: draft.accept_any_model };
    const body: Record<string, unknown> = {
      name: draft.name.trim(),
      base_url: draft.kind === "mock" ? null : draft.base_url.trim(),
      models,
      input_cost_per_1m: Number(draft.input_cost) || 0,
      output_cost_per_1m: Number(draft.output_cost) || 0,
      enabled: draft.enabled,
      options,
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

  const testDraft = async () => {
    if ((draft.kind === "openai" || draft.kind === "anthropic") && !draft.base_url.trim()) {
      toast.push("Base URL is required before testing", "error");
      return;
    }
    const models = parseModels(draft.models);
    const body: Record<string, unknown> = {
      kind: draft.kind,
      base_url: draft.kind === "mock" ? null : draft.base_url.trim(),
      models,
      stream: testStream,
    };
    if (draft.api_key.trim()) body.api_key = draft.api_key.trim();
    if (modal === "edit" && editing) body.provider_id = editing.id;
    if (models.length) body.model = models[0];
    setDraftTesting(true);
    setDraftTest(null);
    try {
      const result = await api.testProviderConnection(body);
      setDraftTest(result);
      toast.push(
        result.ok
          ? `Connection verified in ${result.latency_ms}ms`
          : `Connection test failed: ${result.detail || "see details"}`,
        result.ok ? "success" : "error",
      );
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Test failed", "error");
    } finally {
      setDraftTesting(false);
    }
  };

  const applyDiscoveredModels = () => {
    if (!draftTest?.models?.length) return;
    setDraft((current) => ({ ...current, models: draftTest.models.join(", ") }));
    toast.push(`Applied ${draftTest.models.length} discovered models`, "success");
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
      setTestResults((current) => ({ ...current, [provider.id]: result }));
      toast.push(
        result.ok
          ? `${provider.name} verified${result.model_tested ? ` (${result.model_tested})` : ""} in ${result.latency_ms}ms`
          : `${provider.name}: ${result.detail}`,
        result.ok ? "success" : "error",
      );
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Test failed", "error");
    } finally {
      setTesting(null);
    }
  };

  const syncModels = async (provider: Provider) => {
    setSyncing(provider.id);
    try {
      const result = await api.syncProviderModels(provider.id);
      if (result.ok) {
        setProviders((current) => current.map((item) => (item.id === provider.id ? result.provider : item)));
        toast.push(
          `Synced ${result.models.length} models (${result.added.length} added, ${result.removed.length} removed)`,
          "success",
        );
      } else {
        toast.push(`${provider.name}: ${result.detail || "Model sync failed"}`, "error");
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Model sync failed", "error");
    } finally {
      setSyncing(null);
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
                  <div
                    className={`test-result ${testResult.ok ? "ok" : "bad"}`}
                    title={testResult.steps?.map(stepSummary).join("\n")}
                  >
                    {testResult.ok ? <CheckCircle2 size={13} /> : <AlertTriangle size={13} />}
                    <span>
                      {testResult.ok
                        ? `${t("Verified")}${testResult.model_tested ? ` · ${testResult.model_tested}` : ""} · ${testResult.latency_ms}ms`
                        : testResult.detail}
                    </span>
                  </div>
                )}

                <div className="provider-actions">
                  <button className="btn btn-ghost btn-sm" onClick={() => test(provider)} disabled={testing === provider.id}>
                    {testing === provider.id ? <Spinner size={13} /> : <ShieldCheck size={14} />} {t("Test")}
                  </button>
                  {provider.kind !== "mock" ? (
                    <button
                      className="btn btn-ghost btn-sm"
                      onClick={() => syncModels(provider)}
                      disabled={syncing === provider.id}
                    >
                      {syncing === provider.id ? <Spinner size={13} /> : <RefreshCw size={13} />} {t("Sync models")}
                    </button>
                  ) : null}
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
            {t(
              "Connect a provider using a preset (OpenAI, DeepSeek, Anthropic, vLLM, Ollama, LiteLLM and more), or use the built-in mock target.",
            )}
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
        subtitle={modal === "create" ? "Pick a preset, verify a real inference call, then save" : editing?.name}
        width={640}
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
          {modal === "create" && presets.length > 0 ? (
            <>
              <label className="field span-2">
                <span>Provider preset</span>
                <select value={presetId} onChange={(event) => applyPreset(event.target.value)}>
                  <option value="custom">Custom / manual</option>
                  {presets.map((preset) => (
                    <option key={preset.id} value={preset.id}>
                      {preset.label}
                      {preset.local ? " (local)" : ""}
                    </option>
                  ))}
                </select>
              </label>
              {selectedPreset ? (
                <div className="span-2 muted small" style={{ marginTop: -8 }}>
                  {selectedPreset.description}
                  {selectedPreset.note ? ` · ${selectedPreset.note}` : ""}
                  {selectedPreset.docs_url ? (
                    <>
                      {" · "}
                      <a href={selectedPreset.docs_url} target="_blank" rel="noreferrer">
                        API docs
                      </a>
                    </>
                  ) : null}
                </div>
              ) : null}
            </>
          ) : null}
          <label className="field">
            <span>Name</span>
            <input
              value={draft.name}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
              placeholder="deepseek-prod"
            />
          </label>
          <label className="field">
            <span>Type</span>
            <select
              value={draft.kind}
              disabled={modal === "edit"}
              onChange={(event) => {
                setDraft({ ...draft, kind: event.target.value as Draft["kind"] });
                setDraftTest(null);
              }}
            >
              <option value="openai">OpenAI-compatible</option>
              <option value="anthropic">Anthropic Messages API</option>
              <option value="mock">Built-in mock</option>
            </select>
          </label>
          {draft.kind !== "mock" ? (
            <label className="field span-2">
              <span>Base URL</span>
              <input
                value={draft.base_url}
                onChange={(event) => setDraft({ ...draft, base_url: event.target.value })}
                placeholder={selectedPreset?.base_url || "https://api.openai.com/v1"}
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
            <span>
              {modal === "edit" ? "Replace API key (leave blank to keep)" : "API key"}
              {selectedPreset?.requires_api_key
                ? " (required by preset)"
                : draft.kind !== "mock"
                  ? " (optional for local endpoints)"
                  : ""}
            </span>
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
              placeholder="gpt-4.1-mini, deepseek-chat, Qwen/Qwen2.5-Coder-32B-Instruct"
            />
          </label>
          {draft.kind !== "mock" ? (
            <label className="checkbox-field span-2">
              <input
                type="checkbox"
                checked={draft.accept_any_model}
                onChange={(event) => setDraft({ ...draft, accept_any_model: event.target.checked })}
              />
              <span>
                Allow undeclared models (pass-through to this provider). Keep off to prevent model-name typos from being
                routed silently.
              </span>
            </label>
          ) : null}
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
          <div className="span-2" style={{ borderTop: "1px solid var(--border)", paddingTop: 12 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
              <button type="button" className="btn btn-ghost" onClick={testDraft} disabled={draftTesting}>
                {draftTesting ? <Spinner size={13} /> : <ShieldCheck size={14} />} {t("Test connection")}
              </button>
              <label className="checkbox-field" style={{ margin: 0 }}>
                <input
                  type="checkbox"
                  checked={testStream}
                  onChange={(event) => setTestStream(event.target.checked)}
                />
                <span>{t("Also test streaming")}</span>
              </label>
              {modal === "edit" && editing?.has_api_key && !draft.api_key.trim() ? (
                <span className="muted small">{t("Uses the stored API key")}</span>
              ) : null}
            </div>
            <div className="muted small" style={{ marginTop: 6 }}>
              {t(
                "Runs model discovery plus a real minimal chat call against the values above. Nothing is saved.",
              )}
            </div>
            {draftTest ? (
              <div
                className={`test-result ${draftTest.ok ? "ok" : "bad"}`}
                style={{ marginTop: 10, alignItems: "flex-start" }}
              >
                {draftTest.ok ? <CheckCircle2 size={14} /> : <AlertTriangle size={14} />}
                <div style={{ display: "grid", gap: 4, minWidth: 0 }}>
                  <strong>
                    {draftTest.ok
                      ? `Verified${draftTest.model_tested ? ` ${draftTest.model_tested}` : ""} in ${draftTest.latency_ms}ms`
                      : draftTest.detail || "Connection test failed"}
                  </strong>
                  {draftTest.steps?.map((step, index) => (
                    <span key={`${step.name}-${index}`} className="small" style={{ overflowWrap: "anywhere" }}>
                      {stepSummary(step)}
                    </span>
                  ))}
                  {draftTest.models?.length ? (
                    <>
                      <span className="muted small" style={{ overflowWrap: "anywhere" }}>
                        {`${draftTest.models.length} models discovered: ${draftTest.models.slice(0, 6).join(", ")}${
                          draftTest.models.length > 6 ? " …" : ""
                        }`}
                      </span>
                      <div>
                        <button type="button" className="btn btn-ghost btn-sm" onClick={applyDiscoveredModels}>
                          {t("Use discovered models")}
                        </button>
                      </div>
                    </>
                  ) : null}
                </div>
              </div>
            ) : null}
          </div>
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