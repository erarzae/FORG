import type { ReactNode } from "react";
import Image from "next/image";
import type { ApiConnectionState } from "@/hooks/use-api-health";

type AppShellProps = {
  children: ReactNode;
  connection: ApiConnectionState;
  connectionError: string | null;
  executionLabel: string;
  email: string;
  isAdmin?: boolean;
  current?: "overview" | "accounts";
  signOut: () => Promise<void>;
};

const navigation = [
  { label: "overview", href: "/" },
  { label: "tasks", href: "/#tasks" },
  { label: "system", href: "/#system" },
  { label: "repositories", href: "/#repositories" },
  { label: "activity", href: "/#activity" },
];

// Hiding this is not what protects it: the page and the API check again.
const administration = { label: "accounts", href: "/admin" };

const planned = ["projects", "agents", "integrations"];

export const connectionLabels: Record<ApiConnectionState, string> = {
  checking: "Checking",
  connected: "Connected",
  disconnected: "Disconnected",
};

export function AppShell({
  children,
  connection,
  connectionError,
  executionLabel,
  email,
  isAdmin = false,
  current = "overview",
  signOut,
}: AppShellProps) {
  return (
    <div className="app-shell">
      <aside className="sidebar" aria-label="FORG workspace">
        <a className="brand" href="/" aria-label="FORG overview">
          <span className="brand-mark" aria-hidden="true">
            <Image src="/forg-logo.webp" alt="" fill sizes="20px" style={{ objectFit: "contain" }} />
          </span>
          FORG
        </a>
        <nav className="primary-nav" aria-label="Main navigation">
          {[...navigation, ...(isAdmin ? [administration] : [])].map((item) => (
            <a
              className={`nav-item${item.label === current ? " selected" : ""}`}
              href={item.href}
              aria-current={item.label === current ? "page" : undefined}
              key={item.label}
            >
              <span className="nav-prompt" aria-hidden="true">{item.label === current ? ">" : "/"}</span>
              {item.label}
            </a>
          ))}
          {planned.map((label) => (
            <span className="nav-item disabled" aria-disabled="true" key={label}>
              <span className="nav-prompt" aria-hidden="true">/</span>
              {label}
              <span className="nav-hint">soon</span>
            </span>
          ))}
        </nav>
      </aside>

      <div className="main-column">
        <header className="topbar">
          <h1 className="breadcrumb">
            <span>forg</span><span aria-hidden="true">/</span>
            <span>local</span><span aria-hidden="true">/</span>
            <strong>{current}</strong>
          </h1>
          <span
            className="api-state"
            data-state={connection}
            role="status"
            aria-live="polite"
            title={connectionError ?? "FORG API health status"}
          >
            <i aria-hidden="true" /> API {connectionLabels[connection]}
          </span>
          <div className="account">
            <span className="account-email" title={email}>{email}</span>
            <button className="text-action" type="button" onClick={() => void signOut()}>
              Sign out
            </button>
          </div>
        </header>
        <main className="page">{children}</main>
        <footer className="statusbar">
          <span className="statusbar-mode">approval required</span>
          <span>execution: {executionLabel.toLowerCase()}</span>
          <span className="statusbar-end">API health every 15s</span>
        </footer>
      </div>
    </div>
  );
}
