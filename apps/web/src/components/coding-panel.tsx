"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { newKey } from "@/hooks/use-execution";
import { RepositoryProjects } from "@/components/repository-projects";
import { mayHavePlan, mayRunAgain } from "@/components/task-status";
import {
  approveCoding,
  cancelExecution,
  getCoding,
  getCodingProposal,
  submitCodingSpecification,
  type CheckKind,
  type CodingApproval,
  type CodingCheck,
  type CodingChoice,
  type CodingDetail,
  type CodingProposal,
  type CodingResult,
  type ForgTask,
  type TaskExecution,
} from "@/lib/api/client";

type Step =
  | { name: "closed" }
  | { name: "choose"; proposal: CodingProposal; choice: CodingChoice }
  | { name: "approve"; proposal: CodingProposal; choice: CodingChoice; approval: CodingApproval };

function message(error: unknown): string {
  return error instanceof Error ? error.message : "The request failed.";
}

function lineStyle(line: string): string | undefined {
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+") && !line.startsWith("+++ ")) return "added";
  if (line.startsWith("-") && !line.startsWith("--- ")) return "removed";
  return undefined;
}

const kindLabels: Record<CheckKind, string> = {
  syntax: "syntax only",
  test: "tests",
  lint: "lint",
  typecheck: "type check",
  build: "build",
};

/** What the result shows, without claiming more than the checks that ran. */
const verdicts: Record<CodingResult["verification"], string> = {
  none: "Ready for review: no check applied to these changes",
  syntax_only: "Ready for review: only the syntax was checked",
  partial: "Ready for review: the checks that need no packages passed",
  checks: "Ready for review: the approved checks passed",
};

function command(check: CodingCheck): string {
  const text = check.argv.join(" ");
  return check.working_directory === "." ? text : `${text} (in ${check.working_directory})`;
}

function Approved({ approval }: { approval: CodingApproval }) {
  return (
    <>
      <p>
        Repository: <strong>{approval.repository}</strong>
        {approval.branch && <>, branch <code>{approval.branch}</code></>}
        {approval.commit && <>, commit <code>{approval.commit.slice(0, 12)}</code></>}
      </p>
      <p>Task: {approval.task_description}</p>
      <p>Plan: {approval.plan_summary}</p>
      <h4>Files FORG may change</h4>
      <ul>{approval.permitted_files.map((path) => <li key={path}><code>{path}</code></li>)}</ul>
      <p>
        {approval.allow_deletion ? "These files may also be deleted." : "No file may be deleted."}
      </p>
      <h4>Checks that will run</h4>
      <ul>
        {approval.checks.map((check) => (
          <li key={command(check)}><code>{command(check)}</code> — {kindLabels[check.kind]}</li>
        ))}
      </ul>
      {approval.checks.every((check) => check.kind === "syntax") && (
        <p>These checks only read the code. They do not show that it works.</p>
      )}
      <p>
        {approval.max_repairs === 0
          ? "If a check fails, FORG stops."
          : `If a check fails, FORG may correct its changes ${approval.max_repairs === 1 ? "once" : "twice"}.`}
      </p>
    </>
  );
}

function Choose({
  proposal,
  initial,
  busy,
  onReview,
  onClose,
}: {
  proposal: CodingProposal;
  initial: CodingChoice;
  busy: boolean;
  onReview: (choice: CodingChoice) => void;
  onClose: () => void;
}) {
  const [files, setFiles] = useState(initial.files.join("\n"));
  const [deletion, setDeletion] = useState(initial.allow_deletion);
  const [repairs, setRepairs] = useState(initial.max_repairs);
  const [syntax, setSyntax] = useState(initial.check_syntax);
  const [checks, setChecks] = useState(() => new Set(initial.checks.map(command)));
  const paths = Array.from(
    new Set(files.split("\n").map((path) => path.trim()).filter(Boolean)),
  );

  function submit(event: FormEvent) {
    event.preventDefault();
    onReview({
      files: paths,
      allow_deletion: deletion,
      max_repairs: repairs,
      check_syntax: syntax,
      checks: proposal.checks
        .filter((check) => check.needs.length === 0 && checks.has(command(check)))
        .map(({ argv, working_directory }) => ({ argv, working_directory })),
    });
  }

  return (
    <form className="coding-form" onSubmit={submit}>
      <RepositoryProjects profile={proposal.repository} />
      <label htmlFor="coding-files">Files FORG may change, one per line</label>
      <textarea
        id="coding-files"
        spellCheck={false}
        value={files}
        onChange={(event) => setFiles(event.target.value)}
      />
      {proposal.excluded_files.length > 0 && (
        <p>FORG never changes these planned files: {proposal.excluded_files.join(", ")}</p>
      )}
      <label className="choice">
        <input
          type="checkbox"
          checked={deletion}
          onChange={(event) => setDeletion(event.target.checked)}
        />
        Allow deleting these files
      </label>
      <fieldset>
        <legend>Checks to run after the changes</legend>
        <label className="choice">
          <input
            type="checkbox"
            checked={syntax}
            onChange={(event) => setSyntax(event.target.checked)}
          />
          Syntax of the changed files (JavaScript, TypeScript, and Python; needs no packages)
        </label>
        {proposal.checks.map((check) => {
          const id = command(check);
          const blocked = check.needs.length > 0;
          return (
            <label className="choice" key={id}>
              <input
                type="checkbox"
                disabled={blocked}
                checked={!blocked && checks.has(id)}
                onChange={(event) =>
                  setChecks((current) => {
                    const next = new Set(current);
                    if (event.target.checked) next.add(id);
                    else next.delete(id);
                    return next;
                  })
                }
              />
              <span>
                <code>{id}</code> — {kindLabels[check.kind]}
                {blocked && (
                  <small>
                    Requires a dependency strategy. Missing: {check.needs.slice(0, 5).join(", ")}
                    {check.needs.length > 5 && ` and ${check.needs.length - 5} more`}
                  </small>
                )}
              </span>
            </label>
          );
        })}
      </fieldset>
      <label className="choice">
        Corrections after a failed check
        <select value={repairs} onChange={(event) => setRepairs(Number(event.target.value))}>
          {[0, 1, 2].map((count) => <option key={count}>{count}</option>)}
        </select>
      </label>
      <div className="task-detail-actions">
        <button
          type="submit"
          className="plan-task"
          disabled={busy || paths.length === 0 || (!syntax && checks.size === 0)}
        >
          {busy ? "Checking…" : "Review before approving"}
        </button>
        <button type="button" className="cancel-task" onClick={onClose}>Close</button>
      </div>
    </form>
  );
}

const SERVICES = { model: "Model", github: "GitHub" };

/** What the agent says it did. FORG verified its changes without relying on this. */
function AgentActivity({ agent }: { agent: NonNullable<CodingResult["agent"]> }) {
  return (
    <details>
      <summary>
        The agent worked inside the Sprite: {agent.steps.length} steps, {agent.model_calls} model calls
        {agent.model_tokens ? `, ${agent.model_tokens.toLocaleString("en")} tokens` : ""}
      </summary>
      <ul>
        {agent.connectors.map((connector) => (
          <li key={connector.service}>
            {SERVICES[connector.service]} connector: {connector.state === "ready"
              ? "used without a key in the Sprite"
              : `not used (${connector.state.replaceAll("_", " ")})`}
          </li>
        ))}
      </ul>
      <ol>
        {agent.steps.map((step, index) => (
          <li key={index}>
            {step.action.replaceAll("_", " ")}
            {step.path && <> <code>{step.path}</code></>}
            {!step.ok && " — refused"}
          </li>
        ))}
      </ol>
    </details>
  );
}

const KINDS = {
  valid: "valid input",
  malformed: "malformed input",
  boundary: "limit",
  wrong_type: "wrong type",
  other: "behavior",
};

/** What passed tests do not show. They never prove that the task was done right. */
function Coverage({ result }: { result: CodingResult }) {
  const untested = result.untested_requirements ?? [];
  const cases = result.agent?.cases ?? [];
  const dropped = result.agent?.dropped_tests ?? [];
  return (
    <>
      {result.test_author === "agent" && (
        <p>
          The agent wrote or changed tests itself. They show that the code does what the agent
          expected, not that every requirement is met.
        </p>
      )}
      {result.agent?.later_version_failed && (
        <p className="task-feedback failure">
          The agent went on after this version, and a later one failed the checks. This version
          may therefore miss something.
        </p>
      )}
      {untested.length > 0 && (
        <>
          <h4>Requirements without a test</h4>
          <ul>{untested.map((text, index) => <li key={index}>{text}</li>)}</ul>
        </>
      )}
      {dropped.length > 0 && (
        <details open>
          <summary>The agent removed or changed these expectations in the tests</summary>
          <ul>{dropped.map((line, index) => <li key={index}><code>{line}</code></li>)}</ul>
        </details>
      )}
      {cases.length > 0 && (
        <details>
          <summary>
            Cases that the agent considered: {cases.filter((item) => item.tested).length} of{" "}
            {cases.length} have a test
          </summary>
          <ul>
            {cases.map((item, index) => (
              <li key={index}>
                {item.case} ({KINDS[item.kind]}) — {item.tested ? "tested" : "not tested"}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}

function Review({ result }: { result: CodingResult }) {
  return (
    <>
      <p>{result.summary}</p>
      <p>
        Written by {result.model} in {result.rounds} {result.rounds === 1 ? "round" : "rounds"}.
        Review the changes: nothing was sent to GitHub.
      </p>
      <Coverage result={result} />
      {result.agent && <AgentActivity agent={result.agent} />}
      {result.missing_dependencies.length > 0 && (
        <p>
          This project was not fully tested or built: it needs{" "}
          {result.missing_dependencies.length} packages that the repository does not contain,
          and FORG installs nothing.
        </p>
      )}
      <h4>Changed files</h4>
      <ul>
        {result.files.map((file) => (
          <li key={file.path}><code>{file.path}</code> — {file.action}</li>
        ))}
      </ul>
      <h4 id="coding-diff">Changes</h4>
      <pre className="execution-output coding-diff" aria-labelledby="coding-diff" tabIndex={0}>
        {result.diff.replace(/\n$/, "").split("\n").map((line, index) => (
          <span key={index} className={lineStyle(line)}>{line}</span>
        ))}
      </pre>
      <h4>Checks</h4>
      {result.checks.map((check, index) => (
        <details key={index} open={!check.passed}>
          <summary>
            <code>{command(check)}</code>:{" "}
            {check.passed
              ? check.kind === "syntax" ? "no syntax errors" : "passed"
              : check.timed_out
                ? "stopped after its time limit"
                : `failed with exit code ${check.exit_code ?? "unknown"}`}
          </summary>
          <pre className="execution-output">
            {[check.stdout, check.stderr].filter(Boolean).join("\n") || "(no output)"}
          </pre>
          {check.output_truncated && <p>Only the end of the output is shown.</p>}
        </details>
      ))}
      {(result.side_effects.length > 0 || result.created_by_checks > 0) && (
        <p>
          While running, the checks altered {result.side_effects.length} other files and
          left {result.created_by_checks} new ones. They are not part of the changes.
          {result.side_effects.length > 0 && ` Altered: ${result.side_effects.join(", ")}`}
        </p>
      )}
    </>
  );
}

/** Approve, follow, stop, and review FORG's changes to the task's repository. */
export function CodingPanel({
  task,
  execution,
  available,
  locked,
  onExecution,
}: {
  task: ForgTask;
  execution: TaskExecution | null;
  available: boolean;
  /** Changing connected repositories is switched off on the server. */
  locked: boolean;
  onExecution: (execution: TaskExecution) => void;
}) {
  const [detail, setDetail] = useState<CodingDetail | null>(null);
  const [step, setStep] = useState<Step>({ name: "closed" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Kept after a failure: the answer may be lost although the execution was started.
  const key = useRef<{ digest: string; value: string } | null>(null);

  // Also while it runs and afterwards: the execution moves the task on from "planning".
  const planned = mayHavePlan(task.status) && Boolean(task.repository_id);
  const coding = execution?.kind === "coding" ? execution : null;
  const version = coding && [coding.id, coding.state, coding.sandbox_state].join();
  useEffect(() => {
    if (!planned && !version) return;
    const controller = new AbortController();
    getCoding(task.id, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setDetail(result);
      })
      .catch((problem: unknown) => {
        if (!controller.signal.aborted) setError(message(problem));
      });
    return () => controller.abort();
  }, [task.id, planned, version]);

  async function attempt(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (problem) {
      setError(message(problem));
    } finally {
      setBusy(false);
    }
  }

  const open = () =>
    attempt(async () => {
      const proposal = await getCodingProposal(task.id);
      const checks = proposal.checks.filter((check) => check.selected);
      setStep({
        name: "choose",
        proposal,
        choice: {
          files: proposal.files,
          allow_deletion: false,
          max_repairs: 2,
          check_syntax: true,
          checks,
        },
      });
    });

  const review = (proposal: CodingProposal, choice: CodingChoice) =>
    attempt(async () => {
      const approval = await submitCodingSpecification(task.id, choice);
      setStep({ name: "approve", proposal, choice, approval });
    });

  const approve = (digest: string) =>
    attempt(async () => {
      if (key.current?.digest !== digest) key.current = { digest, value: newKey() };
      const started = await approveCoding(task.id, digest, key.current.value);
      key.current = null;
      setStep({ name: "closed" });
      onExecution(started);
    });

  // A task whose planning failed or was cancelled has neither a plan nor a run.
  const planOnly = planned && task.status === "planning";
  if (!planOnly && !coding && !detail) return null;
  // After a run has ended, its owner may approve another one. A cancelled task is final.
  const mayStart = planned && mayRunAgain(task.status) && (planOnly || detail !== null);
  const anyActive = execution?.active ?? false;
  const active = coding?.active ? coding : null;
  // While a new one runs, the earlier result is not shown as if it were its result.
  const finished = !active && detail && !detail.execution.active ? detail : null;

  return (
    <section aria-label="Code changes">
      <h3>Code changes</h3>
      <p>
        FORG can carry out this plan in a temporary sandbox without network access. You
        approve each run first and review the changes afterwards.
      </p>
      {locked && (
        <p className="queued-explanation">
          Disabled for connected repositories while FORG is being tested. Your repository can
          be inspected, indexed, and planned, but FORG does not run or change its code.
        </p>
      )}
      {error && <p className="task-feedback failure" role="alert">{error}</p>}

      {active && (
        <>
          <p role="status" aria-label="Progress">
            {active.message ?? "Waiting to start."}
            {active.round > 0 && ` Finished round ${active.round} of at most ${active.max_rounds}.`}
          </p>
          {active.state !== "cancelling" && (
            <>
              <button
                type="button"
                className="cancel-task"
                disabled={busy}
                onClick={() =>
                  void attempt(async () => onExecution(await cancelExecution(task.id, active.id)))
                }
              >
                Stop and delete the sandbox
              </button>
              <p>Stopping also cancels the task. To try again, submit it as a new one.</p>
            </>
          )}
        </>
      )}

      {!anyActive && available && mayStart && step.name === "closed" && (
        <button type="button" className="plan-task" disabled={busy} onClick={() => void open()}>
          {busy ? "Preparing…" : finished ? "Prepare another run" : "Prepare code changes"}
        </button>
      )}
      {!anyActive && step.name === "choose" && (
        <Choose
          proposal={step.proposal}
          initial={step.choice}
          busy={busy}
          onReview={(choice) => void review(step.proposal, choice)}
          onClose={() => setStep({ name: "closed" })}
        />
      )}
      {!anyActive && step.name === "approve" && (
        <section aria-label="Approval">
          <Approved approval={step.approval} />
          <p>
            Approving starts one billable Fly.io Sprite, which is deleted afterwards. The
            approval is recorded with your account and is valid for this run only.
          </p>
          <div className="task-detail-actions">
            <button
              type="button"
              className="plan-task"
              disabled={busy}
              onClick={() => void approve(step.approval.digest)}
            >
              {busy ? "Starting…" : "Approve and run"}
            </button>
            <button
              type="button"
              className="cancel-task"
              disabled={busy}
              onClick={() =>
                setStep({ name: "choose", proposal: step.proposal, choice: step.choice })
              }
            >
              Back
            </button>
          </div>
        </section>
      )}

      {finished && step.name === "closed" && (
        <section aria-label="Review">
          <h4>
            {finished.execution.state === "succeeded"
              ? verdicts[finished.result?.verification ?? "none"]
              : finished.result
                ? "The approved checks did not pass"
                : finished.execution.state === "cancelled"
                  ? "The last run was stopped"
                  : "The last run failed"}
          </h4>
          {finished.execution.error_message && (
            <p className="task-feedback failure">{finished.execution.error_message}</p>
          )}
          {finished.result && <Review result={finished.result} />}
          {finished.approval && (
            <details>
              <summary>
                What was approved
                {finished.approval.approved_at &&
                  `, on ${new Date(finished.approval.approved_at).toLocaleString()}`}
              </summary>
              <Approved approval={finished.approval} />
              <p>Approved by account {finished.approval.approved_by_user_id}.</p>
            </details>
          )}
        </section>
      )}
    </section>
  );
}
