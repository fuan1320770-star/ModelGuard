import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  AlertTriangle,
  Bell,
  CheckCircle2,
  ExternalLink,
  Eye,
  MessageSquare,
  Pencil,
  Plus,
  Power,
  RefreshCw,
  RotateCw,
  Send,
  Table2,
  Trash2,
  Webhook,
} from "lucide-react";
import { api } from "../api";
import type {
  BitableSyncRecord,
  NotificationDelivery,
  NotificationEventDetail,
  NotificationEventItem,
  NotificationMeta,
  NotificationSubscription,
} from "../types";
import { formatDateTime, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice, SeverityBadge, StatusBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { useDocumentTitle } from "../hooks";

type Channel = "feishu_webhook" | "feishu_chat";

interface SubscriptionForm {
  name: string;
  channel: Channel;
  target: string;
  secret: string;
  clearSecret: boolean;
  event_types: string[];
  min_severity: string;
  enabled: boolean;
}

const EMPTY_FORM: SubscriptionForm = {
  name: "",
  channel: "feishu_webhook",
  target: "",
  secret: "",
  clearSecret: false,
  event_types: ["trace.error", "security.*"],
  min_severity: "medium",
  enabled: true,
};

const PATTERN_LABELS: Record<string, string> = {
  "*": "All events",
  "security.*": "All security events",
};

function channelLabel(channel: string): string {
  return channel === "feishu_chat" ? "Feishu chat" : "Feishu webhook";
}

function payloadText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value, null, 2);
}

function DeliverySummary({ counts }: { counts: Record<string, number> }) {
  const entries = Object.entries(counts).filter(([key]) => key !== "total");
  if (!entries.length) return <span className="muted small">no subscribers</span>;
  return (
    <span className="delivery-summary">
      {counts.sent ? <Badge tone="success">sent {counts.sent}</Badge> : null}
      {counts.pending ? <Badge tone="info">pending {counts.pending}</Badge> : null}
      {counts.retrying ? <Badge tone="warning">retrying {counts.retrying}</Badge> : null}
      {counts.failed ? <Badge tone="danger">failed {counts.failed}</Badge> : null}
    </span>
  );
}

export function NotificationsPage() {
  useDocumentTitle("Feishu notifications · ModelGuard");
  const toast = useToast();
  const [searchParams] = useSearchParams();

  const [meta, setMeta] = useState<NotificationMeta | null>(null);
  const [subscriptions, setSubscriptions] = useState<NotificationSubscription[]>([]);
  const [events, setEvents] = useState<NotificationEventItem[]>([]);
  const [eventsTotal, setEventsTotal] = useState(0);
  const [syncs, setSyncs] = useState<BitableSyncRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [filterType, setFilterType] = useState("");
  const [filterSeverity, setFilterSeverity] = useState("");

  const [detailId, setDetailId] = useState<string | null>(null);
  const [detail, setDetail] = useState<NotificationEventDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailBusy, setDetailBusy] = useState(false);

  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<NotificationSubscription | null>(null);
  const [form, setForm] = useState<SubscriptionForm>(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState<NotificationSubscription | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [metaResult, subResult, eventResult, syncResult] = await Promise.all([
        api.notificationMeta(),
        api.subscriptions(),
        api.notificationEvents({
          type: filterType || undefined,
          severity: filterSeverity || undefined,
          limit: 60,
        }),
        api.bitableSyncs(30),
      ]);
      setMeta(metaResult);
      setSubscriptions(subResult.items);
      setEvents(eventResult.items);
      setEventsTotal(eventResult.total);
      setSyncs(syncResult.items);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load notification data", "error");
    } finally {
      if (!quiet) setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterType, filterSeverity]);

  const activeWork =
    (meta?.stats.deliveries.pending ?? 0) > 0 ||
    (meta?.stats.deliveries.retrying ?? 0) > 0 ||
    (meta?.stats.bitable_syncs.pending ?? 0) > 0 ||
    (meta?.stats.bitable_syncs.retrying ?? 0) > 0;
  useEffect(() => {
    if (!activeWork) return;
    const timer = window.setInterval(() => load(true), 2500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeWork]);

  const openEvent = async (eventId: string) => {
    setDetailId(eventId);
    setDetail(null);
    setDetailLoading(true);
    try {
      setDetail(await api.notificationEvent(eventId));
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load event", "error");
      setDetailId(null);
    } finally {
      setDetailLoading(false);
    }
  };

  useEffect(() => {
    const linked = searchParams.get("event");
    if (linked) openEvent(linked);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const refreshDetail = async () => {
    if (!detailId) return;
    try {
      setDetail(await api.notificationEvent(detailId));
    } catch {
      /* the list refresh below will surface any real problem */
    }
    load(true);
  };

  const openCreate = () => {
    setEditing(null);
    setForm(EMPTY_FORM);
    setModalOpen(true);
  };

  const openEdit = (subscription: NotificationSubscription) => {
    setEditing(subscription);
    setForm({
      name: subscription.name,
      channel: subscription.channel,
      target: "",
      secret: "",
      clearSecret: false,
      event_types: [...subscription.event_types],
      min_severity: subscription.min_severity,
      enabled: subscription.enabled,
    });
    setModalOpen(true);
  };

  const togglePattern = (pattern: string) => {
    setForm((current) => ({
      ...current,
      event_types: current.event_types.includes(pattern)
        ? current.event_types.filter((item) => item !== pattern)
        : [...current.event_types, pattern],
    }));
  };

  const submit = async () => {
    if (!form.name.trim()) {
      toast.push("Give the subscription a name", "error");
      return;
    }
    if (!editing && !form.target.trim()) {
      toast.push(form.channel === "feishu_chat" ? "Enter a Feishu chat_id" : "Enter the Feishu webhook URL", "error");
      return;
    }
    if (editing && form.channel !== editing.channel && !form.target.trim()) {
      toast.push("Enter a new target when switching channel", "error");
      return;
    }
    if (!form.event_types.length) {
      toast.push("Select at least one event type", "error");
      return;
    }
    setSaving(true);
    try {
      if (editing) {
        const body: Record<string, unknown> = {
          name: form.name.trim(),
          event_types: form.event_types,
          min_severity: form.min_severity,
          enabled: form.enabled,
        };
        if (form.channel !== editing.channel) body.channel = form.channel;
        if (form.target.trim()) body.target = form.target.trim();
        if (form.secret.trim()) body.secret = form.secret.trim();
        if (form.clearSecret) body.clear_secret = true;
        await api.updateSubscription(editing.id, body);
        toast.push("Subscription updated", "success");
      } else {
        await api.createSubscription({
          name: form.name.trim(),
          channel: form.channel,
          target: form.target.trim(),
          secret: form.secret.trim() || undefined,
          event_types: form.event_types,
          min_severity: form.min_severity,
          enabled: form.enabled,
        });
        toast.push("Subscription created", "success");
      }
      setModalOpen(false);
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to save subscription", "error");
    } finally {
      setSaving(false);
    }
  };

  const testSubscription = async (subscription: NotificationSubscription) => {
    setBusyId(subscription.id);
    try {
      await api.testSubscription(subscription.id);
      toast.push(`Test notification queued for ${subscription.name}`, "success");
      await load(true);
      if (detailId) await refreshDetail();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to queue test notification", "error");
    } finally {
      setBusyId(null);
    }
  };

  const toggleSubscription = async (subscription: NotificationSubscription) => {
    setBusyId(subscription.id);
    try {
      await api.updateSubscription(subscription.id, { enabled: !subscription.enabled });
      toast.push(subscription.enabled ? "Subscription paused" : "Subscription enabled", "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to update subscription", "error");
    } finally {
      setBusyId(null);
    }
  };

  const confirmDelete = async () => {
    if (!deleting) return;
    setBusyId(deleting.id);
    try {
      await api.deleteSubscription(deleting.id);
      toast.push("Subscription deleted", "success");
      setDeleting(null);
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to delete subscription", "error");
    } finally {
      setBusyId(null);
    }
  };

  const retryDelivery = async (delivery: NotificationDelivery) => {
    setDetailBusy(true);
    try {
      await api.retryDelivery(delivery.id);
      toast.push("Delivery queued for retry", "success");
      await refreshDetail();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Retry failed", "error");
    } finally {
      setDetailBusy(false);
    }
  };

  const retrySync = async (syncId: string) => {
    setDetailBusy(true);
    try {
      await api.retryBitableSync(syncId);
      toast.push("Bitable sync queued for retry", "success");
      await refreshDetail();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Retry failed", "error");
    } finally {
      setDetailBusy(false);
    }
  };

  const patternOptions = [
    { pattern: "*", label: "All events", zh: "全部事件" },
    ...(meta?.event_types ?? [])
      .filter((item) => item.id !== "system.test")
      .map((item) => ({ pattern: item.id, label: item.label, zh: item.label_zh })),
    { pattern: "security.*", label: "All security events", zh: "全部安全事件" },
  ];
  const patternLabel = (pattern: string) =>
    PATTERN_LABELS[pattern] ?? meta?.event_type_labels[pattern] ?? pattern;

  const stats = meta?.stats;
  const bitable = meta?.feishu;
  const detailEvent = detail?.event;
  const detailLinkTarget = detailEvent?.payload?.run_id
    ? { to: `/security/${String(detailEvent.payload.run_id)}`, label: "Open probe run" }
    : detailEvent?.trace_id
      ? { to: `/traces/${detailEvent.trace_id}`, label: "Open trace" }
      : detailEvent?.session_id
        ? { to: `/audit/${encodeURIComponent(detailEvent.session_id)}`, label: "Open audit session" }
        : null;

  return (
    <div className="page">
      <PageHeader
        eyebrow="Alerting & subscriptions"
        title="Feishu notifications"
        description="Model errors, probe vulnerabilities and runtime findings are published as events. Subscribers receive Feishu cards; qualifying high-severity events are mirrored into ModelGuard's own Feishu ledger (Bitable table or spreadsheet tab) as 待处理 tasks for follow-up agents."
        actions={
          <>
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />} Refresh
            </button>
            <button className="btn btn-primary" onClick={openCreate}>
              <Plus size={15} /> New subscription
            </button>
          </>
        }
      />

      <section className="kpi-grid kpi-grid-4">
        <div className="stat-card accent-red">
          <div className="stat-head">
            <span className="stat-label">Events</span>
            <span className="stat-icon"><Bell size={15} /></span>
          </div>
          <div className="stat-value">{stats?.events_total ?? "—"}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {stats ? `${stats.events_by_severity.critical ?? 0} critical · ${stats.events_by_severity.high ?? 0} high` : "loading"}
            </span>
          </div>
        </div>
        <div className="stat-card accent-teal">
          <div className="stat-head">
            <span className="stat-label">Subscriptions</span>
            <span className="stat-icon"><Send size={15} /></span>
          </div>
          <div className="stat-value">{stats ? `${stats.subscriptions_enabled}/${stats.subscriptions_total}` : "—"}</div>
          <div className="stat-foot"><span className="stat-hint">enabled / total</span></div>
        </div>
        <div className="stat-card accent-blue">
          <div className="stat-head">
            <span className="stat-label">Feishu pushes</span>
            <span className="stat-icon"><MessageSquare size={15} /></span>
          </div>
          <div className="stat-value">{stats?.deliveries.sent ?? "—"}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {stats
                ? `${stats.deliveries.pending ?? 0} pending · ${stats.deliveries.retrying ?? 0} retrying · ${stats.deliveries.failed ?? 0} failed`
                : "loading"}
            </span>
          </div>
        </div>
        <div className="stat-card accent-violet">
          <div className="stat-head">
            <span className="stat-label">Feishu ledger</span>
            <span className="stat-icon"><Table2 size={15} /></span>
          </div>
          <div className="stat-value">{stats?.bitable_syncs.synced ?? "—"}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {bitable?.ledger_configured
                ? `${stats?.bitable_syncs.pending ?? 0} pending · ${stats?.bitable_syncs.failed ?? 0} failed`
                : "not configured"}
            </span>
          </div>
        </div>
      </section>

      {bitable &&
        (bitable.ledger_configured ? (
          <div className="feishu-banner feishu-banner-on">
            <CheckCircle2 size={17} />
            <div>
              <div className="feishu-banner-title">
                {bitable.ledger_target === "sheet" ? "Feishu spreadsheet ledger active" : "Feishu Bitable ledger active"}
              </div>
              <div className="feishu-banner-body">
                {bitable.ledger_target === "sheet" ? (
                  <>
                    Tab <span className="mono">{bitable.sheet.sheet_name}</span> in spreadsheet{" "}
                    <span className="mono">{bitable.sheet.token_hint}</span>
                    {" · "}columns <span className="mono">{bitable.sheet.headers.length}</span>
                  </>
                ) : (
                  <>
                    Table <span className="mono">{bitable.table_name}</span>{" "}
                    {bitable.table_id ? (
                      <span className="mono">({bitable.table_id})</span>
                    ) : (
                      <span>
                        (resolved by name on first sync{bitable.auto_provision ? ", auto-created if missing" : ""})
                      </span>
                    )}
                    {" · "}app token <span className="mono">{bitable.app_token_hint}</span>
                    {" · "}columns <span className="mono">{bitable.fields.length}</span>
                  </>
                )}
                {" · "}filters: <span className="mono">{bitable.ledger_event_types.join(", ") || "—"}</span>
                {" ≥ "}
                <span className="mono">{bitable.ledger_min_severity}</span>
              </div>
            </div>
          </div>
        ) : (
          <Notice tone="warning" title="Feishu ledger is not configured yet">
            Events are still recorded locally and any Feishu webhook subscription works immediately. To mirror
            qualifying events into a ModelGuard ledger, configure either:{" "}
            <strong>Bitable</strong> — <span className="mono">MODELGUARD_FEISHU_APP_ID</span>,{" "}
            <span className="mono">MODELGUARD_FEISHU_APP_SECRET</span>,{" "}
            <span className="mono">MODELGUARD_FEISHU_BITABLE_APP_TOKEN</span> (optional{" "}
            <span className="mono">MODELGUARD_FEISHU_BITABLE_TABLE_ID</span>; otherwise the table{" "}
            <span className="mono">「{bitable.table_name}」</span> is located or created on first sync); or{" "}
            <strong>Spreadsheet</strong> — the same app credentials plus{" "}
            <span className="mono">MODELGUARD_FEISHU_SHEET_TOKEN</span> (token of a wiki node of type sheet; a tab{" "}
            <span className="mono">「{bitable.sheet.sheet_name}」</span> is created or reused). The Feishu app needs
            edit access to the document.
            {bitable.credentials_ready
              ? " App credentials are present; no ledger target token is set yet."
              : " App credentials are not present, so the Feishu chat channel is unavailable too."}
            {" "}Feishu custom bot webhooks do not require app credentials.
          </Notice>
        ))}

      {loading ? (
        <LoadingBlock label="Loading events and subscriptions…" />
      ) : (
        <>
          <div className="card table-card">
            <div className="card-head">
              <div>
                <h2>Subscriptions</h2>
                <p className="card-sub">
                  Users subscribe to event types and a minimum severity; matching events become Feishu cards delivered
                  through a durable retrying outbox.
                </p>
              </div>
              <div className="card-head-right">
                <Badge tone={subscriptions.length ? "info" : "muted"}>{subscriptions.length} total</Badge>
                <button className="btn btn-secondary btn-sm" onClick={openCreate}>
                  <Plus size={14} /> Subscribe
                </button>
              </div>
            </div>
            {subscriptions.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Name</th>
                      <th>Channel / target</th>
                      <th>Event types</th>
                      <th>Min severity</th>
                      <th>Status</th>
                      <th className="num">Last delivery</th>
                      <th className="num">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {subscriptions.map((subscription) => (
                      <tr key={subscription.id}>
                        <td>
                          <span className="model-cell">{subscription.name}</span>
                          <span className="sub-cell mono">{subscription.id}</span>
                        </td>
                        <td>
                          <span className="channel-cell">
                            {subscription.channel === "feishu_chat" ? <MessageSquare size={13} /> : <Webhook size={13} />}
                            {channelLabel(subscription.channel)}
                          </span>
                          <span className="sub-cell mono">{subscription.target_hint}</span>
                          {subscription.has_secret && <span className="inline-note">signed</span>}
                        </td>
                        <td>
                          <span className="pattern-list">
                            {subscription.event_types.map((pattern) => (
                              <Badge key={pattern} tone={pattern.includes("*") ? "violet" : "muted"}>
                                {patternLabel(pattern)}
                              </Badge>
                            ))}
                          </span>
                        </td>
                        <td>
                          <Badge tone={subscription.min_severity === "critical" ? "danger" : "muted"}>
                            ≥ {subscription.min_severity}
                          </Badge>
                        </td>
                        <td>
                          <Badge tone={subscription.enabled ? "success" : "muted"} dot>
                            {subscription.enabled ? "enabled" : "paused"}
                          </Badge>
                        </td>
                        <td className="num muted nowrap">{relativeTime(subscription.last_delivery_at)}</td>
                        <td>
                          <div className="row-actions">
                            <button
                              className="icon-btn"
                              title="Send test notification"
                              aria-label={`Send test notification to ${subscription.name}`}
                              onClick={() => testSubscription(subscription)}
                              disabled={busyId === subscription.id || !subscription.enabled}
                            >
                              {busyId === subscription.id ? <Spinner size={14} /> : <Send size={14} />}
                            </button>
                            <button
                              className="icon-btn"
                              title="Edit subscription"
                              aria-label={`Edit ${subscription.name}`}
                              onClick={() => openEdit(subscription)}
                            >
                              <Pencil size={14} />
                            </button>
                            <button
                              className="icon-btn"
                              title={subscription.enabled ? "Pause subscription" : "Enable subscription"}
                              aria-label={subscription.enabled ? "Pause subscription" : "Enable subscription"}
                              onClick={() => toggleSubscription(subscription)}
                              disabled={busyId === subscription.id}
                            >
                              <Power size={14} />
                            </button>
                            <button
                              className="icon-btn"
                              title="Delete subscription"
                              aria-label={`Delete ${subscription.name}`}
                              onClick={() => setDeleting(subscription)}
                              disabled={busyId === subscription.id}
                            >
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
                icon={Bell}
                title="No subscriptions yet"
                action={
                  <button className="btn btn-primary btn-sm" onClick={openCreate}>
                    <Plus size={14} /> New subscription
                  </button>
                }
              >
                Subscribe a Feishu group bot webhook (or an app chat_id) to model errors, probe vulnerabilities and
                runtime audit findings. Every attempt is logged and retried automatically.
              </EmptyState>
            )}
          </div>

          <div className="card table-card">
            <div className="card-head">
              <div>
                <h2>Event stream</h2>
                <p className="card-sub">
                  Durable record of alertable signals. Click an event to inspect payload, deliveries and the Bitable
                  row preview.
                </p>
              </div>
              <div className="card-head-right">
                <Badge tone="muted">{eventsTotal} total</Badge>
                <div className="select-field">
                  <select
                    aria-label="Filter by event type"
                    value={filterType}
                    onChange={(event) => setFilterType(event.target.value)}
                  >
                    <option value="">All event types</option>
                    {(meta?.event_types ?? [])
                      .filter((item) => item.id !== "system.test")
                      .map((item) => (
                        <option key={item.id} value={item.id}>
                          {item.label_zh} · {item.id}
                        </option>
                      ))}
                  </select>
                </div>
                <div className="select-field">
                  <select
                    aria-label="Filter by severity"
                    value={filterSeverity}
                    onChange={(event) => setFilterSeverity(event.target.value)}
                  >
                    <option value="">All severities</option>
                    {(meta?.severities ?? []).map((severity) => (
                      <option key={severity} value={severity}>
                        {severity}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            </div>
            {events.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Severity</th>
                      <th>Event</th>
                      <th>Session / Trace</th>
                      <th>Deliveries</th>
                      <th>Bitable</th>
                      <th className="num">Time</th>
                      <th className="num" />
                    </tr>
                  </thead>
                  <tbody>
                    {events.map((event) => (
                      <tr key={event.id} className="clickable-row" onClick={() => openEvent(event.id)}>
                        <td>
                          <SeverityBadge severity={event.severity} />
                        </td>
                        <td>
                          <span className="model-cell">{event.title}</span>
                          <span className="sub-cell">
                            {event.type_label} · <span className="mono">{event.type}</span> · {event.source}
                          </span>
                        </td>
                        <td>
                          <span className="sub-cell mono">{event.session_id || "—"}</span>
                          <span className="sub-cell mono">{event.trace_id || ""}</span>
                        </td>
                        <td>
                          <DeliverySummary counts={event.delivery_counts} />
                        </td>
                        <td>
                          {event.bitable_status ? (
                            <StatusBadge status={event.bitable_status} />
                          ) : (
                            <span className="muted small">—</span>
                          )}
                        </td>
                        <td className="num muted nowrap" title={formatDateTime(event.created_at)}>
                          {relativeTime(event.created_at)}
                        </td>
                        <td className="num">
                          <button
                            className="icon-btn"
                            title="View event detail"
                            aria-label={`View event ${event.title}`}
                            onClick={(clickEvent) => {
                              clickEvent.stopPropagation();
                              openEvent(event.id);
                            }}
                          >
                            <Eye size={14} />
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState icon={Bell} title="No matching events">
                Trigger a model error, run the weak mock target through security probes, or ingest a dangerous sandbox
                event — or generate the full demo from Overview.
              </EmptyState>
            )}
          </div>

          <div className="card table-card">
            <div className="card-head">
              <div>
                <h2>Feishu ledger queue</h2>
                <p className="card-sub">
                  Qualifying events ({bitable?.ledger_event_types.join(", ") || "—"} ≥{" "}
                  {bitable?.ledger_min_severity || "—"}) are written as rows with 状态=待处理, 建议动作 and 证据详情
                  so a follow-up agent can pick them up and resolve them.
                </p>
              </div>
              <div className="card-head-right">
                <Badge tone={bitable?.ledger_configured ? "success" : "muted"}>
                  {bitable?.ledger_configured
                    ? `configured · ${bitable.ledger_target}`
                    : "not configured"}
                </Badge>
              </div>
            </div>
            {syncs.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Status</th>
                      <th>Event</th>
                      <th>Table / Record</th>
                      <th className="num">Attempts</th>
                      <th className="num">Created</th>
                      <th className="num">Synced</th>
                      <th className="num">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {syncs.map((sync) => (
                      <tr key={sync.id}>
                        <td>
                          <StatusBadge status={sync.status} />
                        </td>
                        <td>
                          <button className="link-button" onClick={() => openEvent(sync.event_id)}>
                            {sync.event_title || sync.event_id}
                          </button>
                          <span className="sub-cell mono">{sync.event_id}</span>
                          {sync.last_error && <span className="sub-cell danger-text">{sync.last_error}</span>}
                        </td>
                        <td>
                          <span className="sub-cell mono">
                            {sync.target_kind === "sheet" ? "tab" : "table"} {sync.table_id || "auto"}
                          </span>
                          <span className="sub-cell mono">
                            {sync.record_id
                              ? `${sync.target_kind === "sheet" ? "range" : "record"} ${sync.record_id}`
                              : "not written"}
                          </span>
                        </td>
                        <td className="num mono">
                          {sync.attempts}/{sync.max_attempts}
                        </td>
                        <td className="num muted nowrap">{relativeTime(sync.created_at)}</td>
                        <td className="num muted nowrap">{relativeTime(sync.synced_at)}</td>
                        <td>
                          <div className="row-actions">
                            {(sync.status === "failed" || sync.status === "retrying") && (
                              <button
                                className="icon-btn"
                                title="Retry ledger sync"
                                aria-label="Retry ledger sync"
                                onClick={() => retrySync(sync.id)}
                                disabled={detailBusy}
                              >
                                <RotateCw size={14} />
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="table-empty">
                No ledger rows queued yet. {bitable?.ledger_configured
                  ? "The next qualifying event will be written to Feishu automatically."
                  : "Configure the Feishu credentials + Bitable app token (or spreadsheet token) to enable automatic ledger sync."}
              </div>
            )}
          </div>
        </>
      )}

      <Modal
        open={modalOpen}
        onClose={() => setModalOpen(false)}
        title={editing ? "Edit subscription" : "New subscription"}
        subtitle="Choose which events to receive and where Feishu should deliver them."
        width={620}
        footer={
          <>
            <button className="btn btn-secondary" onClick={() => setModalOpen(false)} disabled={saving}>
              Cancel
            </button>
            <button className="btn btn-primary" onClick={submit} disabled={saving}>
              {saving ? <Spinner size={14} /> : <Send size={14} />}
              {editing ? "Save changes" : "Create subscription"}
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field span-2">
            <span>Name</span>
            <input
              value={form.name}
              onChange={(event) => setForm({ ...form, name: event.target.value })}
              placeholder="Security on-call group"
              maxLength={120}
            />
          </label>
          <label className="field">
            <span>Channel</span>
            <select
              value={form.channel}
              onChange={(event) => setForm({ ...form, channel: event.target.value as Channel })}
            >
              <option value="feishu_webhook">Feishu custom bot webhook</option>
              <option value="feishu_chat" disabled={!bitable?.credentials_ready}>
                Feishu app chat message {bitable?.credentials_ready ? "" : "(app credentials needed)"}
              </option>
            </select>
          </label>
          <label className="field">
            <span>Minimum severity</span>
            <select
              value={form.min_severity}
              onChange={(event) => setForm({ ...form, min_severity: event.target.value })}
            >
              {(meta?.severities ?? ["critical", "high", "medium", "low", "info"]).map((severity) => (
                <option key={severity} value={severity}>
                  {severity}
                </option>
              ))}
            </select>
          </label>
          <label className="field span-2">
            <span>{form.channel === "feishu_chat" ? "Feishu chat_id" : "Feishu webhook URL"}</span>
            <input
              value={form.target}
              onChange={(event) => setForm({ ...form, target: event.target.value })}
              placeholder={
                editing
                  ? `Leave blank to keep current target (${editing.target_hint})`
                  : form.channel === "feishu_chat"
                    ? "oc_xxxxxxxxxxxxxxxxx"
                    : "https://open.feishu.cn/open-apis/bot/v2/hook/…"
              }
              spellCheck={false}
            />
          </label>
          {form.channel === "feishu_webhook" && (
            <label className="field span-2">
              <span>Signing secret (optional)</span>
              <input
                type="password"
                value={form.secret}
                onChange={(event) => setForm({ ...form, secret: event.target.value, clearSecret: false })}
                placeholder={
                  editing?.has_secret
                    ? "Leave blank to keep the existing signing secret"
                    : "Only needed when the custom bot has signature verification enabled"
                }
                autoComplete="new-password"
              />
              {editing?.has_secret && (
                <label className="checkbox-field">
                  <input
                    type="checkbox"
                    checked={form.clearSecret}
                    onChange={(event) => setForm({ ...form, clearSecret: event.target.checked })}
                  />
                  Remove the stored signing secret
                </label>
              )}
            </label>
          )}
          <div className="field span-2">
            <span>Event types</span>
            <div className="pattern-picker">
              {patternOptions.map((option) => {
                const selected = form.event_types.includes(option.pattern);
                return (
                  <button
                    key={option.pattern}
                    type="button"
                    className={`pattern-chip ${selected ? "active" : ""}`}
                    onClick={() => togglePattern(option.pattern)}
                    aria-pressed={selected}
                  >
                    <span className="pattern-chip-label">{option.label}</span>
                    <span className="pattern-chip-sub">
                      {option.zh} · <span className="mono">{option.pattern}</span>
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
          <label className="checkbox-field span-2">
            <input
              type="checkbox"
              checked={form.enabled}
              onChange={(event) => setForm({ ...form, enabled: event.target.checked })}
            />
            Enabled — deliver matching events as soon as they are published
          </label>
        </div>
      </Modal>

      <Modal
        open={Boolean(detailId)}
        onClose={() => {
          setDetailId(null);
          setDetail(null);
        }}
        title={detailEvent?.title ?? "Event detail"}
        subtitle={detailEvent ? `${detailEvent.type_label} · ${detailEvent.id}` : detailId ?? undefined}
        width={780}
        footer={
          <button
            className="btn btn-secondary"
            onClick={() => {
              setDetailId(null);
              setDetail(null);
            }}
          >
            Close
          </button>
        }
      >
        {detailLoading || !detail ? (
          <LoadingBlock label="Loading event detail…" />
        ) : (
          <div className="event-detail">
            <div className="event-detail-badges">
              <SeverityBadge severity={detail.event.severity} />
              <Badge tone="violet">{detail.event.type_label}</Badge>
              <Badge tone="muted">{detail.event.source}</Badge>
              {detail.bitable_sync && <StatusBadge status={detail.bitable_sync.status} />}
              <span className="muted small">{formatDateTime(detail.event.created_at)}</span>
              {detailLinkTarget && (
                <Link className="tiny-link" to={detailLinkTarget.to} onClick={() => setDetailId(null)}>
                  {detailLinkTarget.label} <ExternalLink size={12} />
                </Link>
              )}
            </div>
            <p className="event-detail-summary">{detail.event.summary}</p>
            {typeof detail.event.payload.recommendation === "string" && (
              <div className="event-recommendation">
                <div className="event-recommendation-title">建议动作</div>
                <div>{detail.event.payload.recommendation}</div>
              </div>
            )}
            <div className="event-detail-grid">
              {Object.entries(detail.event.payload)
                .filter(([key]) => !["recommendation"].includes(key) && !["detail"].includes(key))
                .map(([key, value]) => (
                  <div className="event-kv" key={key}>
                    <span className="event-kv-key mono">{key}</span>
                    <span className="event-kv-value">{payloadText(value)}</span>
                  </div>
                ))}
            </div>

            <div className="section-title">Feishu deliveries</div>
            {detail.deliveries.length ? (
              <div className="delivery-list">
                {detail.deliveries.map((delivery) => (
                  <div className="delivery-row" key={delivery.id}>
                    <div className="delivery-row-head">
                      <StatusBadge status={delivery.status} />
                      <span className="delivery-name">{delivery.subscription_name}</span>
                      <span className="muted small mono">{delivery.target_hint}</span>
                      <span className="muted small">
                        {delivery.attempts}/{delivery.max_attempts} attempts
                      </span>
                      {delivery.sent_at && <span className="muted small">{formatDateTime(delivery.sent_at)}</span>}
                      {delivery.status !== "sent" && (
                        <button
                          className="btn btn-secondary btn-sm"
                          onClick={() => retryDelivery(delivery)}
                          disabled={detailBusy}
                        >
                          <RotateCw size={13} /> Retry
                        </button>
                      )}
                    </div>
                    {delivery.last_error && <div className="delivery-error">{delivery.last_error}</div>}
                  </div>
                ))}
              </div>
            ) : (
              <p className="muted small">No subscription deliveries for this event.</p>
            )}

            <div className="section-title">Feishu ledger sync</div>
            {detail.bitable_sync ? (
              <div className="delivery-row">
                <div className="delivery-row-head">
                  <StatusBadge status={detail.bitable_sync.status} />
                  <span className="muted small mono">
                    {detail.bitable_sync.target_kind === "sheet" ? "tab" : "table"}{" "}
                    {detail.bitable_sync.table_id || "auto"}
                  </span>
                  <span className="muted small mono">
                    {detail.bitable_sync.target_kind === "sheet" ? "range" : "record"}{" "}
                    {detail.bitable_sync.record_id || "—"}
                  </span>
                  <span className="muted small">
                    {detail.bitable_sync.attempts}/{detail.bitable_sync.max_attempts} attempts
                  </span>
                  {(detail.bitable_sync.status === "failed" || detail.bitable_sync.status === "retrying") && (
                    <button
                      className="btn btn-secondary btn-sm"
                      onClick={() => retrySync(detail.bitable_sync!.id)}
                      disabled={detailBusy}
                    >
                      <RotateCw size={13} /> Retry
                    </button>
                  )}
                </div>
                {detail.bitable_sync.last_error && (
                  <div className="delivery-error">{detail.bitable_sync.last_error}</div>
                )}
              </div>
            ) : (
              <p className="muted small">
                No ledger sync row queued for this event.{" "}
                {detail.bitable_preview.eligible
                  ? "The dispatcher will create one on the next pass."
                  : detail.bitable_preview.configured
                    ? "Event is outside the ledger filter/severity threshold."
                    : "Configure the Feishu ledger to enable sync; preview below is the exact row that would be written."}
              </p>
            )}

            <div className="section-title">Feishu ledger record preview (dry-run)</div>
            <div className="event-detail-badges">
              <Badge tone={detail.bitable_preview.configured ? "success" : "muted"}>
                {detail.bitable_preview.configured ? "ledger configured" : "ledger not configured"}
              </Badge>
              <Badge tone={detail.bitable_preview.eligible ? "info" : "muted"}>
                {detail.bitable_preview.eligible ? "eligible for sync" : "not eligible"}
              </Badge>
              <span className="muted small">
                {detail.bitable_preview.target === "sheet" ? (
                  <>
                    tab {detail.bitable_preview.sheet_name} (spreadsheet columns mirror the fields below)
                  </>
                ) : (
                  <>
                    table {detail.bitable_preview.table_name}
                    {detail.bitable_preview.table_id ? ` (${detail.bitable_preview.table_id})` : " (auto-provisioned)"}
                  </>
                )}
              </span>
            </div>
            <CodeBlock
              title={
                detail.bitable_preview.target === "sheet"
                  ? `${detail.bitable_preview.sheet_name} · row values`
                  : `${detail.bitable_preview.table_name} · fields`
              }
              language="json"
              maxHeight={280}
              code={JSON.stringify(detail.bitable_preview.fields, null, 2)}
            />
            {Object.keys(detail.event.payload).length > 0 && (
              <details className="event-raw">
                <summary>Raw payload</summary>
                <CodeBlock language="json" maxHeight={240} code={JSON.stringify(detail.event.payload, null, 2)} />
              </details>
            )}
          </div>
        )}
      </Modal>

      <Modal
        open={Boolean(deleting)}
        onClose={() => setDeleting(null)}
        title="Delete subscription"
        subtitle={deleting?.name}
        width={440}
        footer={
          <>
            <button className="btn btn-secondary" onClick={() => setDeleting(null)} disabled={busyId === deleting?.id}>
              Cancel
            </button>
            <button className="btn btn-danger" onClick={confirmDelete} disabled={busyId === deleting?.id}>
              {busyId === deleting?.id ? <Spinner size={14} /> : <Trash2 size={14} />}
              Delete subscription
            </button>
          </>
        }
      >
        <div className="confirm-text">
          <AlertTriangle size={15} className="danger-text" /> Pending deliveries for{" "}
          <strong>{deleting?.name}</strong> will be cancelled. Already-sent delivery history is kept for auditing.
        </div>
      </Modal>
    </div>
  );
}