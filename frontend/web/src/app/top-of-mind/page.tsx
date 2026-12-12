"use client";

import { useState } from "react";
import Link from "next/link";
import { useSession } from "next-auth/react";
import { api } from "@/lib/api";
import styles from "./page.module.css";

type Citation = { source_id: number; part: number | null; kind: string; quote: string; sent_at: string | null };
type Item = {
  id: string; kind: string; title: string; state: string; detail: string | null;
  day: string | null; recorded_at: string | null; evidence_at: string | null;
  confirmed_at: string | null; inferred: boolean; citations: Citation[];
};
type Situation = { item: Item; related: Item[] };
type Lane = {
  processed: number; remaining: number; retrying: number; paused: number;
  deferred: number;
};
type Snapshot = {
  captured_at: string; through: string; timezone: string;
  attention: Situation[]; unconfirmed: Situation[]; following: Situation[];
  coverage: {
    initialized: boolean;
    work: { last_review_cutoff: string | null; open_runs: number; retrying: number; paused: number };
    ongoing: Lane; history: Lane;
  };
  limited: string[]; limit_per_kind: number;
};

const sections = [
  ["attention", "Needs attention"],
  ["unconfirmed", "Awaiting confirmation"],
  ["following", "Following"],
] as const;
const recordNames: Record<string, string> = {
  project: "Project", task: "Task", event: "Calendar event", birthday: "Contact birthday",
  proposal: "Proposal", knowledge: "Learned fact", topic: "News topic", message: "Message",
  chat: "Brain conversation", document: "Document", contact_note: "Contact note",
  manual_fact: "Saved fact", legacy_fact: "Imported fact",
};

function dateLabel(value: string) {
  // Date-only values already represent the owner's civil day.
  return new Date(value.length === 10 ? value + "T12:00:00" : value)
    .toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function Evidence({ citation }: { citation: Citation }) {
  const [text, setText] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  async function readSource() {
    setLoading(true);
    setError(false);
    try {
      const source = await api.get<{ current: boolean; text: string }>(
        `/mobile/intelligence/sources/${citation.source_id}?part=${citation.part || 0}`
      );
      setText(source.current ? source.text : "This source has changed since the snapshot.");
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  }
  return <div className={styles.citation}>
    <span>{recordNames[citation.kind] || "Source"}{citation.sent_at && ` · ${dateLabel(citation.sent_at)}`}</span>
    <blockquote>{citation.quote}</blockquote>
    {text === null
      ? <button className={styles.link} disabled={loading} onClick={readSource}>{loading ? "Opening…" : "Read source"}</button>
      : <><button className={styles.link} onClick={() => setText(null)}>Close source</button><p className={styles.source}>{text}</p></>}
    {error && <p role="alert">Couldn’t open this source. Try again.</p>}
  </div>;
}

function Record({ item, child = false }: { item: Item; child?: boolean }) {
  const Title = child ? "h4" : "h3";
  const recordId = encodeURIComponent(item.id.slice(item.kind.length + 1));
  const recordPaths: Record<string, string> = {
    task: "/todos/", event: "/events/", birthday: "/contacts/", project: "/mobile/intelligence/projects/",
  };
  const recordPath = recordPaths[item.kind];
  return <div className={child ? styles.child : styles.record}>
    <div className={styles.meta}>{recordNames[item.kind]} · {item.state}{item.inferred && " · Inferred"}
      {item.day && <time dateTime={item.day}>{dateLabel(item.day)}</time>}
      {item.evidence_at && <time dateTime={item.evidence_at}>Evidence from {dateLabel(item.evidence_at)}</time>}
      {item.confirmed_at && <time dateTime={item.confirmed_at}>Updated by you {dateLabel(item.confirmed_at)}</time>}
    </div>
    <Title>{item.title}</Title>
    {item.detail && <p className={styles.detail}>{item.detail}</p>}
    {item.citations.length > 0 && <details className={styles.evidence}>
      <summary>Evidence ({item.citations.length})</summary>
      {item.citations.map((c, i) => <Evidence key={i} citation={c}/>)}
    </details>}
    {recordPath && <a className={styles.recordLink} href={`/api/orchestrator${recordPath}${recordId}`}
      target="_blank" rel="noreferrer">Open source record</a>}
  </div>;
}

function Group({ group }: { group: Situation }) {
  return <article className={styles.group}>
    <Record item={group.item}/>
    {group.related.length > 0 && <div className={styles.related}>
      {group.related.slice(0, 2).map(item => <Record key={item.id} item={item} child/>)}
      {group.related.length > 2 && <details>
        <summary>{group.related.length - 2} more related records</summary>
        {group.related.slice(2).map(item => <Record key={item.id} item={item} child/>)}
      </details>}
    </div>}
  </article>;
}

function Coverage({ data }: { data: Snapshot }) {
  const { work, ongoing, history } = data.coverage;
  return <details className={styles.coverage}>
    <summary>Source coverage</summary>
    {!data.coverage.initialized && <p>Source processing is still being set up.</p>}
    <p>Calendar and birthday window ends {dateLabel(data.through)}.</p>
    <dl><div><dt>Scheduled work review</dt><dd>
      {work.last_review_cutoff ? `Latest completed review covers records through ${new Date(work.last_review_cutoff).toLocaleString()}.`
        : "No completed review yet."} {work.open_runs} open runs
      {work.retrying > 0 && ` · ${work.retrying} retrying`}{work.paused > 0 && ` · ${work.paused} paused`}
    </dd></div>
    {([["Current knowledge queue", ongoing], ["Historical knowledge queue", history]] as const).map(([label, lane]) =>
      <div key={label}><dt>{label}</dt><dd>{lane.processed} processed · {lane.remaining} pending
        {lane.retrying > 0 && ` · ${lane.retrying} retrying`}{lane.paused > 0 && ` · ${lane.paused} paused`}
        {!!lane.deferred && ` · ${lane.deferred} awaiting clarification`}
      </dd></div>)}</dl>
    {data.limited.length > 0 && <p>Reviewed the first {data.limit_per_kind} records for each of these sources: {data.limited.map(k => recordNames[k]).join(", ")}.</p>}
  </details>;
}

function SnapshotPage() {
  const [data, setData] = useState<Snapshot | null>(null);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(false);
  async function run() {
    setRunning(true);
    setError(false);
    try {
      const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Lisbon";
      const result = await api.post<Snapshot>(`/mobile/intelligence/top-of-mind?timezone=${encodeURIComponent(timezone)}`);
      if (!result?.captured_at) throw new Error("Missing snapshot");
      setData(result);
    } catch {
      setError(true);
    } finally {
      setRunning(false);
    }
  }
  function save() {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `top-of-mind-${data!.captured_at.replace(/[:.]/g, "-")}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  const total = data && sections.reduce((n, [key]) => n + data[key].length, 0);
  return <div className={styles.page}>
    <header className={styles.header}>
      <div><h1>Top of mind</h1>
        <p>Open commitments, upcoming plans and the subjects Brain is following for you.</p></div>
      <button className={styles.run} disabled={running} onClick={run}>{running ? "Building snapshot…" : data ? "Run again" : "Run snapshot"}</button>
    </header>
    {error && <p role="alert" className={styles.error}>Couldn’t build a new snapshot. Please try again.</p>}
    <div role="status" aria-live="polite" className={styles.stamp}>
      {data && <>Captured {new Date(data.captured_at).toLocaleString()} · {total} {total === 1 ? "situation" : "situations"}</>}
    </div>
    {data && <div key={data.captured_at}>
      {total === 0 && <p>No current situations surfaced. Check source coverage below.</p>}
      {sections.filter(([key]) => data[key].length > 0).map(([key, title]) =>
        <section key={key} className={styles.section}>
          <h2>{title} <span>{data[key].length}</span></h2>
          {data[key].slice(0, 6).map(group => <Group key={group.item.id} group={group}/>)}
          {data[key].length > 6 && <details><summary>Show {data[key].length - 6} more</summary>
            {data[key].slice(6).map(group => <Group key={group.item.id} group={group}/>)}</details>}
        </section>)}
      <footer className={styles.footer}><Coverage data={data}/><button className={styles.link} onClick={save}>Save snapshot</button></footer>
    </div>}
  </div>;
}

export default function TopOfMindPage() {
  const { data: session, status } = useSession();
  if (status === "loading") return <p role="status">Loading…</p>;
  if (status === "unauthenticated") return <Link href="/auth/signin">Sign in to see what’s top of mind.</Link>;
  return <SnapshotPage key={session?.googleSubject}/>;
}
