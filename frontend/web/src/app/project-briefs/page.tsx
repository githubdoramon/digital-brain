"use client";

import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import styles from "./page.module.css";

const endpoint = "/project-brief-trials";
const sections = [
  ["current", "Current state"],
  ["decision", "Decisions"],
  ["needs_you", "Needs you"],
  ["ready", "Ready to use"],
] as const;
const actionLabels: Record<string, string> = {
  add_item: "Added to brief",
  revise_item: "Revised brief",
  resolve_item: "Resolved brief item",
  kept_item: "Kept brief item",
  prepare_draft: "Prepared a draft",
  revise_draft: "Revised draft",
  retire_draft: "Retired draft",
  edit_document: "Would edit document",
  complete_task: "Would complete task",
  revise_task: "Would revise task",
  cancel_task: "Would cancel task",
  kept_record: "Kept task status",
  ask: "Decision needed",
  handoff: "Handoff",
};
const sourceLabels: Record<string, string> = {
  message: "Message", event: "Calendar event", document: "Document", chat: "Brain chat",
  project: "Project details", knowledge: "Project knowledge", task: "Task",
};

type Citation = { source_id?: number; container?: string; ref: string; kind: string; title?: string; quote: string; observed_at?: string };
type Entry = {
  id: string;
  section?: string;
  title?: string;
  text: string;
  state: string;
  pinned?: boolean;
  edited?: boolean;
  resolution?: string;
  resolution_evidence?: Citation[];
  evidence: Citation[];
};
type Change = {
  action: string;
  title: string;
  before: string | null;
  after: string;
  reason?: string | null;
  evidence: Citation[];
};
type Project = {
  id: string;
  title: string;
  generated: boolean;
  sources_used: number;
  missing_starting_evidence?: string[];
  items: Record<string, Entry>;
  initial_items?: Entry[];
  drafts: Record<string, Entry>;
  records: Record<string, Change>;
};
type Arrival = {
  arrival_id: number;
  arrived_at: string;
  outcome: "reviewed" | "quiet" | "failed" | "superseded";
  review: {
    source: { ref: string; kind: string; title: string; passages: string[]; occurred_at: string; start_day?: string; historical_import: boolean };
    projects: Record<string, {
      relevant: boolean;
      project_evidence?: Citation[];
      reason: string;
      hint: { linked: boolean; known_source: boolean; terms: string[] };
      changes: Change[];
    }>;
  } | null;
};
type TrialRow = { trial_id: string; started_at: string; stopped_at: string | null };
type Trial = TrialRow & {
  unavailable?: boolean;
  projects: Project[];
  activity: Arrival[];
  version: number;
  failures: number;
  working: boolean;
  baseline_pending?: boolean;
  totals: { pending: number; failed: number };
  next_before: number | null;
};
type Choice = { project_id: string; title: string; status: string };
type Edit = { project: string; kind: "items" | "drafts"; entry: Entry; version: number };

function dateLabel(date: string) {
  const parsed = new Date(date);
  if (Number.isNaN(parsed.getTime())) return date;
  return parsed.toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  });
}

function Evidence({ evidence }: { evidence: Citation[] }) {
  if (!evidence.length) return null;
  return (
    <details className={styles.evidence}>
      <summary>Evidence ({evidence.length})</summary>
      {evidence.map((pin, index) => (
        <blockquote key={`${pin.ref}-${index}`}>
          <span>{pin.title || sourceLabels[pin.kind] || pin.kind}</span>
          {pin.observed_at && <time dateTime={pin.observed_at}> · {dateLabel(pin.observed_at)}</time>}
          <p>{pin.quote}</p>
          <small>{pin.ref.startsWith("source:") ? `Source revision ${pin.ref.slice(7)}` : ""}</small>
        </blockquote>
      ))}
    </details>
  );
}

type Correct = (pins: Citation[]) => void;
function CorrectionButton({ pins, correct }: { pins: Citation[]; correct?: Correct }) {
  const messages = pins.filter((pin) => pin.kind === "message" && pin.source_id);
  if (!correct || !messages.length) return null;
  return <button className={styles.link} onClick={() => correct(messages)}>Wrong project?</button>;
}

function ChangeView({ change, correct }: { change: Change; correct?: Correct }) {
  const compared = change.before !== null && change.before !== change.after;
  return (
    <div className={styles.change}>
      <div className={styles.changeHead}>
        <strong>{actionLabels[change.action] || change.action}</strong>
        <span>{change.title}</span>
      </div>
      {compared ? (
        <dl className={styles.diff}>
          <div><dt>Before</dt><dd>{change.before}</dd></div>
          <div><dt>After</dt><dd>{change.after}</dd></div>
        </dl>
      ) : <p className={styles.copy}>{change.after}</p>}
      {change.reason && <p className={styles.copy}>{change.reason}</p>}
      <Evidence evidence={change.evidence} />
      <CorrectionButton pins={change.evidence} correct={correct} />
    </div>
  );
}

function ActivityEntry({ event, names }: { event: Arrival; names: Record<string, string> }) {
  const results = Object.entries(event.review?.projects || {});
  const changes = results.reduce((count, [, impact]) => count + impact.changes.filter(({ action }) => action !== "kept_item" && action !== "kept_record").length, 0);
  const source = event.review?.source;
  return (
    <details className={styles.activity}>
      <summary>
        <span className={styles.activityTitle}>{source?.title || (source ? sourceLabels[source.kind] : "Review failed")}</span>
        <span className={styles.meta}>{source?.kind === "event" && source.occurred_at
          ? `Meeting · ${source.start_day || dateLabel(source.occurred_at)}`
          : dateLabel(event.arrived_at)}</span>
        <span className={styles.activityCount}>{event.outcome === "failed" ? "Failed" : changes ? `${changes} proposed` : "No changes"}</span>
      </summary>
      <div className={styles.activityBody}>
        {source && (
          <details className={styles.evidence}>
            <summary>{sourceLabels[source.kind]} · revision {source.ref.slice(7)}</summary>
            {source.kind === "event"
              ? <p className={styles.meta}>Received {dateLabel(event.arrived_at)}</p>
              : source.occurred_at && <p className={styles.meta}>{source.historical_import ? "Imported later · " : ""}Source date {dateLabel(source.occurred_at)}</p>}
            {source.passages.map((passage, index) => <blockquote key={index}><p>{passage}</p></blockquote>)}
          </details>
        )}
        {event.outcome === "failed" && <p>Brain couldn’t review this arrival. The brief continued with subsequent arrivals.</p>}
        {event.outcome === "superseded" && <p>Brain already reviewed a newer version of this arrival.</p>}
        {event.outcome === "quiet" && <p>Brain found no match among the projects in this trial.</p>}
        {results.map(([id, impact]) => (
          <section className={styles.impact} key={id}>
            <h3>{names[id] || id}</h3>
            <p className={styles.copy}>{impact.reason}</p>
            {impact.project_evidence?.length ? <Evidence evidence={impact.project_evidence} /> : null}
            {(impact.hint.linked || impact.hint.known_source || impact.hint.terms.length > 0) && (
              <p className={styles.meta}>
                {[impact.hint.linked && "Linked record", impact.hint.known_source && "Previously cited source",
                  ...impact.hint.terms].filter(Boolean).join(" · ")}
              </p>
            )}
            {impact.changes.map((change, index) => <ChangeView key={index} change={change} />)}
          </section>
        ))}
      </div>
    </details>
  );
}

function EntryView({
  entry, edit, pin, busy, correct,
}: { entry: Entry; correct?: Correct; edit?: () => void; pin?: () => void; busy: boolean }) {
  return (
    <article className={styles.entry}>
      {entry.title && <h4>{entry.title}</h4>}
      <p className={styles.copy}>{entry.text}</p>
      {entry.resolution && <p className={styles.resolution}>{entry.resolution}</p>}
      <Evidence evidence={entry.resolution_evidence ? [...entry.evidence, ...entry.resolution_evidence] : entry.evidence} />
      <CorrectionButton pins={[...entry.evidence, ...(entry.resolution_evidence || [])]} correct={correct} />
      {(edit || pin) && (
        <div className={styles.entryActions}>
          {edit && <button className={styles.link} onClick={edit} disabled={busy}>Edit</button>}
          {pin && <button className={styles.link} onClick={pin} disabled={busy} aria-pressed={!!entry.pinned}>{entry.pinned ? "Unpin" : "Pin"}</button>}
          {entry.edited && <span className={styles.meta}>Edited by you</span>}
        </div>
      )}
    </article>
  );
}

export default function ProjectBriefsPage() {
  const [history, setHistory] = useState<TrialRow[]>([]);
  const [trialId, setTrialId] = useState("");
  const [trial, setTrial] = useState<Trial | null>(null);
  const [projectId, setProjectId] = useState("");
  const [choices, setChoices] = useState<Choice[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [activityFilter, setActivityFilter] = useState("");
  const [older, setOlder] = useState<Arrival[]>([]);
  const [olderBefore, setOlderBefore] = useState<number | null>(null);
  const [edit, setEdit] = useState<Edit | null>(null);
  const [correction, setCorrection] = useState<{ pins: Citation[]; project: Project; version: number } | null>(null);
  const [messageIndex, setMessageIndex] = useState(0);
  const [notice, setNotice] = useState("");
  const [editText, setEditText] = useState("");

  const refreshHistory = useCallback(async () => {
    const { trials } = await api.get<{ trials: TrialRow[] }>(endpoint);
    setHistory(trials);
    return trials;
  }, []);

  useEffect(() => {
    let cancelled = false;
    async function initialize() {
      try {
        const { trials } = await api.get<{ trials: TrialRow[] }>(endpoint);
        if (cancelled) return;
        setHistory(trials);
        setTrialId((trials.find((t) => !t.stopped_at) || trials[0])?.trial_id || "");
        const projects: Choice[] = [];
        for (let offset = 0; !cancelled; offset += 100) {
          const result = await api.get<{ projects: Choice[]; has_more: boolean }>(`/mobile/intelligence/projects?offset=${offset}`);
          projects.push(...result.projects.filter((p) => p.status === "ongoing"));
          if (!result.has_more) break;
        }
        if (!cancelled) setChoices(projects);
      } catch (failure) {
        if (!cancelled) setError((failure as Error).message);
      } finally {
        if (!cancelled) setReady(true);
      }
    }
    void initialize();
    return () => { cancelled = true; };
  }, []);

  const trialPath = `${endpoint}/${trialId}`;
  const filter = activityFilter ? `project_id=${encodeURIComponent(activityFilter)}` : "";

  useEffect(() => {
    if (!trialId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const data = await api.get<Trial>(`${trialPath}?${filter}`);
        if (!cancelled) {
          setTrial((old) => old && old.trial_id === data.trial_id && old.version > data.version ? old : data);
          if (data.stopped_at) setHistory((rows) => rows.map((row) => row.trial_id === data.trial_id
            ? { ...row, stopped_at: data.stopped_at } : row));
        }
        if (!cancelled && !data.stopped_at && !data.unavailable) timer = setTimeout(refresh, 8000);
      } catch (failure) {
        if (!cancelled) setError((failure as Error).message);
      }
    }
    void refresh();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [trialId, trialPath, filter]);

  function openTrial(id: string) {
    setCorrection(null);
    setNotice("");
    setTrialId(id);
    setTrial(null);
    setProjectId("");
    setActivityFilter("");
    setOlder([]);
    setOlderBefore(null);
    setEdit(null);
  }

  async function act(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function refresh() {
    setTrial(await api.get<Trial>(`${trialPath}?${filter}`));
  }

  function start() {
    void act(async () => {
      const result = await api.post<{ trial_id: string }>(endpoint, { project_ids: selected });
      openTrial(result.trial_id);
      setSelected([]);
      await refreshHistory();
    });
  }

  function updateEntry(body: { text?: string; pinned?: boolean }, target: Edit) {
    void act(async () => {
      await api.patch(`${trialPath}/projects/${encodeURIComponent(target.project)}/${target.kind}/${target.entry.id}`, {
        ...body, version: target.version,
      });
      setEdit(null);
      await refresh();
    });
  }

  function openEdit(target: Edit) {
    setEdit(target);
    setEditText(target.entry.text);
  }

  const currentTrial = trial?.trial_id === trialId ? trial : null;
  const projects = currentTrial?.projects || [];
  const project = projects.find((p) => p.id === projectId) || projects[0];
  const names = Object.fromEntries(projects.map((p) => [p.id, p.title]));
  const active = history.find((t) => !t.stopped_at);
  const latest = currentTrial?.activity || [];
  const activities = [...latest, ...older.filter((entry) => !latest.some((item) => item.arrival_id === entry.arrival_id))];
  const next = older.length > 0 ? olderBefore : currentTrial?.next_before;
  const items = Object.values(project?.items || {});
  const drafts = Object.values(project?.drafts || {});
  const records = Object.values(project?.records || {});
  const closed = [...items.filter((entry) => entry.state === "resolved"), ...drafts.filter((entry) => entry.state === "retired")];

  const correct = currentTrial && project && !currentTrial.stopped_at && !busy ? (pins: Citation[]) => {
    setError("");
    setNotice("");
    setMessageIndex(0);
    setCorrection({ pins, project, version: currentTrial.version });
  } : undefined;
  const message = correction?.pins[messageIndex];

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div>
          <h1>Project briefs</h1>
          <p>Follow real projects and review what Brain prepares as new information arrives.</p>
        </div>
        {history.length > 0 && (
          <label className={styles.selectLabel}>
            Trial
            <select value={trialId} disabled={busy} onChange={(event) => openTrial(event.target.value)}>
              {history.map((row) => (
                <option key={row.trial_id} value={row.trial_id}>
                  {dateLabel(row.started_at)} · {row.stopped_at ? "Stopped" : "Following"}
                </option>
              ))}
            </select>
          </label>
        )}
      </header>
      {error && <p className={styles.error} role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      {!ready && <p role="status">Loading trials…</p>}

      {ready && !active && (
        <section className={styles.setup} aria-labelledby="setup-heading">
          <h2 id="setup-heading">Start a trial</h2>
          <p>Choose the ongoing projects you want Brain to follow. Brain keeps following them when you close this page.</p>
          {choices.length > 0 ? (
            <fieldset className={styles.choices}>
              <legend>Ongoing projects</legend>
              {choices.map((choice) => (
                <label key={choice.project_id}>
                  <input
                    type="checkbox"
                    checked={selected.includes(choice.project_id)}
                    disabled={busy}
                    onChange={(event) => setSelected((current) => event.target.checked
                      ? [...current, choice.project_id] : current.filter((id) => id !== choice.project_id))}
                  />
                  {choice.title}
                </label>
              ))}
            </fieldset>
          ) : <p className={styles.meta}>No ongoing projects are available.</p>}
          <button className={styles.primary} disabled={busy || selected.length === 0} onClick={start}>
            Generate {selected.length === 1 ? "brief" : "briefs"}{selected.length > 0 ? ` (${selected.length})` : ""}
          </button>
        </section>
      )}

      {trialId && !currentTrial && ready && <p role="status">Opening trial…</p>}
      {currentTrial && (
        <>
          <div className={styles.toolbar}>
            <p role="status">
              {currentTrial.unavailable ? "Original evidence is unavailable." : currentTrial.stopped_at ? "Trial stopped."
                : currentTrial.failures >= 3 ? "Brain couldn’t generate a brief."
                : currentTrial.baseline_pending ? "Gathering starting evidence…"
                : projects.some((entry) => !entry.generated) ? "Generating briefs…"
                : currentTrial.working ? "Reviewing an arrival…"
                : "Following new information"}
              {!currentTrial.unavailable && !currentTrial.baseline_pending && currentTrial.totals.pending > 0
                && <> · {currentTrial.totals.pending} {currentTrial.totals.pending === 1 ? "arrival" : "arrivals"} to check</>}
              {!currentTrial.unavailable && currentTrial.totals.failed > 0 && <> · {currentTrial.totals.failed} failed</>}
            </p>
            <div className={styles.controls}>
              {!currentTrial.stopped_at && currentTrial.failures >= 3 && (
                <button disabled={busy} onClick={() => void act(async () => {
                  await api.post(`${trialPath}/retry`);
                  await refresh();
                })}>Retry</button>
              )}
              {!currentTrial.stopped_at && !currentTrial.unavailable && currentTrial.totals.failed > 0 && (
                <button disabled={busy} onClick={() => void act(async () => {
                  await api.post(`${trialPath}/replay`);
                  setOlder([]);
                  await refresh();
                })}>Retry failed arrivals</button>
              )}
              {!currentTrial.stopped_at ? (
                <button disabled={busy} onClick={() => void act(async () => {
                  await api.post(`${trialPath}/stop`);
                  await Promise.all([refresh(), refreshHistory()]);
                })}>Stop trial</button>
              ) : (
                <button disabled={busy} onClick={() => {
                  if (!window.confirm("Discard this trial and its briefs, drafts, and activity?")) return;
                  void act(async () => {
                    await api.delete(trialPath);
                    const rows = await refreshHistory();
                    openTrial((rows.find((t) => !t.stopped_at) || rows[0])?.trial_id || "");
                  });
                }}>Discard trial</button>
              )}
            </div>
          </div>
          {project && (
            <div className={styles.workspace}>
              <div className={styles.brief}>
                <nav aria-label="Trial projects" className={styles.projectNav}>
                  {projects.map((entry) => (
                    <button key={entry.id} aria-pressed={entry.id === project.id} onClick={() => setProjectId(entry.id)}>{entry.title}</button>
                  ))}
                </nav>
                <div className={styles.briefHeading}>
                  <h2>{project.title}</h2>
                  {!currentTrial.baseline_pending && <span>{project.sources_used} source revisions at start</span>}
                </div>
                {!!project.missing_starting_evidence?.length && <p className={styles.meta}>Some starting evidence could not be loaded.</p>}
                {!project.generated && <p>{currentTrial.stopped_at ? "The trial stopped during setup."
                  : currentTrial.failures >= 3 ? "Generation failed. Retry to continue."
                  : "Brain is preparing the starting brief."}</p>}
                {project.generated && items.length === 0 && <p>Brain found no brief items supported by the starting evidence.</p>}
                {sections.map(([key, label]) => {
                  const entries = items.filter((entry) => entry.section === key && entry.state === "open");
                  if (entries.length === 0) return null;
                  return (
                    <section className={styles.section} key={key}>
                      <h3>{label}</h3>
                      {entries.map((entry) => {
                        const target: Edit = { project: project.id, kind: "items", entry, version: currentTrial.version };
                        return <EntryView key={entry.id} entry={entry} busy={busy} correct={correct} edit={() => openEdit(target)} pin={() => updateEntry({ pinned: !entry.pinned }, target)} />;
                      })}
                    </section>
                  );
                })}
                {drafts.some((entry) => entry.state === "ready") && (
                  <section className={styles.section}>
                    <h3>Prepared drafts</h3>
                    {drafts.filter((entry) => entry.state === "ready").map((entry) => (
                      <EntryView key={entry.id} entry={entry} busy={busy} correct={correct} edit={() => openEdit({
                        project: project.id, kind: "drafts", entry, version: currentTrial.version,
                      })} />
                    ))}
                  </section>
                )}
                {records.length > 0 && (
                  <section className={styles.section}>
                    <h3>Proposed record changes</h3>
                    {records.map((record, index) => <ChangeView key={index} change={record} correct={correct} />)}
                  </section>
                )}
                {project.initial_items && project.initial_items.length > 0 && (
                  <details className={styles.closed}>
                    <summary>Starting brief</summary>
                    {project.initial_items.map((entry) => <EntryView key={entry.id} entry={entry} busy={busy} />)}
                  </details>
                )}
                {closed.length > 0 && (
                  <details className={styles.closed}>
                    <summary>Resolved items and retired drafts ({closed.length})</summary>
                    {closed.map((entry) => <EntryView correct={correct} key={entry.id} entry={entry} busy={busy} />)}
                  </details>
                )}
              </div>

              <aside className={styles.feed} aria-labelledby="activity-heading">
                <div className={styles.feedHeading}>
                  <h2 id="activity-heading">Incoming activity</h2>
                  <label className={styles.selectLabel}>
                    Project
                    <select value={activityFilter} onChange={(event) => {
                      setActivityFilter(event.target.value);
                      setOlder([]);
                      setOlderBefore(null);
                    }}>
                      <option value="">All arrivals</option>
                      {projects.map((entry) => <option value={entry.id} key={entry.id}>{entry.title}</option>)}
                    </select>
                  </label>
                </div>
                <p className={styles.meta}>Changes apply to this trial’s copies.</p>
                {activities.length === 0 && <p className={styles.empty}>Arrivals will appear here as Brain reviews them.</p>}
                {activities.map((event) => <ActivityEntry key={event.arrival_id} event={event} names={names} />)}
                {next && <button className={styles.link} disabled={busy} onClick={() => void act(async () => {
                  const data = await api.get<Trial>(`${trialPath}?before=${next}&${filter}`);
                  setOlder((previous) => [...previous, ...data.activity]);
                  setOlderBefore(data.next_before);
                })}>Older arrivals</button>}
              </aside>
            </div>
          )}
        </>
      )}

      {correction && message && (
        <dialog className={styles.editor} aria-labelledby="correct-heading"
          ref={(dialog) => { if (dialog && !dialog.open) dialog.showModal(); }}
          onCancel={(event) => { event.preventDefault(); if (!busy) setCorrection(null); }}>
          <form onSubmit={(event) => {
            event.preventDefault();
            const data = new FormData(event.currentTarget);
            void act(async () => {
              const result = await api.post<{ queued: number }>(
                `${trialPath}/projects/${encodeURIComponent(correction.project.id)}/correct`, {
                  version: correction.version, source_id: message.source_id,
                  conversation: data.has("conversation"), destination: data.get("destination") || null,
                });
              setCorrection(null);
              setOlder([]);
              setOlderBefore(null);
              setNotice(`Correction saved. ${result.queued} arrivals queued for review.`);
              await refresh();
            });
          }}>
            <h2 id="correct-heading">Remove from {correction.project.title}</h2>
            {correction.pins.length > 1 && <label className={styles.selectLabel}>Message
              <select value={messageIndex} onChange={(event) => setMessageIndex(Number(event.target.value))}>
                {correction.pins.map((pin, index) => <option key={index} value={index}>{index + 1}. {pin.quote.slice(0, 65)}</option>)}
              </select>
            </label>}
            <p className={styles.meta}>{message.title}</p>
            <p className={styles.copy}>{message.quote}</p>
            {message.container && <label key={messageIndex}><input type="checkbox" name="conversation" /> Exclude the whole conversation, including future messages</label>}
            {projects.length > 1 && <label className={styles.selectLabel}>Review for another project
              <select name="destination">
                <option value="">Exclude only</option>
                {projects.filter((p) => p.id !== correction.project.id).map((p) => <option key={p.id} value={p.id}>{p.title}</option>)}
              </select>
            </label>}
            <p>This removes affected suggestions from this trial and reviews the related arrivals again. Your live records stay unchanged.</p>
            {error && <p className={styles.error} role="alert">{error}</p>}
            <div className={styles.controls}>
              <button type="button" disabled={busy} onClick={() => setCorrection(null)}>Cancel</button>
              <button className={styles.primary} disabled={busy}>Correct and replay</button>
            </div>
          </form>
        </dialog>
      )}
      {edit && (
        <dialog
          className={styles.editor}
          aria-labelledby="editor-heading"
          ref={(dialog) => { if (dialog && !dialog.open) dialog.showModal(); }}
          onCancel={(event) => {
            event.preventDefault();
            if (!busy) setEdit(null);
          }}
        >
          <form onSubmit={(event) => {
            event.preventDefault();
            if (editText.trim()) updateEntry({ text: editText.trim() }, edit);
          }}>
            <h2 id="editor-heading">{edit.kind === "drafts" ? "Edit draft" : "Edit brief item"}</h2>
            <textarea autoFocus aria-label="Text" value={editText} onChange={(event) => setEditText(event.target.value)} maxLength={edit.kind === "drafts" ? 5000 : 500} required />
            {error && <p className={styles.error}>{error}</p>}
            <div className={styles.controls}>
              <button type="button" disabled={busy} onClick={() => setEdit(null)}>Cancel</button>
              <button className={styles.primary} disabled={busy || !editText.trim()}>Save</button>
            </div>
          </form>
        </dialog>
      )}
    </div>
  );
}
