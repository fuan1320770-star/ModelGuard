import { useEffect, useState } from "react";
import { KeyRound, Plus, ShieldCheck, UserX } from "lucide-react";
import { api } from "../api";
import type { AuthContext, Role, User } from "../types";
import { formatDateTime, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const ROLES: Role[] = ["viewer", "operator", "admin", "owner"];
const ROLE_LABEL: Record<Role, string> = {
  viewer: "Viewer",
  operator: "Operator",
  admin: "Admin",
  owner: "Owner",
};

export function UsersPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Users & access · ModelGuard"));
  const toast = useToast();
  const [users, setUsers] = useState<User[]>([]);
  const [auth, setAuth] = useState<AuthContext | null>(null);
  const [loading, setLoading] = useState(true);
  const [createOpen, setCreateOpen] = useState(false);
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [role, setRole] = useState<Role>("viewer");
  const [saving, setSaving] = useState(false);
  const [keyUser, setKeyUser] = useState<User | null>(null);
  const [keyName, setKeyName] = useState("");
  const [createdKey, setCreatedKey] = useState<string | null>(null);
  const [keyRole, setKeyRole] = useState<Role>("viewer");
  const [keyExpires, setKeyExpires] = useState("");
  const [disabling, setDisabling] = useState<User | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const [userResult, me] = await Promise.all([api.users(), api.authMe()]);
      setUsers(userResult.items);
      setAuth(me);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load users", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const canManage = (targetRole: Role) => {
    if (!auth) return false;
    if (auth.role === "owner") return true;
    return auth.role === "admin" && (targetRole === "viewer" || targetRole === "operator");
  };

  const assignableRoles: Role[] =
    auth?.role === "owner" ? ROLES : auth?.role === "admin" ? ["viewer", "operator"] : [];

  const createUser = async () => {
    if (!email.trim()) {
      toast.push(t("Email is required"), "error");
      return;
    }
    setSaving(true);
    try {
      await api.createUser({ email: email.trim(), display_name: displayName.trim(), role });
      toast.push(t("User created"), "success");
      setCreateOpen(false);
      setEmail("");
      setDisplayName("");
      setRole("viewer");
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Create user failed"), "error");
    } finally {
      setSaving(false);
    }
  };

  const changeRole = async (user: User, next: Role) => {
    try {
      await api.updateUser(user.id, { role: next });
      toast.push(t("Role updated"), "success");
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Update failed"), "error");
    }
  };

  const openKeyModal = (user: User) => {
    setKeyUser(user);
    setKeyName(`${user.email.split("@")[0]}-key`);
    setKeyRole(user.role);
    setKeyExpires("");
    setCreatedKey(null);
  };

  const createKey = async () => {
    if (!keyUser || !keyName.trim()) return;
    setSaving(true);
    try {
      const result = await api.createKey(keyName.trim(), {
        user_id: keyUser.id,
        role: keyRole,
        expires_at: keyExpires ? new Date(keyExpires).toISOString() : undefined,
      });
      setCreatedKey(result.key || "");
      toast.push(t("API key created"), "success");
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to create key"), "error");
    } finally {
      setSaving(false);
    }
  };

  const disable = async () => {
    if (!disabling) return;
    try {
      await api.disableUser(disabling.id);
      toast.push(t("User disabled"), "success");
      setDisabling(null);
      await load();
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Disable failed"), "error");
    }
  };

  return (
    <div className="fade-in">
      <PageHeader
        eyebrow={t("Access control")}
        title={t("Users & access")}
        description={t(
          "Manage workspace principals, their roles and API keys. Roles are ordered viewer < operator < admin < owner.",
        )}
        actions={
          <button className="btn btn-primary" onClick={() => setCreateOpen(true)}>
            <Plus size={15} /> {t("New user")}
          </button>
        }
      />

      {auth && !auth.rbac_enabled && (
        <Notice tone="info" title={t("RBAC is disabled")}>
          {t(
            "Local single-user mode is active. Set MODELGUARD_RBAC_ENABLED=true to enforce roles and workspace isolation.",
          )}
        </Notice>
      )}

      <div className="card">
        {loading ? (
          <LoadingBlock label={t("Loading users…")} />
        ) : users.length === 0 ? (
          <EmptyState icon={ShieldCheck} title={t("No users yet")}>
            {t("Create the first user to issue scoped API keys.")}
          </EmptyState>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("User")}</th>
                  <th>{t("Role")}</th>
                  <th>{t("Status")}</th>
                  <th>{t("Last seen")}</th>
                  <th>{t("Created")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {users.map((user) => (
                  <tr key={user.id}>
                    <td>
                      <div className="cell-strong">{user.display_name || user.email}</div>
                      <div className="cell-sub mono">{user.email}</div>
                    </td>
                    <td>
                      {canManage(user.role) ? (
                        <select
                          className="input input-sm"
                          value={user.role}
                          onChange={(event) => changeRole(user, event.target.value as Role)}
                        >
                          {ROLES.filter(
                            (item) => item === user.role || assignableRoles.includes(item),
                          ).map((item) => (
                            <option key={item} value={item}>
                              {t(ROLE_LABEL[item])}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <Badge tone="info">{t(ROLE_LABEL[user.role])}</Badge>
                      )}
                    </td>
                    <td>
                      <Badge tone={user.status === "active" ? "success" : "muted"} dot>
                        {t(user.status)}
                      </Badge>
                    </td>
                    <td>{user.last_seen_at ? relativeTime(user.last_seen_at) : t("Never")}</td>
                    <td>{formatDateTime(user.created_at)}</td>
                    <td className="cell-actions">
                      <button className="btn btn-ghost btn-sm" onClick={() => openKeyModal(user)}>
                        <KeyRound size={13} /> {t("New key")}
                      </button>
                      {user.status === "active" && canManage(user.role) && auth?.user_id !== user.id && (
                        <button className="btn btn-ghost btn-sm" onClick={() => setDisabling(user)}>
                          <UserX size={13} /> {t("Disable")}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <Modal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title={t("New user")}
        subtitle={t("Users belong to the current workspace.")}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setCreateOpen(false)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-primary" onClick={createUser} disabled={saving}>
              {saving && <Spinner size={14} />} {t("Create user")}
            </button>
          </>
        }
      >
        <div className="form-grid">
          <label className="field">
            <span>{t("Email")}</span>
            <input value={email} onChange={(event) => setEmail(event.target.value)} placeholder="user@example.com" />
          </label>
          <label className="field">
            <span>{t("Display name")}</span>
            <input value={displayName} onChange={(event) => setDisplayName(event.target.value)} />
          </label>
          <label className="field">
            <span>{t("Role")}</span>
            <select value={role} onChange={(event) => setRole(event.target.value as Role)}>
              {ROLES.filter((item) => assignableRoles.includes(item)).map((item) => (
                <option key={item} value={item}>
                  {t(ROLE_LABEL[item])}
                </option>
              ))}
            </select>
          </label>
        </div>
      </Modal>

      <Modal
        open={Boolean(keyUser)}
        onClose={() => setKeyUser(null)}
        title={t("Issue API key")}
        subtitle={keyUser ? `${keyUser.display_name || keyUser.email} · ${keyUser.email}` : undefined}
        footer={
          createdKey ? (
            <button className="btn btn-primary" onClick={() => setKeyUser(null)}>
              {t("Done")}
            </button>
          ) : (
            <>
              <button className="btn btn-ghost" onClick={() => setKeyUser(null)}>
                {t("Cancel")}
              </button>
              <button className="btn btn-primary" onClick={createKey} disabled={saving}>
                {saving && <Spinner size={14} />} {t("Create key")}
              </button>
            </>
          )
        }
      >
        {createdKey ? (
          <div className="form-grid">
            <Notice tone="warning" title={t("Copy this key now")}>
              {t("The full key is shown only once.")}
            </Notice>
            <code className="mono key-reveal">{createdKey}</code>
            <button
              className="btn btn-ghost btn-sm"
              onClick={() => navigator.clipboard.writeText(createdKey).catch(() => undefined)}
            >
              {t("Copy")}
            </button>
          </div>
        ) : (
          <div className="form-grid">
            <label className="field">
              <span>{t("Key name")}</span>
              <input value={keyName} onChange={(event) => setKeyName(event.target.value)} />
            </label>
            <label className="field">
              <span>{t("Key role")}</span>
              <select value={keyRole} onChange={(event) => setKeyRole(event.target.value as Role)}>
                {ROLES.filter((item) => item === keyUser?.role || assignableRoles.includes(item)).map((item) => (
                  <option key={item} value={item}>
                    {t(ROLE_LABEL[item])}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>{t("Expires (optional)")}</span>
              <input type="datetime-local" value={keyExpires} onChange={(event) => setKeyExpires(event.target.value)} />
            </label>
          </div>
        )}
      </Modal>

      <Modal
        open={Boolean(disabling)}
        onClose={() => setDisabling(null)}
        title={t("Disable user")}
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setDisabling(null)}>
              {t("Cancel")}
            </button>
            <button className="btn btn-danger" onClick={disable}>
              {t("Disable")}
            </button>
          </>
        }
      >
        <p>
          {t("Disabling this user revokes all of their API keys immediately.")}{" "}
          <strong>{disabling?.email}</strong>
        </p>
      </Modal>
    </div>
  );
}
