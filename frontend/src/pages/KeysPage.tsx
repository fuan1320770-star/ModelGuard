import { useEffect, useState } from "react";
import {
  AlertTriangle,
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
import { useDocumentTitle } from "../hooks";

export function KeysPage() {
  useDocumentTitle("API keys · ModelGuard");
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
        title="API keys & integration"
        description="Issue scoped gateway keys, point any OpenAI-compatible client at ModelGuard, and carry the session id into audit."
        actions={
          <button className="btn btn-primary" onClick={() => setModal(true)}>
            <Plus size={15} /> New key
          </button>
        }
      />

      <div className="gateway-banner">
        <div className="gateway-banner-icon">
          <Zap size={18} />
        </div>
        <div>
          <strong>Gateway endpoint</strong>
          <span className="mono">{base}</span>
        </div>
        <button className="btn btn-ghost btn-sm" onClick={() => copy(base)}>
          <Copy size={13} /> Copy
        </button>
      </div>

      <Notice tone="info" title="Local-first security model">
        Gateway calls require an <code>mg_</code> API key; upstream provider credentials never leave the
        server. The console itself is intended to run on localhost behind your own access control. Keys are
        stored only as SHA-256 hashes — the full value is shown once at creation.
      </Notice>

      {loading ? (
        <LoadingBlock label="Loading keys…" />
      ) : (
        <div className="card table-card">
          <div className="card-head">
            <div>
              <h2>Gateway keys</h2>
              <p className="card-sub">Used as <code>Authorization: Bearer &lt;key&gt;</code></p>
            </div>
            <Badge tone="muted">{keys.length} active</Badge>
          </div>
          {keys.length ? (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Key</th>
                    <th>Prefix</th>
                    <th>Created</th>
                    <th>Last used</th>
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
                      <td className="muted nowrap">{key.last_used_at ? relativeTime(key.last_used_at) : "never"}</td>
                      <td>
                        <button className="icon-btn" title="Revoke key" onClick={() => setRevoking(key)}>
                          <Trash2 size={14} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState icon={KeyRound} title="No active keys">
              Create a key to start sending traffic through the gateway.
            </EmptyState>
          )}
          {system?.bootstrap_key_file && (
            <div className="bootstrap-note">
              <ShieldCheck size={14} />
              Bootstrap key file: <code>{system.bootstrap_key_file}</code>. It is written on first start and
              can be rotated by issuing a new key here.
            </div>
          )}
        </div>
      )}

      <div className="integration-grid">
        <div className="card integration-panel">
          <div className="card-head">
            <div>
              <h2>Quick test</h2>
              <p className="card-sub">Works with the built-in mock model</p>
            </div>
            <Badge tone="info">cURL</Badge>
          </div>
          <CodeBlock code={curlSnippet} language="bash" maxHeight={260} />
        </div>
        <div className="card integration-panel">
          <div className="card-head">
            <div>
              <h2>OpenAI Python SDK</h2>
              <p className="card-sub">Session header links traces to sandbox activity</p>
            </div>
            <Badge tone="violet">python</Badge>
          </div>
          <CodeBlock code={pythonSnippet} language="python" maxHeight={280} />
        </div>
      </div>

      <div className="card integration-panel">
        <div className="card-head">
          <div>
            <h2>LiteLLM / OpenHands</h2>
            <p className="card-sub">
              Set the client's <code>base_url</code>, <code>model</code> and <code>api_key</code> to route
              through ModelGuard. If the client cannot send custom headers, put the session id in the OpenAI{" "}
              <code>user</code> field — the gateway uses it as a fallback.
            </p>
          </div>
          <Badge tone="info">litellm</Badge>
        </div>
        <CodeBlock code={litellmSnippet} language="yaml" maxHeight={220} />
        <div className="integration-note">
          For agent runtimes, send <code>X-ModelGuard-Session: &lt;same id&gt;</code> on every model call and
          include that id in sandbox audit events. ModelGuard then shows the model calls and container events
          in one session timeline.
        </div>
      </div>

      <Modal
        open={modal}
        onClose={closeModal}
        title={createdKey ? "Key created" : "Create gateway key"}
        subtitle={createdKey ? "Copy it now — it cannot be shown again." : "Name it after the app or agent that will use it."}
        width={560}
        footer={
          createdKey ? (
            <button className="btn btn-primary" onClick={closeModal}>
              Done
            </button>
          ) : (
            <>
              <button className="btn btn-ghost" onClick={closeModal}>
                Cancel
              </button>
              <button className="btn btn-primary" onClick={create} disabled={creating}>
                {creating ? <Spinner /> : <KeyRound size={15} />} Create key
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
                <Copy size={14} /> Copy
              </button>
            </div>
            <Notice tone="warning" title="Store this secret securely">
              Only a hash is persisted. If you lose it, revoke the key and create a new one.
            </Notice>
          </div>
        ) : (
          <label className="field">
            <span>Key name</span>
            <input value={name} onChange={(event) => setName(event.target.value)} autoFocus />
          </label>
        )}
      </Modal>

      <Modal
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        title="Revoke key"
        subtitle={revoking?.name}
        width={440}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setRevoking(null)}>
              Cancel
            </button>
            <button className="btn btn-danger" onClick={revoke}>
              <Trash2 size={14} /> Revoke
            </button>
          </>
        }
      >
        <p className="modal-text">
          Requests using this key will immediately receive <code>401 Unauthorized</code>. This cannot be
          undone.
        </p>
        <Notice tone="warning" title="Active integrations">
          Update any client that uses <code>{revoking?.prefix}…</code> before revoking.
        </Notice>
      </Modal>
    </div>
  );
}