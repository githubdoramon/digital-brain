"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { feedbackFile } from "./export";
import { Feedback, reasons } from "../Feedback";
import p from "../page.module.css";
import s from "./feedback.module.css";

type Summary = {
  id: number;
  kind: string;
  title: string;
  created_at: string;
  action: string;
  reason: string;
  states?: string[];
  selected?: boolean;
  comment?: string;
};
type Page = { items: Summary[]; next: number | null };
type Call = {
  position: number;
  state: string;
  failure?: string;
  attempts: number;
  reference: {
    stage: string;
    model: string;
    endpoint: string;
    schema?: string;
    sent: string;
  };
};
type Review = {
  note: string;
  expected: string;
  verdict: string;
  position: number | null;
  selected: boolean;
};
type RecordData = Summary & {
  revision: number;
  note: string;
  expected: string;
  original: Record<string, unknown>;
  changes: Record<string, unknown>;
  review?: Review;
  calls: Call[];
};
type Exchange = { request: unknown; response: unknown; gateway: unknown };
const labels: Record<string, string> = {
  missed_work: "Missed work",
  missed_task: "Missed task",
  missed_event: "Missed event",
  visit: "Location event",
  event: "Event",
  task: "Task",
  task_change: "Task update",
  work: "Prepared work",
  subject: "Following",
  activity: "Activity",
};
const signals: Record<string, string> = {
  useful: "Marked useful",
  dismissed: "Dismissed",
  accepted: "Accepted",
  ignored: "Place ignored",
  edit: "Edited",
  approve: "Search approved",
  redirect: "Search changed",
  checklist: "Checklist requested",
  correct: "Corrected",
  exclude: "Excluded",
  pin: "Pin changed",
  feedback: "Feedback",
};
const stamp = (time: string) =>
  new Date(time).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
function captureIssue(reason: string) {
  switch (reason) {
    case "configuration":
    case "same_credentials":
    case "trace_http_401":
    case "trace_http_403":
    case "http_401":
      return "Brain couldn’t access the saved calls. Check the connection before retrying.";
    case "call_listed_but_denied":
      return "Brain found this call but couldn’t open it.";
    case "trace_empty":
      return "No saved calls were visible for this review.";
    case "trace_ambiguous":
      return "Brain couldn’t tell which call belonged to this review.";
    case "http_403":
      return "Brain couldn’t access this call. Retry to check for it again.";
    default:
      return "Brain couldn’t verify the complete exchange.";
  }
}
function describe(states: string[] = []) {
  if (!states.length) return "No linked calls";
  const n = states.filter((x) => x === "captured").length;
  return (
    n +
    " of " +
    states.length +
    " calls saved" +
    (states.includes("pending")
      ? " · Collecting…"
      : n < states.length
        ? " · Incomplete"
        : "")
  );
}
function dump(data: unknown) {
  return <pre className={s.data}>{JSON.stringify(data, null, 2)}</pre>;
}
function Preview({ item }: { item: RecordData }) {
  const before = item.original;
  const nested = (before.payload ||
    before.result ||
    before.record ||
    {}) as Record<string, unknown>;
  const text =
    before.body ||
    before.suggested_summary ||
    nested.statement ||
    nested.reason ||
    nested.detail;
  const after = item.changes.body || item.changes.correction;
  return (
    <>
      {typeof text === "string" && text !== item.title && (
        <blockquote>{text}</blockquote>
      )}
      {typeof after === "string" && (
        <>
          <strong>Your version</strong>
          <p>{after}</p>
        </>
      )}
      {item.note && <p>{item.note}</p>}
      {item.expected && (
        <p>
          <strong>Your suggestion</strong>
          <br />
          {item.expected}
        </p>
      )}
      {!!Object.keys(before).length && (
        <details>
          <summary>Original suggestion and evidence</summary>
          {dump(before)}
        </details>
      )}
      {!!Object.keys(item.changes).length && (
        <details>
          <summary>Saved changes</summary>
          {dump(item.changes)}
        </details>
      )}
    </>
  );
}

function saveFile(file: Blob, name: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(file);
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function ExportFeedback({ view, source }: { view: string; source: string }) {
  const [exchanges, setExchanges] = useState(false);
  const [progress, setProgress] = useState<number>();
  const [status, setStatus] = useState("");
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);

  async function download() {
    const warning = exchanges
      ? "This file includes saved model requests and answers. It may contain private messages and unrelated records. Download all matching feedback?"
      : "This file includes suggestions, edits and your notes, which may contain private text. Download all matching feedback?";
    if (!confirm(warning)) return;
    const controller = new AbortController();
    active.current = controller;
    setProgress(0);
    setStatus("");
    try {
      const { file, count } = await feedbackFile(
        { view, source, exchanges },
        (body) => api.post("/feedback/export", body, { signal: controller.signal }),
        setProgress,
      );
      if (controller.signal.aborted) return;
      if (!count) {
        setStatus("No feedback matches these filters.");
        return;
      }
      const date = new Date().toISOString().slice(0, 10);
      saveFile(file, `brain-feedback-${date}${exchanges ? "-private" : ""}.json`);
      setStatus(`Downloaded ${count} ${count === 1 ? "entry" : "entries"}.`);
    } catch {
      setStatus("Couldn’t download all matching feedback. Try again.");
    } finally {
      setProgress(undefined);
      setExchanges(false);
    }
  }

  return (
    <details className={s.inline}>
      <summary>Export feedback</summary>
      <p>Save suggestions, edits and notes from every page matching your filters.</p>
      <div className={s.form}>
        <label className={s.check}>
          <input
            type="checkbox"
            checked={exchanges}
            disabled={progress !== undefined}
            onChange={(e) => setExchanges(e.target.checked)}
          />
          Include saved model requests and answers
        </label>
        <button disabled={progress !== undefined} onClick={download}>
          {progress === undefined ? "Download JSON" : `Collecting feedback… ${progress}`}
        </button>
        <span role="status">{status}</span>
      </div>
    </details>
  );
}

function Case({
  id,
  close,
}: {
  id: number;
  close: (deleted?: boolean) => void;
}) {
  const [item, setItem] = useState<RecordData>();
  const [review, setReview] = useState<Review>({
    verdict: "unrated",
    position: null,
    selected: false,
    expected: "",
    note: "",
  });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [refresh, update] = useState(0);
  const [sample, setSample] = useState<Exchange>();
  const [loading, setLoading] = useState(false);
  const url = "/feedback/" + id;
  useEffect(() => {
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const row = await api.get<RecordData>(url);
        if (!live) return;
        setItem((prev) => (prev ? { ...prev, calls: row.calls } : row));
        if (!refresh)
          setReview(
            row.review || {
              verdict: "unrated",
              position: null,
              selected: false,
              expected: row.expected,
              note: "",
            },
          );
        if (row.calls.some((c) => c.state === "pending"))
          timer = setTimeout(() => update((x) => x + 1), 5000);
      } catch {
        if (live) {
          setItem(undefined);
          setError("Couldn’t open feedback. Return to the list and try again.");
        }
      }
    }
    load();
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [url, refresh]);
  useEffect(() => {
    let live = true;
    setSample(undefined);
    if (review.position === null) {
      setLoading(false);
      return;
    }
    setLoading(true);
    api
      .get<Exchange>(url + "/calls/" + review.position)
      .then((data) => {
        if (live) setSample(data);
      })
      .catch(() => {
        if (live) setError("Couldn’t open this exchange.");
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => {
      live = false;
    };
  }, [url, review.position]);
  function change(patch: Partial<Review>) {
    setReview((prev) => ({ ...prev, ...patch }));
    setMessage("");
    setError("");
  }
  async function act(action: "review" | "retry" | "delete") {
    if (!item || busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      if (action === "delete") {
        if (
          confirm(
            "Delete this feedback and its saved exchanges? The original item will stay unchanged.",
          )
        ) {
          await api.delete(url);
          close(true);
        }
      } else if (action === "retry") {
        await api.post(url + "/retry");
        update((x) => x + 1);
        setMessage("Retry queued.");
      } else {
        const next = await api.post<{ revision: number }>(url + "/review", {
          ...review,
          revision: item.revision,
        });
        setItem({ ...item, review, revision: next.revision });
        setMessage(
          review.selected ? "Saved to evaluation cases." : "Review saved.",
        );
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn’t save. Try again.");
    } finally {
      setBusy(false);
    }
  }
  async function download() {
    if (
      !item?.review?.selected ||
      !confirm(
        "This file can include private messages and evidence. Save it to a private location?",
      )
    )
      return;
    setBusy(true);
    try {
      const data = await api.post(url + "/export");
      saveFile(
        new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }),
        "brain-case-" + id + ".json",
      );
    } catch {
      setError("Couldn’t download the saved case. Refresh and try again.");
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <button className={p.link} onClick={() => close()}>
        ← All feedback
      </button>
      {!item && !error && <p>Loading feedback…</p>}
      {item && (
        <article>
          <div className={p.line}>
            <span className={p.tag}>
              {labels[item.kind]} · {signals[item.action]}
            </span>
            <small>{stamp(item.created_at)}</small>
          </div>
          <h2>{item.title}</h2>
          {item.reason && (
            <strong>{reasons[item.reason] || item.reason}</strong>
          )}
          <Preview item={item} />
          <hr className={s.rule} />
          <h2>Review for evaluation</h2>
          <small>{describe(item.calls.map((c) => c.state))}</small>
          {item.calls.some((c) =>
            ["partial", "unavailable"].includes(c.state),
          ) && (
            <>
              {item.calls
                .filter((c) => c.failure && c.state !== "pending")
                .map((c) => (
                  <p key={c.position}>
                    <small>
                      Call {c.position} · {captureIssue(c.failure || "")}
                    </small>
                  </p>
                ))}
              <button disabled={busy} onClick={() => act("retry")}>
                Retry missing calls
              </button>
            </>
          )}
          <fieldset className={s.form} disabled={busy}>
            <label>
              What are you evaluating?
              <select
                value={review.position ?? ""}
                onChange={(e) =>
                  change({ position: Number(e.target.value) || null })
                }
              >
                <option value="">Overall outcome</option>
                {item.calls.map((c) => (
                  <option
                    key={c.position}
                    value={c.position}
                    disabled={c.state !== "captured"}
                  >
                    #{c.position} · {c.reference.stage} ·{" "}
                    {c.reference.schema || c.reference.endpoint} ·{" "}
                    {c.reference.model} · {c.state}
                  </option>
                ))}
              </select>
            </label>
            {loading && <small>Loading exchange…</small>}
            {sample && (
              <>
                <details>
                  <summary>Model input</summary>
                  {dump(sample.request)}
                </details>
                <details>
                  <summary>Original answer</summary>
                  {dump(sample.response)}
                </details>
              </>
            )}
            <label>
              Assessment
              <select
                value={review.verdict}
                onChange={(e) => change({ verdict: e.target.value })}
              >
                <option value="unrated">Unrated</option>
                <option value="good">Good as written</option>
                <option value="needs_changes">Needs changes</option>
                <option value="bad">Incorrect</option>
                <option value="missed">Missed opportunity</option>
              </select>
            </label>
            <label>
              Expected behavior
              <textarea
                maxLength={12000}
                rows={4}
                value={review.expected}
                onChange={(e) => change({ expected: e.target.value })}
                placeholder="What would a good result look like, given the information available then?"
              />
            </label>
            <label>
              Review notes
              <textarea
                maxLength={4000}
                rows={2}
                value={review.note}
                onChange={(e) => change({ note: e.target.value })}
                placeholder="Add context, alternatives or grading criteria."
              />
            </label>
            <label className={s.check}>
              <input
                type="checkbox"
                checked={review.selected}
                onChange={(e) => change({ selected: e.target.checked })}
              />
              Keep as an evaluation case
            </label>
            {review.selected && !review.expected.trim() && (
              <small>Describe the expected behavior to save this case.</small>
            )}
            <div className={p.buttons}>
              <button
                className={p.primary}
                disabled={
                  (review.selected && !review.expected.trim()) ||
                  (!!review.position && !sample)
                }
                onClick={() => act("review")}
              >
                Save review
              </button>
              {item.review?.selected &&
                JSON.stringify(item.review) === JSON.stringify(review) && (
                  <button onClick={download}>Download private case</button>
                )}
              <button className={p.link} onClick={() => act("delete")}>
                Delete feedback
              </button>
            </div>
          </fieldset>
          {message && <p role="status">{message}</p>}
        </article>
      )}
      {error && <p role="alert">{error}</p>}
    </>
  );
}

export default function FeedbackPage() {
  const [view, setView] = useState("all");
  const [source, setSource] = useState("all");
  const [selected, select] = useState<number>();
  const [page, setPage] = useState<Page>();
  const [stack, setStack] = useState<number[]>([]);
  const [error, setError] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    const id = Number(new URLSearchParams(location.search).get("case"));
    if (id > 0) select(id);
  }, []);
  useEffect(() => {
    if (selected) return;
    let live = true;
    setPage(undefined);
    setError(false);
    const before = stack.at(-1);
    api
      .get<Page>(
        "/feedback?view=" +
          view +
          "&source=" +
          source +
          (before ? "&before=" + before : ""),
      )
      .then((data) => {
        if (live) setPage(data);
      })
      .catch(() => {
        if (live) setError(true);
      });
    return () => {
      live = false;
    };
  }, [view, source, selected, stack, reload]);
  return (
    <main className={p.page}>
      <header>
        <Link className={s.link} href="/proactive">
          ← Proactive Brain
        </Link>
        <h1>Feedback</h1>
        <p>
          Review your suggestions and corrections. Choose examples to keep for
          later evaluation.
        </p>
        {!selected && <Feedback kind="missed" onSaved={select} />}
      </header>
      {selected ? (
        <Case
          key={selected}
          id={selected}
          close={() => {
            select(undefined);
            history.replaceState(null, "", location.pathname);
          }}
        />
      ) : (
        <>
          <div className={p.line}>
            <select
              aria-label="Feedback type"
              value={view}
              onChange={(e) => {
                setView(e.target.value);
                setStack([]);
              }}
            >
              <option value="all">All feedback and actions</option>
              <option value="notes">Reasons and corrections</option>
              <option value="selected">Evaluation cases</option>
              <option value="incomplete">Incomplete captures</option>
            </select>
            <select
              aria-label="Source"
              value={source}
              onChange={(e) => {
                setSource(e.target.value);
                setStack([]);
              }}
            >
              <option value="all">All sources</option>
              <option value="proactive">Proactive Brain</option>
              <option value="task">Proposed tasks</option>
              <option value="event">Proposed events</option>
            </select>
            <button className={p.link} onClick={() => setReload((x) => x + 1)}>
              Refresh
            </button>
          </div>
          <ExportFeedback key={view + source} view={view} source={source} />
          {error ? (
            <p role="alert">Couldn’t load feedback. Try refreshing.</p>
          ) : !page ? (
            <p>Loading…</p>
          ) : !page.items.length ? (
            <p>No feedback in this view yet.</p>
          ) : (
            page.items.map((row) => (
              <button
                className={s.row}
                key={row.id}
                onClick={() => {
                  select(row.id);
                  window.scrollTo(0, 0);
                }}
              >
                <span className={p.line}>
                  <span className={p.tag}>
                    {labels[row.kind]} · {signals[row.action]}{" "}
                    {row.selected ? " · Evaluation" : ""}
                  </span>
                  <small>{stamp(row.created_at)}</small>
                </span>
                <strong>{row.title}</strong>
                {(row.reason || row.comment) && (
                  <span>
                    {[
                      reasons[row.reason] || row.reason,
                      row.comment?.slice(0, 170),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                )}
                <small>{describe(row.states || [])}</small>
              </button>
            ))
          )}
          <div className={p.line}>
            {!!stack.length && (
              <button onClick={() => setStack(stack.slice(0, -1))}>
                Newer
              </button>
            )}
            {page?.next && (
              <button onClick={() => setStack([...stack, page.next!])}>
                Older
              </button>
            )}
          </div>
        </>
      )}
    </main>
  );
}
