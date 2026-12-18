import { useEffect, useState } from "react";
import {
  Copy,
  KeyRound,
  Plus,
  ShieldCheck,
  Trash2,
  Zap,
} from "lucide-react";
import { api } from "../api";
import type { ApiKey, SystemInfo } from "../types";
import { formatDateTime, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

export function KeysPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("API keys · ModelGuard"));
  const toast = useToast();
  const [keys, setKeys] = useState<ApiKey[]>([]);
  const [system, setSystem] = useState<SystemInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [modal, setModal] = useState(false);
  const [name, setName] = useState("openhands-local");
  const [creating, setCreating] = useState(false);
  const [createdKey, setCreatedKey] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const [keyResult, systemResult] = await Promise.all([api.keys(), api.system()]);
      setKeys(keyResult.items);
      setSystem(systemResult);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load API keys", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const create = async () => {
    if (!name.trim()) {
      toast.push("Give the key a name", "error");
      return;
    }
    setCreating(true);
    try {
      const result = await api.createKey(name.trim());
      setCreatedKey(result.key || "");
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to create key", "error");
    } finally {
      setCreating(false);
    }
  };

  const closeModal = () => {
    setModal(false);
    setCreatedKey(null);
    setName("openhands-local");
  };

  const revoke = async () => {
    if (!revoking) return;
    try {
      await api.revokeKey(revoking.id);
      toast.push("Key revoked", "success");
      setRevoking(null);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Revoke failed", "error");
    }
  };

  const copy = async (value: string) => {
    await navigator.clipboard.writeText(value).catch(() => undefined);
    toast.push("Copied to clipboard", "success");
  };

  const base = system?.gateway_base_url || "http://127.0.0.1:8000/v1";

  const curlSnippet = `curl ${base}/chat/completions \\
  -H "Authorization: Bearer mg_your_key" \\
  -H "X-ModelGuard-Session: ses_live_01" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "mock-orion-large",
    "messages": [{"role": "user", "content": "Explain HTTP caching"}],
    "stream": false
  }'`;

  const pythonSnippet = `from openai import OpenAI

client = OpenAI(
    base_url="${base}",
    api_key="mg_your_key",
)

response = client.chat.completions.create(
    model="mock-orion-large",
    messages=[{"role": "user", "content": "Explain HTTP caching"}],
    extra_headers={"X-ModelGuard-Session": "ses_live_01"},
)

print(response.choices[0].message.content)`;

  const litellmSnippet = `# litellm config.yaml — route LiteLLM through ModelGuard
model_list:
  - model_name: mock-orion-large
    litellm_params:
      model: openai/mock-orion-large
      api_base: ${base}
      api_key: mg_your_key`;

  return (
    <div className="page">
      <PageHeader
        title={t("API keys & integration")}
        description={t("Issue scoped gateway keys, point any OpenAI-compatible client at ModelGuard, and carry the session id into audit.")}
        actions={
          <button className="btn btn-primary" onClick={() => setModal(true)}>
            <Plus size={15} /> {t("New key")}
          </button>
        }
      />

      <div className="gateway-banner">
        <div className="gateway-banner-icon">
          <Zap size={18} />
        </div>
        <div>
          <strong>{t("Gateway endpoint")}</strong>
          <span className="mono">{base}</span>
        </div>
        <button className="btn btn-ghost btn-sm" onClick={() => copy(base)}>
          <Copy size={13} /> {t("Copy")}
        </button>
      </div>

      <Notice tone="info" title={t("Local-first security model")}>
        {t(
          "Gateway calls require an mg_ API key; upstream provider credentials never leave the server. The console itself is intended to run on localhost behind your own access control. Keys are stored only as SHA-256 hashes — the full value is shown once at creation.",
        )}
      </Notice>

      {loading ? (
        <LoadingBlock label={t("Loading keys…")} />
      ) : (
        <div className="card table-card">
          <div className="card-head">
            <div>
              <h2>{t("Gateway keys")}</h2>
              <p className="card-sub">{t("Used as {header}", { header: "Authorization: Bearer <key>" })}</p>
            </div>
            <Badge tone="muted">{t("{count} active", { count: keys.length })}</Badge>
          </div>
          {keys.length ? (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>{t("Key")}</th>
                    <th>{t("Prefix")}</th>
                    <th>{t("Created")}</th>
                    <th>{t("Last used")}</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {keys.map((key) => (
                    <tr key={key.id}>
                      <td>
                        <span className="key-name">
                          <KeyRound size={14} />
                          {key.name}
                        </span>
                      </td>
                      <td><span className="mono muted">{key.prefix}…</span></td>
                      <td className="muted nowrap">{formatDateTime(key.created_at)}</td>
                      <td className="muted nowrap">{key.last_used_at ? relativeTime(key.last_used_at) : t("never")}</td>
                      <td>
                        <button className="icon-btn" title={t("Revoke key")} onClick={() => setRevoking(key)}>
                          <Trash2 size={14} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState icon={KeyRound} title={t("No active keys")}>
              {t("Create a key to start sending traffic through the gateway.")}
            </EmptyState>
          )}
          {system?.bootstrap_key_file && (
            <div className="bootstrap-note">
              <ShieldCheck size={14} />
              {t("Bootstrap key file: {path}. It is written on first start and can be rotated by issuing a new key here.", {
                path: system.bootstrap_key_file,
              })}
            </div>
          )}
        </div>
      )}

      <div className="integration-grid">
        <div className="card integration-panel">
          <div className="card-head">
            <div>
              <h2>{t("Quick test")}</h2>
              <p className="card-sub">{t("Works with the built-in mock model")}</p>
            </div>
            <Badge tone="info">cURL</Badge>
          </div>
          <CodeBlock code={curlSnippet} language="bash" maxHeight={260} />
        </div>
        <div className="card integration-panel">
          <div className="card-head">
            <div>
              <h2>{t("OpenAI Python SDK")}</h2>
              <p className="card-sub">{t("Session header links traces to sandbox activity")}</p>
            </div>
            <Badge tone="violet">python</Badge>
          </div>
          <CodeBlock code={pythonSnippet} language="python" maxHeight={280} />
        </div>
      </div>

      <div className="card integration-panel">
        <div className="card-head">
          <div>
            <h2>{t("LiteLLM / OpenHands")}</h2>
            <p className="card-sub">
              {t(
                "Set the client's base_url, model and api_key to route through ModelGuard. If the client cannot send custom headers, put the session id in the OpenAI user field — the gateway uses it as a fallback.",
              )}
            </p>
          </div>
          <Badge tone="info">litellm</Badge>
        </div>
        <CodeBlock code={litellmSnippet} language="yaml" maxHeight={220} />
        <div className="integration-note">
          {t(
            "For agent runtimes, send X-ModelGuard-Session: <same id> on every model call and include that id in sandbox audit events. ModelGuard then shows the model calls and container events in one session timeline.",
          )}
        </div>
      </div>

      <Modal
        open={modal}
        onClose={closeModal}
        title={createdKey ? t("Key created") : t("Create gateway key")}
        subtitle={
          createdKey
            ? t("Copy it now — it cannot be shown again.")
            : t("Name it after the app or agent that will use it.")
        }
        width={560}
        footer={
          createdKey ? (
            <button className="btn btn-primary" onClick={closeModal}>
              {t("Done")}
            </button>
          ) : (
            <>
              <button className="btn btn-ghost" onClick={closeModal}>
                {t("Cancel")}
              </button>
              <button className="btn btn-primary" onClick={create} disabled={creating}>
                {creating ? <Spinner /> : <KeyRound size={15} />} {t("Create key")}
              </button>
            </>
          )
        }
      >
        {createdKey ? (
          <div className="created-key">
            <div className="created-key-value">
              <code>{createdKey}</code>
              <button className="btn btn-ghost btn-sm" onClick={() => copy(createdKey)}>
                <Copy size={14} /> {t("Copy")}
              </button>
            </div>
            <Notice tone="warning" title={t("Store this secret securely")}>
              {t("Only a hash is persisted. If you lose it, revoke the key and create a new one.")}
            </Notice>
          </div>
        ) : (
          <label className="field">
            <span>{t("Key name")}</span>
            <input value={name} onChange={(event) => setName(event.target.value)} autoFocus />
          </label>
        )}
      </Modal>

      <Modal
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        title={t("Revoke key")}
        subtitle={revoking?.name}
        width={440}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setRevoking(null)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-danger" onClick={revoke}>
              <Trash2 size={14} /> {t("Revoke")}
            </button>
          </>
        }
      >
        <p className="modal-text">
          {t("Requests using this key will immediately receive 401 Unauthorized. This cannot be undone.")}
        </p>
        <Notice tone="warning" title={t("Active integrations")}>
          {t("Update any client that uses {prefix}… before revoking.", { prefix: revoking?.prefix ?? "" })}
        </Notice>
      </Modal>
    </div>
  );
}