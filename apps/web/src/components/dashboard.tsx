"use client";

import { AppShell } from "@/components/app-shell";
import { configurationStage } from "@/components/execution-panel";
import { TaskWorkspace } from "@/components/task-workspace";
import { useApiHealth } from "@/hooks/use-api-health";
import { useExecutionStatus } from "@/hooks/use-execution";

type DashboardProps = {
  email: string;
  isAdmin?: boolean;
  signOut: () => Promise<void>;
};

export function Dashboard({ email, isAdmin, signOut }: DashboardProps) {
  const health = useApiHealth();
  const execution = useExecutionStatus(health.connection === "connected");

  return (
    <AppShell
      connection={health.connection}
      connectionError={health.error}
      executionLabel={configurationStage(execution).label}
      email={email}
      isAdmin={isAdmin}
      signOut={signOut}
    >
      <TaskWorkspace health={health} executionStatus={execution} />
    </AppShell>
  );
}
