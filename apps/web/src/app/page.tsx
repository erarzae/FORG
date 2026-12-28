"use client";

import { useApiHealth } from "@/hooks/use-api-health";
import Image from "next/image";
import { AppShell } from "@/components/app-shell";
import { TaskWorkspace } from "@/components/task-workspace";

export default function Home() {
  const { connection, error } = useApiHealth();

  return (
    <AppShell connection={connection} connectionError={error}>
      <section className="welcome" aria-labelledby="welcome-heading">
        <div className="welcome-copy">
          <div className="eyebrow">YOUR ENGINEERING WORKSPACE</div>
          <h1 id="welcome-heading">Good evening.<br />What are we <span>building</span> today?</h1>
          <p>Start with a clear brief. FORG will help you shape it into a plan.</p>
        </div>
        <div className="welcome-art" aria-hidden="true">
          <div className="orbit orbit-one" />
          <div className="orbit orbit-two" />
          <div className="core" aria-hidden="true">
            <Image
              src="/forg-logo.webp"
              alt=""
              fill
              sizes="47px"
              style={{ objectFit: "contain" }}
            />
          </div>
          <span className="spark spark-a">✳</span>
          <span className="spark spark-b">✦</span>
        </div>
      </section>

      <TaskWorkspace />

      <section className="system-status" aria-labelledby="system-status-heading">
        <div className="system-status-heading">
          <div>
            <div className="eyebrow">SYSTEM STATUS</div>
            <h2 id="system-status-heading">Service availability</h2>
          </div>
          <span className="status-caption">Live API health · checked every 15 seconds</span>
        </div>
        <div className="service-row">
          <span className="service-name"><i className="service-dot ready" /> Web workspace</span>
          <span className="service-value">Ready</span>
          <span className="service-name"><i className={`service-dot ${connection}`} /> FORG API</span>
          <span className={`service-value ${connection}`}>{connection === "checking" ? "Checking" : connection === "connected" ? "Connected" : "Disconnected"}</span>
        </div>
        {error && <p className="api-error" role="status">{error}</p>}
      </section>

      <footer className="page-footer">FORG <span>·</span> FOUNDATION WORKSPACE</footer>
    </AppShell>
  );
}
