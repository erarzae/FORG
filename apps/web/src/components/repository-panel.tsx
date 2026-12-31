"use client";

import { type FormEvent, useEffect, useRef, useState } from "react";
import { IndexBadge, IndexReport, indexActionLabel } from "@/components/repository-index";
import { type InspectedHandler, useRepositoryIndex } from "@/hooks/use-repository-index";
import {
  associateTaskRepository,
  getRepository,
  listRepositories,
  registerGitHubRepository,
  type ForgTask,
  type Repository,
} from "@/lib/api/client";

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

export function repositoryLabel(repository: Repository): string {
  const name =
    repository.owner && repository.name
      ? `${repository.owner}/${repository.name}`
      : repository.display_name;
  const version = [repository.selected_branch, repository.commit_sha?.slice(0, 7)]
    .filter(Boolean)
    .join(" @ ");
  return version ? `${name} (${version})` : name;
}

type RepositoryPanelProps = {
  task: ForgTask;
  planning: boolean;
  onAttached: () => Promise<void>;
  onInspected: InspectedHandler;
  onBusyChange: (busy: boolean) => void;
};

/** The task's repository. It can only change before planning, but can be indexed at any time. */
export function RepositoryPanel(props: RepositoryPanelProps) {
  const { task, planning, onAttached, onBusyChange } = props;
  const [repository, setRepository] = useState<Repository | null>(null);
  const [known, setKnown] = useState<Repository[]>([]);
  const [url, setUrl] = useState("");
  const [knownId, setKnownId] = useState("");
  const [changing, setChanging] = useState(false);
  const [attaching, setAttaching] = useState(false);
  const [indexing, setIndexing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Kept if attaching fails, so that trying again does not register a second copy.
  const registered = useRef<{ url: string; repository: Repository } | null>(null);
  const attachedId = task.repository_id ?? null;
  const editable = task.status === "queued" && !planning;
  const showForm = editable && !indexing && (!attachedId || changing);

  useEffect(() => {
    onBusyChange(attaching || indexing);
    return () => onBusyChange(false);
  }, [attaching, indexing, onBusyChange]);

  useEffect(() => {
    setRepository(null);
    if (!attachedId) return;
    const controller = new AbortController();
    getRepository(attachedId, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setRepository(result);
      })
      .catch((loadError: unknown) => {
        if (!controller.signal.aborted) {
          setError(errorText(loadError, "The repository could not be loaded."));
        }
      });
    return () => controller.abort();
  }, [attachedId]);

  useEffect(() => {
    if (!showForm) return;
    const controller = new AbortController();
    listRepositories(controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setKnown(result.items.filter((item) => !item.deletion_requested_at));
      })
      .catch(() => {
        // Only a shortcut; a new repository can still be added by URL.
      });
    return () => controller.abort();
  }, [showForm]);

  async function handleAttach(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const reference = url.trim();
    if (attaching || (!knownId && !reference)) return;
    setAttaching(true);
    setError(null);
    try {
      let repositoryId = knownId;
      if (!repositoryId) {
        if (registered.current?.url !== reference) {
          registered.current = {
            url: reference,
            repository: await registerGitHubRepository(reference),
          };
        }
        repositoryId = registered.current.repository.id;
      }
      await associateTaskRepository(task.id, repositoryId);
      await onAttached();
      setUrl("");
      setKnownId("");
      setChanging(false);
    } catch (attachError) {
      setError(errorText(attachError, "The repository could not be attached."));
    } finally {
      setAttaching(false);
    }
  }

  return (
    <section className="generated-plan repository-panel" aria-label="Task repository">
      <h3>Repository</h3>
      {attachedId ? (
        <p>
          <code>{repository ? repositoryLabel(repository) : "Loading…"}</code>
          {editable && !indexing && !changing && (
            <button className="text-action" type="button" onClick={() => setChanging(true)}>
              Change
            </button>
          )}
        </p>
      ) : (
        <p>No repository attached. Attach one so the plan can use its code.</p>
      )}

      {showForm && (
        <form className="repository-form" onSubmit={(event) => void handleAttach(event)}>
          <label htmlFor="repository-url">GitHub repository URL</label>
          <div className="repository-field">
            <input
              id="repository-url"
              type="text"
              inputMode="url"
              autoComplete="off"
              spellCheck={false}
              maxLength={512}
              placeholder="https://github.com/owner/repository"
              value={url}
              disabled={attaching || Boolean(knownId)}
              onChange={(event) => setUrl(event.target.value)}
            />
            <button
              className="plan-task"
              type="submit"
              disabled={attaching || (!knownId && !url.trim())}
            >
              {attaching ? "Attaching…" : "Attach repository"}
            </button>
          </div>
          {known.length > 0 && (
            <>
              <label htmlFor="known-repository">Or use one added before</label>
              <select
                id="known-repository"
                value={knownId}
                disabled={attaching}
                onChange={(event) => setKnownId(event.target.value)}
              >
                <option value="">Add a new repository</option>
                {known.map((item) => (
                  <option key={item.id} value={item.id}>{repositoryLabel(item)}</option>
                ))}
              </select>
            </>
          )}
          <small>Public repositories only. Select private ones in the new task box. FORG can plan with them, but changes code only in repositories connected through GitHub.</small>
        </form>
      )}
      {error && <p className="task-feedback failure" role="alert">{error}</p>}

      {attachedId && (
        <RepositoryIndexing
          key={attachedId}
          taskId={task.id}
          editable={!planning && !attaching}
          onInspected={props.onInspected}
          onIndexingChange={setIndexing}
        />
      )}
    </section>
  );
}

function RepositoryIndexing({
  taskId,
  editable,
  onInspected,
  onIndexingChange,
}: {
  taskId: string;
  editable: boolean;
  onInspected: InspectedHandler;
  onIndexingChange: (indexing: boolean) => void;
}) {
  const index = useRepositoryIndex(taskId, onInspected);
  const { phase, result, start } = index;
  const busy = phase === "indexing" || phase === "loading";

  useEffect(() => {
    onIndexingChange(phase === "indexing");
    return () => onIndexingChange(false);
  }, [phase, onIndexingChange]);

  return (
    <div className="repository-index">
      <div className="repository-index-heading">
        <h3>Pinecone index</h3>
        <IndexBadge phase={phase} result={result} />
      </div>
      <IndexReport index={index} />
      {editable && phase !== "completed" && (
        <button className="plan-task" type="button" disabled={busy} onClick={start}>
          {indexActionLabel(index)}
        </button>
      )}
    </div>
  );
}
