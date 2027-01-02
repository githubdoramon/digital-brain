"use client";
import { useEffect, useState } from "react";
import Link from "next/link";
import { Feedback } from "./Feedback";
import { TrialProgress, type TrialCounts, type ActivityFilter } from "./TrialProgress";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api, ApiRequestError } from "@/lib/api";
import s from "./page.module.css";

// Only retry reads. The view endpoint uses POST to keep filters out of URLs.
async function readTrial<T>(read: () => Promise<T>, current: () => boolean) {
  try {
    return await read();
  } catch (error) {
    if (
      !current() ||
      !(error instanceof ApiRequestError) ||
      ![500, 502, 503, 504].includes(error.status)
    ) throw error;
    await new Promise((resolve) => setTimeout(resolve, 3000));
    if (!current()) throw error;
    return read();
  }
}

type Trial = {
  trial_id: string;
  started_at: string;
  stopped_at?: string;
  proactive: boolean;
};
type Evidence = {
  title?: string;
  kind?: string;
  url?: string;
  page?: string;
  ref?: string;
  day?: string;
  state?: string;
  subject?: string;
  detail?: string;
  text?: string;
  citations?: { source_id: number; quote?: string }[];
};
type Subject = {
  ref: string;
  record: Evidence;
  note: { text?: string; basis?: Evidence[]; paused?: boolean };
  version: number;
  correction: string;
  review_at?: string;
  total: number;
};
type Work = {
  id: string;
  title: string;
  kind: string;
  status: string;
  subject: string;
  ref: string;
  links: string[];
  pinned: boolean;
  body: string;
  presentation?: {
    form?: string;
    purpose?: string;
    research?: string;
    channel?: string;
    last_run?: {
      outcome: string;
      checked: string;
      guard: string;
      found?: number;
      pages?: number;
    };
    summary?: string;
    recipients?: string[];
  };
  checklist?: "pending" | "available" | "failed" | "declined";
  basis: Evidence[];
  updated_at: string;
  search_at?: string;
  version: number;
};
type Step = {
  feedback_version: string;
  id: number;
  trigger_kind: string;
  subject?: string;
  ref?: string;
  attempts: number;
  finished_at?: string;
  created_at: string;
  replay?: number;
  hint?: Record<string, unknown>;
  incoming?: { title: string; passages: string[]; ref: string };
  result?: {
    title?: string;
    text?: string;
    reason?: string;
    error?: string;
    writer_form?: string;
    outcome?: string;
    guard?: string;
    query?: string;
    purpose?: string;
    research?: string;
    found?: number;
    pages?: number;
    attempt_history?: { form?: string; outcome: string }[];
    investigation_counts?: { subjects: number; sources: number; partial: boolean };
    decline_reason?: string;
    reviewer?: {
      explanation?: string;
      actor: string;
      audience: string;
      voice: string;
      contribution: string;
      outcome: string;
    };
    excluded?: boolean;
    basis?: Evidence[];
    stories?: Evidence[];
    subjects?: number;
    changed?: number;
    route?: string;
    actions?: { title: string; purpose: string }[];
  };
};
type Feed = {
  captured?: string;
  subjects: Subject[];
  linked_subjects: Record<string, Evidence & { worknote?: string }>;
  work: Work[];
  history: Step[];
  more: boolean;
  working: boolean;
  counts: TrialCounts;
};
type Params = {
  activity?: ActivityFilter;
  before?: number;
  ref?: string;
  offset?: number;
  search?: string;
};
const tabs = [
  "Prepared",
  "Decisions",
  "Task proposals",
  "Following",
  "Research",
  "Activity",
  "Archive",
] as const;
type Tab = (typeof tabs)[number];
const date = (v?: string) =>
  v
    ? new Date(v).toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      })
    : "";
const endpoint = "/proactive";
function Proof({ items }: { items?: Evidence[] }) {
  if (!items?.length) return null;
  return (
    <details>
      <summary>Evidence ({items.length})</summary>
      {items.map((e, i) => (
        <blockquote key={i}>
          <strong>{e.title || e.kind}</strong> {e.day || ""} {e.state || ""}
          {e.url && /^https?:\/\//.test(e.url) && (
            <a href={e.url} target="_blank" rel="noreferrer">
              {" "}
              Open source ↗
            </a>
          )}
          <div>{e.text || e.detail}</div>
          {e.page && <details><summary>Page excerpt</summary><p>{e.page}</p></details>}
          {e.citations?.map((c, j) => (
            <p key={j}>
              {c.quote} <small>Source {c.source_id}</small>
            </p>
          ))}
          <small>{e.subject || e.ref}</small>
        </blockquote>
      ))}
    </details>
  );
}
type Send = (action: string, data?: Record<string, unknown>) => void;
function Artifact({
  trial,
  w,
  linked = {},
  send,
  inspect,
}: {
  trial: string;
  w: Work;
  linked: Feed["linked_subjects"];
  send: Send;
  inspect: (ref: string, activity?: ActivityFilter) => void;
}) {
  const [edit, setEdit] = useState(false);
  const [text, setText] = useState(w.body);
  const search = ["monitor", "research"].includes(w.kind);
  const { form, summary, recipients, last_run: run, purpose, research } = w.presentation || {};
  const labels: Record<string, string> = {
    message: "draft", checklist: "checklist", brief: "brief", prompt: "prompt",
    decision: "options and recommendation", task: "task proposal", task_update: "task update",
  };
  const label = labels[form || ""] || "details";
  const active = !["dismissed", "retired"].includes(w.status);
  const status = search
    ? ({ approved: w.kind === "monitor" ? "Monitoring" : "Queued", proposed: "Paused",
         searched: "Checked", blocked: "Skipped" } as Record<string, string>)[w.status] || w.status
    : w.status;
  function act(action: string) {
    send(action, {
      work: w.id,
      version: w.version,
      ...(["redirect", "edit"].includes(action) ? { text } : {}),
    });
  }
  return (
    <article className={s.work}>
      <div className={s.line}>
        <button className={s.link} onClick={() => inspect(w.ref)}>
          {w.subject} ↗
        </button>
        <small>{date(w.updated_at)}</small>
      </div>
      <h2>{w.title}</h2>
      <div className={s.tag}>
        {w.kind === "prepare" || w.kind === "task"
          ? label === "details"
            ? "Suggestion"
            : label
          : w.kind}{" "}
        · {status}
        {w.pinned ? " · Pinned" : ""}
      </div>
      {!edit && summary && <p>{summary}</p>}
      {!edit && !!recipients?.length && (
        <small>To {recipients.join(", ")}</small>
      )}
      {research && <details><summary>Research goal</summary><p>{research}</p></details>}
      {search && purpose && <p>{purpose}</p>}
      {edit ? (
        <>
          <textarea
            aria-label={search ? "Public query" : "Draft"}
            value={text}
            maxLength={search ? 180 : 12000}
            rows={search ? 2 : 12}
            onChange={(e) => setText(e.target.value)}
          />
          {search && (
            <p>
              Use public terms only.{" "}
              {w.kind === "monitor"
                ? "Brain checks it every 12 hours until you stop it."
                : "Brain searches once."}
            </p>
          )}
          <div className={s.line}>
            <button
              className={s.primary}
              disabled={!text.trim()}
              onClick={() => act(search ? "redirect" : "edit")}
            >
              {search
                ? w.kind === "monitor"
                  ? "Save and monitor"
                  : "Run search"
                : "Save & pin"}
            </button>
            {edit && <button onClick={() => setEdit(false)}>Cancel</button>}
          </div>
        </>
      ) : search ? (
        <>
          <p><b>{w.presentation?.channel === "news" ? "News query" : "Web query"}</b> · {w.body}</p>
          {run && <p>{date(run.checked)} · {researchResult(run)}</p>}
          <div className={s.buttons}>
            {active && <button onClick={() => setEdit(true)}>
              {w.status === "approved" ? "Change search" : "Review search"}
            </button>}
            <button onClick={() => inspect(w.ref, "research")}>See research activity</button>
          </div>
        </>
      ) : w.body !== summary ? (
        <details>
          <summary>View {label}</summary>
          <div className={s.prose}>
            <ReactMarkdown
              remarkPlugins={[remarkGfm]}
              components={{
                img: () => null,
                a: ({ href, children }) => (
                  <a href={href} target="_blank" rel="noreferrer">
                    {children}
                  </a>
                ),
              }}
            >
              {w.body}
            </ReactMarkdown>
          </div>
        </details>
      ) : null}
      {w.checklist === "pending" && <p role="status">Preparing checklist…</p>}
      {w.checklist === "failed" && (
        <p>Checklist failed. Use Retry failures to try again.</p>
      )}
      {w.checklist === "declined" && (
        <p>Checklist skipped. See the latest review in Activity.</p>
      )}
      {w.search_at && <p>Next check {date(w.search_at)}</p>}
      <Proof items={w.basis} />
      {w.links.length > 1 && (
        <details>
          <summary>Linked subjects ({w.links.length})</summary>
          <ul className={s.subjects}>
            {w.links.map((ref) => {
              const subject = linked[ref];
              if (!subject) {
                return <li key={ref}>Subject unavailable</li>;
              }
              const { kind, title, state, day, worknote } = subject;
              const detail = subject.detail || w.basis.find((e) => e.ref === ref)?.text;
              return (
                <li key={ref}>
                  <small>{[kind, state, day].filter(Boolean).join(" · ")}</small>
                  {title && <strong>{title}</strong>}
                  {detail && detail !== title && <p>{detail}</p>}
                  {worknote && worknote !== title && worknote !== detail && (
                    <p><b>Current note</b> · {worknote}</p>
                  )}
                  <button
                    className={s.link}
                    aria-label={title ? `See activity for ${title}` : undefined}
                    onClick={() => inspect(ref)}
                  >
                    See activity ↗
                  </button>
                </li>
              );
            })}
          </ul>
        </details>
      )}
      <div className={s.buttons}>
        {!search && !edit && (
          <>
            {w.checklist === "available" && (
              <button className={s.primary} onClick={() => act("checklist")}>
                Create checklist
              </button>
            )}
            <button onClick={() => navigator.clipboard.writeText(w.body)}>
              {form === "message" ? "Copy draft" : "Copy"}
            </button>
            <button onClick={() => setEdit(true)}>Edit</button>
            <button onClick={() => act("pin")}>
              {w.pinned ? "Unpin" : "Pin"}
            </button>
            {w.status === "ready" && (
              <button onClick={() => act("useful")}>Useful</button>
            )}
          </>
        )}
        {!["dismissed", "retired"].includes(w.status) && (
          <button onClick={() => act("dismissed")}>
            {w.status === "approved" ? w.kind === "monitor" ? "Stop monitoring" : "Stop search" : "Dismiss"}
          </button>
        )}
      </div>
      <Feedback trial={trial} kind="work" target={w.id} version={w.version} />
    </article>
  );
}
function Following({
  trial,
  x,
  send,
  inspect,
}: {
  trial: string;
  x: Subject;
  send: Send;
  inspect: (ref: string) => void;
}) {
  const [text, setText] = useState(x.correction);
  const act = (action: string) =>
    send(action, { ref: x.ref, version: x.version, text });
  return (
    <article>
      <div className={s.line}>
        <span className={s.tag}>
          {x.record.kind} · {x.note.paused ? "Paused" : x.record.state}
        </span>
        <small>{x.record.day}</small>
      </div>
      <h2>{x.record.title}</h2>
      <p>{x.note.text || x.record.detail}</p>
      {x.correction && (
        <blockquote>Your correction · {x.correction}</blockquote>
      )}
      {x.review_at && <small>Next review {date(x.review_at)}</small>}
      <Proof items={x.note.basis || [x.record]} />
      {x.record.kind !== "proposal" && (
        <>
          {" "}
          <details>
            <summary>Correct Brain’s understanding</summary>
            <textarea
              rows={3}
              maxLength={2000}
              aria-label="Correction"
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
            <button onClick={() => act("correct")}>Save & reassess</button>
          </details>
          <div className={s.buttons}>
            <button onClick={() => inspect(x.ref)}>See activity</button>
            <button onClick={() => act("check")}>
              {x.note.paused ? "Resume" : "Review now"}
            </button>
            {!x.note.paused && (
              <button onClick={() => act("pause")}>Pause</button>
            )}
          </div>
        </>
      )}
      <Feedback trial={trial} kind="subject" target={x.ref} version={x.version} />
    </article>
  );
}
function researchResult(run: { outcome?: string; guard?: string; pages?: number; found?: number }) {
  if (run.outcome === "budget") return "Waiting for tomorrow’s search allowance";
  if (run.outcome === "blocked") {
    const reasons: Record<string, string> = {
      private: "The query could reveal private information",
      unsupported_location: "No confirmed location for this search",
      already_answered: "Existing evidence covers this question",
      inactive_dependency: "This dependency is no longer active",
      irrelevant: "No clear connection to your work",
    };
    return reasons[run.guard || ""] || "Couldn’t verify a public search was useful and safe";
  }
  return (run.outcome === "cached" ? "Reused recent results · " : "") +
    (run.found ? run.found + " new results · " + (run.pages || 0) + " page excerpts" : "No new results");
}
function StepCard({ trial, x, send }: { trial: string; x: Step; send: Send }) {
  const r = x.result;
  return (
    <article>
      <div className={s.line}>
        <span className={s.tag}>
          {x.trigger_kind}
          {x.replay ? " · Replay" : ""} · #{x.id}
        </span>
        <small>{date(x.finished_at || x.created_at)}</small>
      </div>
      <h2>{x.subject || r?.title || "Review of current priorities"}</h2>
      {x.incoming && (
        <blockquote>
          {x.incoming.title} · {x.incoming.ref}
          <p>{x.incoming.passages.join(" ")}</p>
        </blockquote>
      )}
      {r?.error && (
        <p role="alert">
          {r.error} · {x.attempts} attempts {x.finished_at ? "" : "· Retrying"}
        </p>
      )}
      {r?.subjects !== undefined && (
        <p>
          {r.subjects} subjects · {r.changed} new or changed
        </p>
      )}
      {r?.reason && <p>{r.reason}</p>}
      {r?.purpose && <p>{r.purpose}</p>}
      {r?.query && <p><b>Query</b> · {r.query}<br />{researchResult(r)}</p>}
      {r?.research && <p><b>Research goal</b> · {r.research}</p>}
      {r?.investigation_counts && <p>
        Additional context · {r.investigation_counts.subjects} subjects · {r.investigation_counts.sources} sources
        {r.investigation_counts.partial && " · Some sources unavailable"}
      </p>}
      {r?.attempt_history && <p>
        Preparation · {r.attempt_history.map(a => a.outcome.replaceAll("_", " ")).join(" → ")}
      </p>}
      {r?.reviewer?.explanation && <p>{r.reviewer.explanation}</p>}
      {r?.writer_form && (
        <p>
          Writer · {r.writer_form.replaceAll("_", " ")}
          {r.decline_reason && " · " + r.decline_reason.replaceAll("_", " ")}
          {r.reviewer && (
            <>
              <br />
              Reviewer · {r.reviewer.outcome.replaceAll("_", " ")} · {r.reviewer.contribution.replaceAll("_", " ")}
              <br />
              Action by {r.reviewer.actor} · Audience {r.reviewer.audience} · Voice {r.reviewer.voice}
            </>
          )}
        </p>
      )}
      {r?.actions?.map((a, i) => (
        <p key={i}>
          <strong>{a.title}</strong> · {a.purpose}
        </p>
      ))}
      <Proof items={r?.basis || r?.stories} />
      <details>
        <summary>Review details</summary>
        <pre>{JSON.stringify({ hint: x.hint, ...r }, null, 2)}</pre>
      </details>
      {x.incoming &&
        x.ref &&
        !x.ref.startsWith("source:") &&
        x.finished_at &&
        (r?.excluded ? (
          <p>Excluded for this subject</p>
        ) : (
          <button
            onClick={() => {
              if (
                confirm(
                  "Exclude this source revision for this subject and retire its unpinned work?",
                )
              )
                send("exclude", { job: x.id });
            }}
          >
            Wrong subject
          </button>
        ))}
      {x.finished_at && x.ref && !r?.excluded && (
        <button onClick={() => send("replay", { job: x.id })}>
          Replay with current context
        </button>
      )}
      {x.finished_at && <Feedback trial={trial} kind="activity" target={String(x.id)} version={x.feedback_version} />}
    </article>
  );
}
export default function Page() {
  const [trials, setTrials] = useState<Trial[]>([]);
  const [id, setId] = useState("");
  const [feed, setFeed] = useState<Feed>();
  const [params, setParams] = useState<Params>({});
  const [tab, setTab] = useState<Tab>("Prepared");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [rev, refresh] = useState(0);
  const [query, setQuery] = useState("");

  const trial = trials.find((x) => x.trial_id === id);
  const active = trials.some((x) => !x.stopped_at);
  const stopped = !!trial?.stopped_at;
  function select(v: string) {
    setId(v);
    setFeed(undefined);
    setParams({});
    setQuery("");
    setError("");
    setLoadError("");
  }
  useEffect(() => {
    let live = true;
    readTrial(() => api.get<{ trials: Trial[] }>(endpoint), () => live)
      .then((r) => {
        if (live) {
          setTrials(r.trials);
          setId((old) =>
            r.trials.some((x) => x.trial_id === old)
              ? old
              : r.trials[0]?.trial_id || "",
          );
          setLoaded(true);
        }
      })
      .catch(() => {
        if (live) setError("Couldn’t load trials.");
      });
    return () => {
      live = false;
    };
  }, [rev]);
  useEffect(() => {
    if (!trial?.proactive) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const data = await readTrial(
          () => api.post<Feed>(endpoint + "/" + id + "/view", params),
          () => live,
        );
        if (live) {
          setFeed(data);
          setLoadError("");
        }
      } catch (e) {
        if (live) {
          setFeed(undefined);
          setLoadError(e instanceof Error ? e.message : "Couldn’t refresh.");
        }
      } finally {
        if (!stopped && live) timer = setTimeout(load, 15000);
      }
    }
    load();
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [id, trial?.proactive, params, stopped, rev]);
  async function send(action: string, data: Record<string, unknown> = {}) {
    setBusy(true);
    setError("");
    try {
      if (action === "start") {
        const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
        const r = await api.post<{ trial_id: string }>(
          endpoint + "?timezone=" + encodeURIComponent(zone),
          {},
        );
        select(r.trial_id);
        setTab("Prepared");
      } else {
        await api.post(endpoint + "/" + id, { action, ...data });
        if (action === "delete") select("");
      }
      refresh((x) => x + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn’t save changes.");
    } finally {
      setBusy(false);
    }
  }
  function open(next: Tab) {
    setTab(next);
    setParams({});
    setQuery("");
  }
  const inspect = (ref: string, activity: ActivityFilter = "all") => {
    setTab("Activity");
    setParams({ ref, activity });
    setQuery("");
  };
  const inspectReviews = (activity: ActivityFilter) => {
    setTab("Activity");
    setParams({ activity });
    setQuery("");
  };
  const list = (tab: Tab) =>
    feed?.work.filter((w) =>
      ["dismissed", "useful", "retired"].includes(w.status)
        ? tab === "Archive"
        : w.kind === "task" ? tab === "Task proposals"
        : w.kind === "decision"
          ? tab === "Decisions"
          : ["monitor", "research"].includes(w.kind)
            ? tab === "Research"
            : tab === "Prepared",
    ) || [];
  const c = feed?.counts;
  return (
    <main className={s.page}>
      <header>
        <div className={s.line}>
          <span className={s.tag}>Private trial</span>
          <Link className={s.link} href="/proactive/feedback">Review feedback ↗</Link>
        </div>
        <h1>Proactive Brain</h1>
        <p>
          See what Brain follows, what it prepares and where it needs your
          judgment.
        </p>
        <div className={s.line}>
          {!!trials.length && (
            <select
              aria-label="Trial"
              value={id}
              onChange={(e) => select(e.target.value)}
            >
              {trials.map((t) => (
                <option key={t.trial_id} value={t.trial_id}>
                  {date(t.started_at)} ·{" "}
                  {t.stopped_at
                    ? "Stopped"
                    : t.proactive
                      ? "Following"
                      : "Project briefs"}
                </option>
              ))}
            </select>
          )}
          {loaded && !active && (
            <button
              disabled={busy}
              className={s.primary}
              onClick={() => send("start")}
            >
              Start trial
            </button>
          )}
          {trial && !stopped && (
            <>
              <button
                disabled={busy}
                onClick={() => {
                  if (
                    confirm(
                      "Stop background reviews and searches for this trial?",
                    )
                  )
                    send("stop");
                }}
              >
                Stop trial
              </button>
              {trial.proactive && (
                <button disabled={busy} onClick={() => send("refresh")}>
                  Refresh subjects
                </button>
              )}
            </>
          )}
          {stopped && (
            <button
              disabled={busy}
              onClick={() => {
                if (confirm("Delete this trial, its private work and linked feedback, including saved evaluation cases?"))
                  send("delete");
              }}
            >
              Delete trial
            </button>
          )}
        </div>
      </header>
      {(error || loadError) && (
        <p role="alert">
          {error || loadError}{" "}
          <button
            onClick={() => {
              setError("");
              setLoadError("");
              refresh((x) => x + 1);
            }}
          >
            Reload
          </button>
        </p>
      )}
      {!loaded && !error && <p>Loading trials…</p>}
      {loaded && !trial && (
        <article>
          <h2>Start with what matters now</h2>
          <p>
            Brain will review your current projects, tasks, calendar and
            knowledge. It keeps working when you close this page. Drafts and
            changes stay here. Brain researches public information and monitors relevant updates automatically.
          </p>
        </article>
      )}
      {trial && !trial.proactive && (
        <p>Stop your project brief trial to start following all subjects.</p>
      )}
      {feed && c && (
        <>
          <section className={s.status}>
            <div className={s.line}>
              <strong>
                {stopped
                  ? "Stopped"
                  : !feed.captured
                    ? "Discovering subjects…"
                    : feed.working
                      ? "Reviewing"
                      : "Following"}
              </strong>
              <small>
                {feed.captured && "Subjects checked " + date(feed.captured)}
              </small>
            </div>
            <div className={s.metrics}>
              {[
                [c.pending, "Due"],
                [c.inbox, "Arrivals"],
                [c.quick, "Quick reviews"],
                [c.smart, "Smart reviews"],
                [c.retrying, "Retrying"],
                [c.failed + (c.inbox_failed || 0), "Failed"],
              ].map(([n, k]) => (
                <div key={k}>
                  <b>{n}</b>
                  {k}
                </div>
              ))}
            </div>
            {c.withheld > 0 && (
              <small>
                {c.withheld === 1 ? "1 suggestion is" : `${c.withheld} suggestions are`}{" "}
                hidden because some supporting evidence is unavailable.
              </small>
            )}
            {!stopped && (c.failed > 0 || c.inbox_failed > 0) && (
              <button disabled={busy} onClick={() => send("retry")}>
                Retry failures
              </button>
            )}
            {c.backlog && <TrialProgress counts={c} inspect={inspectReviews} />}
          </section>
          <nav>
            {tabs.map((name) => (
              <button
                key={name}
                aria-current={tab === name ? "page" : undefined}
                onClick={() => open(name)}
              >
                {name} {list(name).length || ""}
              </button>
            ))}
          </nav>
          <fieldset disabled={busy || stopped}>
            {tab === "Following" ? (
              <>
                <form
                  className={s.line}
                  onSubmit={(e) => {
                    e.preventDefault();
                    setParams({ search: query });
                  }}
                >
                  <input
                    type="search"
                    maxLength={200}
                    placeholder="Find a subject"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                  />
                  <button>Search</button>
                </form>
                {feed.subjects.map((x) => (
                  <Following
                    trial={id}
                    key={x.ref + x.version}
                    x={x}
                    send={send}
                    inspect={inspect}
                  />
                ))}
                {!feed.subjects.length && <p>No subjects to show yet.</p>}
              </>
            ) : tab === "Activity" ? (
              <>
                <div className={s.line}>
                  <label>
                    Show{" "}
                    <select
                      value={params.activity || "all"}
                      onChange={(e) => setParams({ ref: params.ref, activity: e.target.value as ActivityFilter })}
                    >
                      <option value="all">All reviews</option>
                      <option value="issues">Failures and retries</option>
                      <option value="writing">Preparation reviews</option>
                      <option value="research">Searches and findings</option>
                    </select>
                  </label>
                {params.ref && (
                  <button onClick={() => inspectReviews(params.activity || "all")}>
                    Show all subjects
                  </button>
                )}
                </div>
                {feed.history.map((x) => (
                  <StepCard trial={id} key={x.id+x.feedback_version} x={x} send={send} />
                ))}
                {!feed.history.length && <p>No reviews here yet.</p>}
              </>
            ) : (
              <>
                {list(tab).map((w) => (
                  <Artifact
                    trial={id}
                    key={w.id + w.version}
                    w={w}
                    linked={feed.linked_subjects}
                    send={send}
                    inspect={inspect}
                  />
                ))}
                {!list(tab).length && (
                  <article>
                    <h2>
                      {
                        {
                          Prepared: "No work ready yet",
                          Decisions: "Nothing needs your decision",
                          "Task proposals": "No task changes suggested",
                          Research: "No research yet",
                          Archive: "No archived work",
                        }[tab]
                      }
                    </h2>
                    <p>
                      {tab === "Research"
                        ? "When public information could help, Brain will search and check for updates here."
                        : "Open Activity to see what Brain considered and why."}
                    </p>
                  </article>
                )}
              </>
            )}
          </fieldset>
          <div className={s.buttons}>
            {tab === "Following" && (
              <>
                <span>{feed.subjects[0]?.total || 0} subjects</span>
                {!!params.offset && (
                  <button
                    onClick={() =>
                      setParams({
                        ...params,
                        offset: (params.offset || 0) - 40,
                      })
                    }
                  >
                    Previous
                  </button>
                )}
                {(params.offset || 0) + 40 < feed.subjects[0]?.total && (
                  <button
                    onClick={() =>
                      setParams({
                        ...params,
                        offset: (params.offset || 0) + 40,
                      })
                    }
                  >
                    Next
                  </button>
                )}
              </>
            )}
            {tab === "Activity" && (
              <>
                {params.before && (
                  <button onClick={() => setParams({ ref: params.ref, activity: params.activity })}>
                    Latest
                  </button>
                )}
                {feed.more && (
                  <button
                    onClick={() =>
                      setParams({ ...params, before: feed.history.at(-1)?.id })
                    }
                  >
                    Older reviews
                  </button>
                )}
              </>
            )}
          </div>
        </>
      )}
    </main>
  );
}
