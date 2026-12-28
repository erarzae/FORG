import type { ReactNode } from "react";
import Image from "next/image";
import type { ApiConnectionState } from "@/hooks/use-api-health";

type AppShellProps = {
  children: ReactNode;
  connection: ApiConnectionState;
  connectionError: string | null;
};

const navigation = [
  { label: "Overview", href: "/", icon: "◫", current: true },
  { label: "Tasks", href: "#tasks", icon: "⌘" },
  { label: "Projects", icon: "▤" },
  { label: "Agents", icon: "⌁" },
  { label: "Integrations", icon: "◇" },
];

const connectionLabels: Record<ApiConnectionState, string> = {
  checking: "Checking",
  connected: "Connected",
  disconnected: "Disconnected",
};

export function AppShell({ children, connection, connectionError }: AppShellProps) {
  const connectionLabel = connectionLabels[connection];

  return (
    <div className="app-shell">
      <aside className="sidebar" aria-label="FORG workspace">
        <a className="brand" href="/" aria-label="FORG overview">
          <span className="brand-mark" aria-hidden="true">
            <Image
              src="/forg-logo.webp"
              alt=""
              fill
              sizes="27px"
              style={{ objectFit: "contain" }}
            />
          </span>
          <span>FORG</span>
          <span className="brand-version">WORKSPACE</span>
        </a>

        <div className="sidebar-section-label">WORKSPACE</div>
        <nav className="primary-nav" aria-label="Main navigation">
          {navigation.map((item) =>
            item.href ? (
              <a
                className={`nav-item${item.current ? " selected" : ""}`}
                href={item.href}
                aria-current={item.current ? "page" : undefined}
                key={item.label}
              >
                <span className="nav-icon" aria-hidden="true">{item.icon}</span>
                <span>{item.label}</span>
                {item.label === "Tasks" && <span className="nav-hint">QUEUE</span>}
              </a>
            ) : (
              <span className="nav-item disabled" aria-disabled="true" key={item.label}>
                <span className="nav-icon" aria-hidden="true">{item.icon}</span>
                <span>{item.label}</span>
                <span className="coming-soon">SOON</span>
              </span>
            ),
          )}
        </nav>

        <div className="sidebar-bottom">
          <div className="runtime-note">
            <span className="status-dot muted" aria-hidden="true" />
            <div>
              <strong>Execution runtime</strong>
              <small>Not configured</small>
            </div>
          </div>
          <div className="profile">
            <span className="avatar" aria-hidden="true">
              <Image
                src="/forg-logo.webp"
                alt=""
                fill
                sizes="28px"
                style={{ objectFit: "contain" }}
              />
            </span>
            <span><strong>FORG workspace</strong><small>Local workspace</small></span>
          </div>
        </div>
      </aside>

      <div className="main-column">
        <header className="topbar">
          <div className="breadcrumb"><span>Workspace</span><span aria-hidden="true">/</span><strong>Overview</strong></div>
          <div className="top-actions">
            <span
              className="api-state"
              data-state={connection}
              role="status"
              aria-live="polite"
              title={connectionError ?? "FORG API health status"}
            >
              <i aria-hidden="true" /> API {connectionLabel}
            </span>
            <span className="workspace-chip"><i aria-hidden="true" /> Local workspace</span>
          </div>
        </header>
        <main className="page">{children}</main>
      </div>
    </div>
  );
}
