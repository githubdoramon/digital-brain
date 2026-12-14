"use client";

import { useMemo, useState } from "react";
import styles from "./messaging.module.css";

export type MessagingSource = {
  source_key: string;
  kind: string;
  chat_type?: string | null;
  title: string;
  parent_title: string | null;
  selected: boolean;
  available: boolean;
  sync_status?: "importing" | "partial" | "current" | null;
};

export default function SourcePicker({ sources, onSelect, busy }: {
  sources: MessagingSource[];
  onSelect: (key: string, selected: boolean) => void;
  busy: boolean;
}) {
  const [query, setQuery] = useState("");
  const groups = useMemo(() => {
    const result = new Map<string, MessagingSource[]>();
    const needle = query.trim().toLocaleLowerCase();
    for (const source of sources) {
      const group = source.kind === "channel"
        ? `Channels · ${source.parent_title || "Other"}`
        : source.chat_type === "meeting"
          ? "Meeting chats"
          : source.chat_type === "oneOnOne" || source.chat_type === "group"
            ? "Individual and group chats"
            : "Other chats";
      if (needle && !`${group} ${source.title}`.toLocaleLowerCase().includes(needle)) continue;
      result.set(group, [...(result.get(group) || []), source]);
    }
    const priority = (name: string) => name.startsWith("Channels · ") ? 0
      : name === "Meeting chats" ? 1
      : name === "Individual and group chats" ? 3 : 2;
    return [...result.entries()].sort(([a], [b]) => priority(a) - priority(b) || a.localeCompare(b));
  }, [sources, query]);
  return <div>
    <label>Find a conversation <input type="search" value={query} onChange={(event) => setQuery(event.target.value)} /></label>
    {groups.length === 0 && <p className={styles.muted}>No conversations found.</p>}
    {groups.map(([group, entries]) => <details key={group} open={group !== "Individual and group chats" || !!query.trim() ? true : undefined}>
      <summary><strong>{group} ({entries.length})</strong></summary>
      {entries.map((source) => <label key={source.source_key} className={styles.sourceRow}>
        <input type="checkbox" checked={source.selected} disabled={busy || (!source.available && !source.selected)}
          onChange={(event) => onSelect(source.source_key, event.target.checked)} />
        <span>{source.title}
          {!source.available ? <small> · Unavailable</small>
            : source.sync_status === "importing" ? <small> · Importing history</small>
            : source.sync_status === "partial" ? <small> · Some history unavailable</small>
            : null}
        </span>
      </label>)}
    </details>)}
  </div>;
}
