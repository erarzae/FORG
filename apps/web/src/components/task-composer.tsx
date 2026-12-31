"use client";

import { type FormEvent, type KeyboardEvent, useCallback, useEffect, useRef, useState } from "react";
import { ComposerIndex } from "@/components/repository-index";
import { RepositoryPicker } from "@/components/repository-picker";
import { isGitHubProblem, useGitHub } from "@/hooks/use-github";
import type { InspectedHandler } from "@/hooks/use-repository-index";
import { type ForgTask, registerGitHubRepository, type Repository } from "@/lib/api/client";
import {
  type GitHubBranches,
  type GitHubRepository,
  listGitHubBranches,
  selectGitHubRepository,
  uploadRepositoryZip,
} from "@/lib/api/github";
import { keepDraft, takeDraft } from "@/lib/github-window";

const POPOVER = "repository-popover";

function repositoryName(repository: Repository): string {
  return repository.owner && repository.name
    ? `${repository.owner}/${repository.name}`
    : repository.display_name;
}

export type AfterSaving = "queue" | "plan" | "index";

type TaskComposerProps = {
  /** Saves the task. It rejects if nothing was saved, and the draft then stays. */
  onSubmit: (
    description: string,
    repository: Repository | null,
    next: AfterSaving,
  ) => Promise<ForgTask>;
  tasks: ForgTask[];
  tasksLoading: boolean;
  /** The task that is being indexed in the task details. */
  indexingTaskId: string | null;
  onInspected: InspectedHandler;
  /** A repository that was just deleted, which can no longer be selected here. */
  deletedRepositoryId?: string | null;
};

/** Where a task starts: what to do, and in which repository and branch. */
export function TaskComposer({
  onSubmit,
  tasks,
  tasksLoading,
  indexingTaskId,
  onInspected,
  deletedRepositoryId = null,
}: TaskComposerProps) {
  const [description, setDescription] = useState("");
  const [repository, setRepository] = useState<Repository | null>(null);
  const [branches, setBranches] = useState<GitHubBranches | null>(null);
  const [saving, setSaving] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  // A second click can come before the first one has disabled the buttons.
  const sending = useRef(false);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const draft = useRef({ description, repository });
  draft.current = { description, repository };
  const github = useGitHub(useCallback(() => keepDraft(draft.current), []));
  const { returned } = github;
  const picker = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const installationId = repository?.github_installation_id ?? null;
  const githubId = repository?.github_repository_id ?? null;
  const busy = submitting || saving !== null;

  useEffect(() => {
    const kept = takeDraft();
    if (!kept) return;
    setDescription(kept.description);
    setRepository(kept.repository);
    setOpen(true);
    if (kept.result) void returned(kept.result);
  }, [returned]);

  useEffect(() => {
    if (!deletedRepositoryId) return;
    setRepository((current) => (current?.id === deletedRepositoryId ? null : current));
  }, [deletedRepositoryId]);

  useEffect(() => {
    setBranches(null);
    if (installationId === null || githubId === null) return;
    const controller = new AbortController();
    listGitHubBranches(installationId, githubId, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setBranches(result);
      })
      .catch(() => {
        // The selected branch is still shown.
      });
    return () => controller.abort();
  }, [installationId, githubId]);

  useEffect(() => {
    if (!open) return;
    const closeOutside = (event: MouseEvent) => {
      if (!picker.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", closeOutside);
    return () => document.removeEventListener("mousedown", closeOutside);
  }, [open]);

  /** Continue with the description after choosing. */
  function proceed() {
    setOpen(false);
    textarea.current?.focus();
  }

  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  /** Prepares a snapshot. The earlier selection stays if that fails. */
  async function choose(label: string, load: () => Promise<Repository>) {
    if (busy) return;
    proceed();
    setSaving(label);
    setError(null);
    try {
      setRepository(await load());
    } catch (selectError) {
      setError(selectError instanceof Error ? selectError.message : "The repository could not be selected.");
      if (isGitHubProblem(selectError)) void github.refreshStatus();
    } finally {
      setSaving(null);
    }
  }

  const pickGitHub = (item: GitHubRepository) =>
    choose(`${item.owner}/${item.name}`, () =>
      selectGitHubRepository(item.installation_id, item.github_repository_id));

  function changeBranch(branch: string) {
    if (!repository || installationId === null || githubId === null) return;
    void choose(`${repositoryName(repository)} · ${branch}`, () =>
      selectGitHubRepository(installationId, githubId, branch));
  }

  async function submit(next: AfterSaving): Promise<ForgTask | null> {
    if (busy || sending.current || !description.trim()) return null;
    sending.current = true;
    setSubmitting(true);
    setError(null);
    try {
      const task = await onSubmit(description, repository, next);
      setDescription("");
      return task;
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : "Task submission failed.");
      if (isGitHubProblem(submitError)) void github.refreshStatus();
      return null;
    } finally {
      sending.current = false;
      setSubmitting(false);
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    void submit("plan");
  }

  function handleKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) return;
    event.preventDefault();
    void submit("plan");
  }

  const branch = repository?.selected_branch ?? null;
  const branchNames = branches?.items ?? [];
  const connection = github.status?.state;

  return (
    <>
      <section className="command composer" aria-label="Task composer">
        <div className="composer-bar" ref={picker}>
          <button
            ref={trigger}
            className="repo-trigger"
            type="button"
            aria-haspopup="dialog"
            aria-expanded={open}
            aria-controls={open ? POPOVER : undefined}
            disabled={busy}
            onClick={() => setOpen(!open)}
          >
            <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 3v7M4 6h5a3 3 0 0 0 3-3M4 10v3M12 3V2" /><circle cx="4" cy="2.5" r="1.3" /><circle cx="4" cy="13" r="1.3" /><circle cx="12" cy="2.5" r="1.3" /></svg>
            <span>
              {saving ?? (repository
                ? repositoryName(repository)
                : connection === "disconnected" || connection === "revoked"
                  ? "Connect GitHub or select a repository"
                  : "Select a repository")}
            </span>
            <span className="repo-caret" aria-hidden="true">▾</span>
          </button>
          {saving && <span className="composer-saving" role="status">Saving a snapshot…</span>}
          {!saving && repository && (
            <>
              {repository.visibility && (
                <span className="repo-tag" data-visibility={repository.visibility}>{repository.visibility}</span>
              )}
              {githubId !== null && branch ? (
                <label className="composer-branch">
                  <span>branch</span>
                  <select value={branch} disabled={busy} onChange={(event) => changeBranch(event.target.value)}>
                    {!branchNames.includes(branch) && <option value={branch}>{branch}</option>}
                    {branchNames.map((name) => (
                      <option key={name} value={name}>
                        {name === branches?.default_branch ? `${name} (default)` : name}
                      </option>
                    ))}
                  </select>
                </label>
              ) : (
                branch && <span className="composer-branch"><span>branch</span> {branch}</span>
              )}
              {repository.commit_sha && <code className="composer-commit">{repository.commit_sha.slice(0, 7)}</code>}
              <button className="composer-clear" type="button" aria-label="Remove repository" disabled={busy} onClick={() => setRepository(null)}>×</button>
            </>
          )}
          <span className="api-state composer-connection" data-state={connection === "connected" ? "connected" : connection === "revoked" ? "disconnected" : undefined}>
            <i />
            {connection === "connected"
              ? `GitHub: ${github.status?.login}`
              : connection === "revoked"
                ? "GitHub: reconnect"
                : connection === "disconnected"
                  ? "GitHub: not connected"
                  : connection === "not_configured"
                    ? "GitHub: not configured"
                    : "GitHub: unknown"}
          </span>
          {open && (
            <RepositoryPicker
              id={POPOVER}
              github={github}
              selected={repository}
              onPickGitHub={(item) => void pickGitHub(item)}
              onPickSaved={(item) => {
                setRepository(item);
                setError(null);
                proceed();
              }}
              onAddUrl={(url) => void choose(url, () => registerGitHubRepository(url))}
              onUpload={(file) => void choose(file.name, () => uploadRepositoryZip(file))}
              onDisconnected={() => {
                if (githubId !== null) setRepository(null);
              }}
              onClose={close}
            />
          )}
        </div>
        {!saving && repository && (
          <ComposerIndex
            key={repository.id}
            repositoryId={repository.id}
            tasks={tasks}
            tasksLoading={tasksLoading}
            activeTaskId={indexingTaskId}
            hasDescription={Boolean(description.trim())}
            busy={busy}
            onSaveTask={() => submit("index")}
            onInspected={onInspected}
          />
        )}
        <form onSubmit={handleSubmit}>
          <label className="command-label" htmlFor="task-description">New task</label>
          <div className="command-line">
            <span className="prompt-mark" aria-hidden="true">forg &gt;</span>
            <textarea
              ref={textarea}
              id="task-description"
              aria-describedby="command-help"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              onKeyDown={handleKey}
              placeholder="Describe what you want FORG to build, fix or improve..."
              maxLength={10_000}
              required
              rows={3}
            />
          </div>
          <div className="command-footer">
            <span id="command-help">
              {repository
                ? "FORG reads the snapshot and writes a plan. It changes nothing."
                : "No repository selected, so the plan cannot use your code."}
              {" "}Ctrl+Enter to plan.
            </span>
            <span className="composer-actions">
              <button className="cancel-task" type="button" disabled={busy || !description.trim()} onClick={() => void submit("queue")}>
                Queue only
              </button>
              <button className="primary-action" type="submit" disabled={busy || !description.trim()}>
                {submitting ? "Submitting…" : "Plan task"}
              </button>
            </span>
          </div>
        </form>
      </section>
      {error && <p className="task-feedback failure" role="alert">{error}</p>}
    </>
  );
}
