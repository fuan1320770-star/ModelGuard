import { useEffect, useState, type ReactNode } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import {
  Activity,
  Bell,
  BookOpen,
  Boxes,
  Container,
  FileText,
  FlaskConical,
  KeyRound,
  LayoutDashboard,
  Moon,
  Plug,
  ShieldAlert,
  ShieldCheck,
  Sun,
  TerminalSquare,
  Workflow,
} from "lucide-react";
import { api } from "../api";
import { usePreferences } from "../preferences";
import type { SystemInfo } from "../types";

export function LogoMark({ size = 30 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true">
      <defs>
        <linearGradient id="mg-brand" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stopColor="#5eead4" />
          <stop offset="100%" stopColor="#818cf8" />
        </linearGradient>
      </defs>
      <path
        d="M16 3.2 26 7v7.6c0 6.3-4.1 10.8-10 14.2-5.9-3.4-10-7.9-10-14.2V7l10-3.8Z"
        fill="url(#mg-brand)"
        fillOpacity="0.12"
        stroke="url(#mg-brand)"
        strokeWidth="1.3"
      />
      <path
        d="M11.4 20.2v-7.4l4.6 4.3 4.6-4.3v7.4"
        stroke="url(#mg-brand)"
        strokeWidth="1.9"
        strokeLinecap="round"
        strokeLinejoin="round"
        fill="none"
      />
      <circle cx="16" cy="16" r="11.2" stroke="#5eead4" strokeOpacity="0.16" strokeDasharray="2 4" />
    </svg>
  );
}

const NAV = [
  { to: "/", label: "Overview", icon: LayoutDashboard, end: true },
  { to: "/traces", label: "Traces", icon: Activity },
  { to: "/models", label: "Model gateway", icon: Boxes },
  { to: "/evaluations", label: "Evaluations", icon: FlaskConical },
  { to: "/security", label: "Security probes", icon: ShieldAlert },
  { to: "/audit", label: "Runtime audit", icon: TerminalSquare },
  { to: "/sandbox", label: "Sandbox consistency", icon: Container },
  { to: "/tool-governance", label: "Tool governance", icon: ShieldCheck },
  { to: "/prompt-governance", label: "Prompts & skills", icon: FileText },
  { to: "/closed-loop", label: "Closed-loop governance", icon: Workflow },
  { to: "/notifications", label: "Feishu alerts", icon: Bell },
  { to: "/integrations", label: "Integrations", icon: Plug },
  { to: "/keys", label: "API keys", icon: KeyRound },
];

export function Shell() {
  const [system, setSystem] = useState<SystemInfo | null>(null);
  const [online, setOnline] = useState<boolean | null>(null);
  const location = useLocation();
  const { t, theme, toggleTheme, lang, setLang } = usePreferences();
  const themeLabel = t(theme === "dark" ? "Switch to light mode" : "Switch to dark mode");

  useEffect(() => {
    api
      .system()
      .then((info) => {
        setSystem(info);
        setOnline(true);
      })
      .catch(() => setOnline(false));
  }, [location.pathname]);

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <Link to="/" className="brand">
          <LogoMark />
          <span className="brand-text">
            <span className="brand-name">ModelGuard</span>
            <span className="brand-tag">{t("AI runtime governance")}</span>
          </span>
        </Link>

        <div className="nav-label">{t("Workspace")}</div>
        <nav className="nav">
          {NAV.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) => `nav-item ${isActive ? "active" : ""}`}
            >
              <item.icon size={17} />
              <span>{t(item.label)}</span>
            </NavLink>
          ))}
        </nav>

        <div className="sidebar-foot">
          <div className="local-chip">
            <span className={`status-dot ${online === false ? "offline" : ""}`} />
            {online === false ? t("API offline") : t("Local workspace")}
          </div>
          <div className="sidebar-meta">
            <span>v{system?.version ?? "0.1.0"}</span>
            <a href="/docs" target="_blank" rel="noreferrer">
              <BookOpen size={13} /> {t("API docs")}
            </a>
          </div>
        </div>
      </aside>

      <div className="app-main">
        <header className="topbar">
          <div className="crumbs">
            <span className="crumb-muted">ModelGuard</span>
            <span className="crumb-sep">/</span>
            <span className="crumb-strong">
              {system?.workspace
                ? system.workspace === "Local Workspace"
                  ? t("Local workspace")
                  : system.workspace
                : t("Local workspace")}
            </span>
          </div>
          <div className="topbar-right">
            <span className="topbar-item mono">{system?.gateway_base_url ?? "http://127.0.0.1:8000/v1"}</span>
            <span className="topbar-status">
              <span className={`status-dot ${online === false ? "offline" : ""}`} />
              {online === false ? t("offline") : t("gateway online")}
            </span>
            <div className="topbar-controls">
              <div className="lang-toggle" role="group" aria-label={t("Language")}>
                <button
                  type="button"
                  className={lang === "zh" ? "active" : ""}
                  onClick={() => setLang("zh")}
                  aria-pressed={lang === "zh"}
                  title="中文"
                >
                  中文
                </button>
                <button
                  type="button"
                  className={lang === "en" ? "active" : ""}
                  onClick={() => setLang("en")}
                  aria-pressed={lang === "en"}
                  title="English"
                >
                  EN
                </button>
              </div>
              <button
                type="button"
                className="icon-btn"
                onClick={toggleTheme}
                aria-label={themeLabel}
                title={themeLabel}
              >
                {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
              </button>
            </div>
          </div>
        </header>
        <main className="page-wrap">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
  back,
}: {
  eyebrow?: string;
  title: string;
  description?: string;
  actions?: ReactNode;
  back?: { to: string; label: string };
}) {
  return (
    <div className="page-head fade-in">
      <div className="page-head-text">
        {back && (
          <Link to={back.to} className="back-link">
            ← {back.label}
          </Link>
        )}
        {eyebrow && <div className="eyebrow">{eyebrow}</div>}
        <h1>{title}</h1>
        {description && <p>{description}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </div>
  );
}