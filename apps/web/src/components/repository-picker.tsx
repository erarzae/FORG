"use client";

import { type FormEvent, type KeyboardEvent, useEffect, useId, useRef, useState } from "react";
import { repositoryLabel } from "@/components/repository-panel";
import type { GitHub } from "@/hooks/use-github";
import { listRepositories, type Repository } from "@/lib/api/client";
import { type GitHubRepository, MAX_UPLOAD_BYTES } from "@/lib/api/github";

const SHOWN = 100;

type Choice =
  | { key: string; kind: "github"; label: string; item: GitHubRepository }
  | { key: string; kind: "saved"; label: string; item: Repository };

type RepositoryPickerProps = {
  id: string;
  github: GitHub;
  selected: Repository | null;
  onPickGitHub: (item: GitHubRepository) => void;
  onPickSaved: (item: Repository) => void;
  onAddUrl: (url: string) => void;
  onUpload: (file: File) => void;
  onDisconnected: () => void;
  onClose: () => void;
};

export function updatedLabel(value: string | null, now = Date.now()): string | null {
  const time = value ? Date.parse(value) : Number.NaN;
  if (Number.isNaN(time)) return null;
  const hours = Math.max(0, Math.floor((now - time) / 3_600_000));
  if (hours < 1) return "updated just now";
  if (hours < 24) return `updated ${hours}h ago`;
  const days = Math.floor(hours / 24);
  return days < 60 ? `updated ${days}d ago` : `updated ${new Date(time).toISOString().slice(0, 10)}`;
}

/** Everything about choosing a repository, without leaving the task being written. */
export function RepositoryPicker(props: RepositoryPickerProps) {
  const { id, github, selected, onClose } = props;
  const { status, list, loading, refreshList } = github;
  const connected = status?.state === "connected";
  const [search, setSearch] = useState("");
  const [active, setActive] = useState(0);
  const [saved, setSaved] = useState<Repository[]>([]);
  const [url, setUrl] = useState("");
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const listId = useId();
  const searchBox = useRef<HTMLInputElement>(null);
  const activeOption = useRef<HTMLLIElement>(null);

  useEffect(() => {
    searchBox.current?.focus();
    const controller = new AbortController();
    listRepositories(controller.signal)
      .then((result) => {
        // Repositories from the App are listed as they are on GitHub now.
        if (!controller.signal.aborted) {
          setSaved(
            result.items.filter(
              (item) => !item.github_repository_id && !item.deletion_requested_at,
            ),
          );
        }
      })
      .catch(() => {
        // Only a shortcut to repositories added before.
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (connected && !list && !loading && !github.error) void refreshList();
  }, [connected, list, loading, github.error, refreshList]);

  const words = search.toLowerCase().split(/\s+/).filter(Boolean);
  const matches = (label: string) => words.every((word) => label.toLowerCase().includes(word));
  const fromGitHub: Choice[] = (list?.items ?? []).map((item) => ({
    key: `github-${item.github_repository_id}`,
    kind: "github",
    label: `${item.owner}/${item.name}`,
    item,
  }));
  const fromForg: Choice[] = saved.map((item) => ({
    key: `saved-${item.id}`,
    kind: "saved",
    label: repositoryLabel(item),
    item,
  }));
  const found = [...fromGitHub, ...fromForg].filter((choice) => matches(choice.label));
  const choices = found.slice(0, SHOWN);
  const current = Math.min(active, choices.length - 1);

  useEffect(() => {
    activeOption.current?.scrollIntoView?.({ block: "nearest" });
  }, [current]);

  function pick(choice: Choice) {
    if (choice.kind === "github") props.onPickGitHub(choice.item);
    else props.onPickSaved(choice.item);
  }

  function handleSearchKey(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!choices.length) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((current + step + choices.length) % choices.length);
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (choices[current]) pick(choices[current]);
    }
  }

  function handleUrl(event: FormEvent) {
    event.preventDefault();
    if (url.trim()) props.onAddUrl(url.trim());
  }

  function handleFile(file: File | undefined) {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".zip")) setUploadError("Choose a ZIP file.");
    else if (file.size > MAX_UPLOAD_BYTES) setUploadError("ZIP files can be at most 10 MB here.");
    else props.onUpload(file);
  }

  function isSelected(choice: Choice): boolean {
    return choice.kind === "github"
      ? selected?.github_repository_id === choice.item.github_repository_id
      : selected?.id === choice.item.id;
  }

  function option(choice: Choice) {
    const position = choices.indexOf(choice);
    const details =
      choice.kind === "github"
        ? [choice.item.default_branch, updatedLabel(choice.item.updated_at), choice.item.archived && "archived"]
        : [choice.item.source_type === "zip" ? "ZIP upload" : "public URL"];
    return (
      <li
        key={choice.key}
        id={`${listId}-${position}`}
        ref={position === current ? activeOption : undefined}
        role="option"
        aria-selected={isSelected(choice)}
        className={position === current ? "repo-option active" : "repo-option"}
        onMouseMove={() => setActive(position)}
        onClick={() => pick(choice)}
      >
        <span className="repo-option-name">{choice.label}</span>
        {choice.kind === "github" && (
          <span className="repo-tag" data-visibility={choice.item.visibility}>{choice.item.visibility}</span>
        )}
        <small>{details.filter(Boolean).join(" · ")}</small>
      </li>
    );
  }

  const group = (label: string, kind: Choice["kind"]) => {
    const items = choices.filter((choice) => choice.kind === kind);
    return items.length > 0 && (
      <ul role="group" aria-label={label}>
        <li className="repo-group" role="presentation">{label}</li>
        {items.map(option)}
      </ul>
    );
  };

  return (
    <div
      id={id}
      className="repo-popover"
      role="dialog"
      aria-label="Choose a repository"
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        onClose();
      }}
    >
      <div className="repo-connection">
        <span className="api-state" data-state={connected ? "connected" : status?.state === "revoked" ? "disconnected" : undefined}>
          <i />
          {connected ? `Connected as ${status.login}` : status?.state === "revoked" ? "Reconnect needed" : "GitHub not connected"}
        </span>
        {connected && !confirming && (
          <span className="repo-actions">
            <button type="button" disabled={loading} onClick={() => void refreshList()}>{loading ? "Refreshing…" : "Refresh"}</button>
            <button type="button" onClick={github.manageAccess}>Manage access</button>
            <button type="button" onClick={() => setConfirming(true)}>Disconnect</button>
          </span>
        )}
        {confirming && (
          <span className="repo-actions">
            Saved snapshots stay.
            <button
              type="button"
              className="danger"
              onClick={() => {
                setConfirming(false);
                void github.disconnect().then((done) => done && props.onDisconnected());
              }}
            >
              Disconnect GitHub
            </button>
            <button type="button" onClick={() => setConfirming(false)}>Keep</button>
          </span>
        )}
      </div>

      {!connected && (
        <div className="repo-connect">
          <p>{status?.message ?? "The GitHub connection could not be checked."}</p>
          {(status?.state === "disconnected" || status?.state === "revoked") && (
            <button className="plan-task" type="button" disabled={github.connecting} onClick={() => void github.connect()}>
              {github.connecting ? "Opening GitHub…" : status.state === "revoked" ? "Reconnect GitHub" : "Connect GitHub"}
            </button>
          )}
          {status?.state === "disconnected" && <small>FORG gets read-only access to the repositories you choose.</small>}
          {!status && <button className="cancel-task" type="button" onClick={() => void github.refreshStatus()}>Try again</button>}
        </div>
      )}
      {github.error && <p className="repo-note failure" role="alert">{github.error}</p>}

      <input
        ref={searchBox}
        className="repo-search"
        type="text"
        role="combobox"
        aria-label="Search repositories"
        aria-expanded={choices.length > 0}
        aria-controls={listId}
        aria-activedescendant={choices.length > 0 ? `${listId}-${current}` : undefined}
        autoComplete="off"
        spellCheck={false}
        placeholder="Search repositories"
        value={search}
        onChange={(event) => {
          setSearch(event.target.value);
          setActive(0);
        }}
        onKeyDown={handleSearchKey}
      />
      <div id={listId} className="repo-list" role="listbox" aria-label="Repositories" aria-busy={loading}>
        {group("GitHub", "github")}
        {group("Added to FORG", "saved")}
      </div>
      {found.length === 0 && (
        <p className="repo-note">
          {loading
            ? "Loading your repositories…"
            : search
              ? "No repository matches."
              : list
                ? list.installations === 0
                  ? "The FORG App has no repositories yet. Use Manage access to choose some on GitHub."
                  : "The FORG App can see no repositories. Use Manage access to add some."
                : "No repositories yet."}
        </p>
      )}
      {found.length > SHOWN && <p className="repo-note">{found.length - SHOWN} more. Type to narrow the list.</p>}
      {list?.truncated && <p className="repo-note">FORG lists only your first 1,000 repositories. Give the App fewer to see the rest.</p>}
      {Boolean(list?.suspended_installations) && <p className="repo-note">A suspended installation is hidden. Unsuspend it on GitHub to use it.</p>}

      <form className="repo-other" onSubmit={handleUrl}>
        <input
          type="text"
          inputMode="url"
          aria-label="Public GitHub URL"
          autoComplete="off"
          spellCheck={false}
          maxLength={512}
          placeholder="Public GitHub URL"
          value={url}
          onChange={(event) => setUrl(event.target.value)}
        />
        <button className="cancel-task" type="submit" disabled={!url.trim()}>Add URL</button>
        <label className="cancel-task repo-upload">
          Upload ZIP
          <input type="file" accept=".zip,application/zip" onChange={(event) => handleFile(event.target.files?.[0])} />
        </label>
      </form>
      {uploadError && <p className="repo-note failure" role="alert">{uploadError}</p>}
    </div>
  );
}
