import s from "./page.module.css";

export type ActivityFilter = "all" | "issues" | "writing" | "research";
export type TrialCounts = {
  pending: number;
  oldest_seconds: number | null;
  inbox: number;
  inbox_failed: number;
  failed: number;
  retrying: number;
  withheld: number;
  quick: number;
  smart: number;
  created_hour: number;
  finished_hour: number;
  writing_pending: number;
  searches: number;
  cached: number;
  blocked: number;
  deferred: number;
  backlog: {
    trigger_kind: string;
    kind: string | null;
    due: number;
    retries: number;
    oldest_seconds: number;
  }[];
  issues: {
    trigger_kind: string;
    stage: string | null;
    error: string;
    retrying: boolean;
    n: number;
  }[];
  writing: Record<string, number>;
};

const stages: Record<string, string> = {
  initial: "First review",
  arrival: "New information",
  inbox: "Incoming information",
  clock: "Scheduled check",
  change: "Subject update",
  discovery: "Review findings",
  investigation: "Review private sources",
  manual: "Requested review",
  correction: "Correction",
  write: "Preparation",
  search: "Search",
  refresh: "Subject refresh",
};

const outcomes: Record<string, string> = {
  wrong_audience_or_voice: "Audience or voice mismatch",
  wrong_audience: "Wrong audience",
  wrong_voice: "Wrong voice",
  wrong_actor: "Someone else’s action or unclear owner",
  restatement: "Repeated the evidence",
  writer_declined: "Writer found no useful next step",
  unclear_benefit: "Unclear benefit",
  no_trigger: "No new reason to act",
  already_handled: "Already handled",
  duplicate_or_protected: "Duplicate or protected work",
  duplicate_or_wrong_target: "Duplicate or mismatched update",
  superseded: "Evidence changed",
  skipped: "No longer eligible",
  missing_deliverable: "No usable work produced",
  missing_research_basis: "Missing source or connection to your work",
  wrong_task_target: "Task or owner mismatch",
};

function age(seconds: number) {
  const minutes = Math.floor(seconds / 60);
  if (!minutes) return "under a minute";
  if (minutes < 60) return minutes + " min";
  return Math.floor(minutes / 60) + " h " + (minutes % 60) + " min";
}

export function TrialProgress({
  counts: c,
  inspect,
}: {
  counts: TrialCounts;
  inspect: (filter: ActivityFilter) => void;
}) {
  const written = Object.values(c.writing).reduce((a, b) => a + b, 0);
  const saved = c.writing.saved || 0;
  const failed = c.writing.failed || 0;
  return (
    <div className={s.progress}>
      <details>
        <summary>
          Queue · {c.pending ? "oldest " + age(c.oldest_seconds || 0) : "nothing due"}
        </summary>
        <p>Last hour · {c.created_hour} jobs added · {c.finished_hour} finished</p>
        {c.backlog.map((group) => (
          <div className={s.line} key={group.trigger_kind + "/" + group.kind}>
            <span>
              {stages[group.trigger_kind] || group.trigger_kind}
              {group.kind && " · " + group.kind}
            </span>
            <span>
              <strong>{group.due}</strong>
              {group.retries > 0 && " including " + group.retries + " retrying"}
              {" · oldest " + age(group.oldest_seconds)}
            </span>
          </div>
        ))}
        <small>
          Arrivals wait for routing. One arrival can create several reviews.
          Due includes retries ready to run. Quick and smart count completed reviews.
        </small>
      </details>
      {c.issues.length > 0 && (
        <details>
          <summary>Failures and retries · {c.failed + c.inbox_failed} failed · {c.retrying} retrying</summary>
          {c.issues.map((issue) => (
            <p key={JSON.stringify(issue)}>
              <strong>{issue.n} {issue.retrying ? "retrying" : "failed"}</strong>
              {" · " + (stages[issue.trigger_kind] || issue.trigger_kind)}
              {issue.stage && issue.stage !== issue.trigger_kind && " · " + issue.stage}
              {" · " + issue.error}
            </p>
          ))}
          {!!(c.failed + c.retrying) && (
            <button onClick={() => inspect("issues")}>See affected reviews</button>
          )}
        </details>
      )}
      <details>
        <summary>Preparation · {saved} saved · {written - saved - failed} skipped · {failed} failed · {c.writing_pending} pending</summary>
        <p>Across this trial, including decisions and updates to existing cards. Research is tracked separately.</p>
        {Object.entries(c.writing)
          .sort((a, b) => b[1] - a[1])
          .map(([reason, count]) => (
            <div className={s.line} key={reason}>
              <span>{outcomes[reason] || reason.replaceAll("_", " ")}</span>
              <strong>{count}</strong>
            </div>
          ))}
        {written > 0 && (
          <button onClick={() => inspect("writing")}>See preparation reviews</button>
        )}
      </details>
      <details>
        <summary>Research · {c.searches} searches · {c.cached} reused</summary>
        <p>{c.blocked} skipped after review · {c.deferred} postponed by the daily allowance</p>
        <button onClick={() => inspect("research")}>See searches and findings</button>
      </details>
    </div>
  );
}
