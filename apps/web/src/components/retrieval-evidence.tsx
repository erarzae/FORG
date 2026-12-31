import type { PlanningContext, RetrievalStatus } from "@/lib/api/client";

export const retrievalLabels: Record<RetrievalStatus, string> = {
  successful: "Evidence found",
  no_results: "No matching evidence",
  unavailable: "Retrieval failed",
  disabled: "Retrieval off",
};

const retrievalStyles: Record<RetrievalStatus, string> = {
  successful: "status-completed",
  no_results: "status-queued",
  unavailable: "status-failed",
  disabled: "status-cancelled",
};

function explanation(status: RetrievalStatus, context: PlanningContext | null): string {
  switch (status) {
    case "successful":
      if (!context) return "Evidence was found, but its details were not recorded for this plan.";
      return context.sources.length === 1
        ? "Pinecone found 1 excerpt that matches the repository. It was given to the planner."
        : `Pinecone found ${context.sources.length} excerpts that match the repository. They were given to the planner.`;
    case "no_results":
      return "Pinecone was searched but found nothing usable, so it did not contribute to this plan.";
    case "unavailable":
      return "Pinecone could not be searched, so it did not contribute to this plan.";
    case "disabled":
      return "Pinecone is turned off, so it did not contribute to this plan.";
  }
}

function suppliedContext(context: PlanningContext): string {
  const supplied = [
    context.sources.length > 0 && "Pinecone excerpts",
    context.inspection_supplied && "repository inspection",
    context.caller_context_supplied && "context sent with the request",
  ].filter(Boolean);
  return supplied.length > 0
    ? supplied.join(" + ")
    : "none; this plan is based only on the task description";
}

/** What Pinecone contributed to a saved plan, as recorded when it was made. */
export function RetrievalEvidence({
  status,
  context,
}: {
  status: RetrievalStatus | null;
  context: PlanningContext | null;
}) {
  return (
    <section className="retrieval-evidence" aria-label="Retrieval evidence">
      <div className="repository-index-heading">
        <h3>Pinecone retrieval</h3>
        <span className={`task-status ${status ? retrievalStyles[status] : "status-queued"}`}>
          <i />
          {status ? retrievalLabels[status] : "Not recorded"}
        </span>
      </div>
      <p>
        {status
          ? explanation(status, context)
          : "This plan was made before retrieval was recorded."}
      </p>
      {context?.retrieval_message && (
        <p className="retrieval-reason"><strong>Reason:</strong> {context.retrieval_message}</p>
      )}
      {context && context.sources.length > 0 && (
        <ul className="evidence-list">
          {context.sources.map((source) => (
            <li key={`${source.namespace}:${source.source_path}:${source.start_line}-${source.end_line}`}>
              <code>{source.source_path}</code>
              <small>
                Lines {source.start_line}–{source.end_line} · {source.namespace}
                {source.score !== null && ` · score ${source.score.toFixed(3)}`}
              </small>
            </li>
          ))}
        </ul>
      )}
      {context && (
        <p><strong>Repository context given to the planner:</strong> {suppliedContext(context)}</p>
      )}
    </section>
  );
}
