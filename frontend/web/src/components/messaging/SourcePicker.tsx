"use client";

import { useMemo, useState } from "react";
import styles from "./messaging.module.css";

export type MessagingSource = {
  source_key: string;
  kind: string;
  title: string;
  parent_title: string | null;
  selected: boolean;
  available: boolean;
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
      const group = source.parent_title || "Chats";
      if (needle && !`${group} ${source.title}`.toLocaleLowerCase().includes(needle)) continue;
      result.set(group, [...(result.get(group) || []), source]);
    }
    return [...result.entries()];
  }, [sources, query]);
  return <div>
    <label>Find a conversation <input type="search" value={query} onChange={(event) => setQuery(event.target.value)} /></label>
    {groups.length === 0 && <p className={styles.muted}>No conversations found.</p>}
    {groups.map(([group, entries]) => <section key={group}>
      <h3>{group}</h3>
      {entries.map((source) => <label key={source.source_key} className={styles.sourceRow}>
        <input type="checkbox" checked={source.selected} disabled={busy || (!source.available && !source.selected)}
          onChange={(event) => onSelect(source.source_key, event.target.checked)} />
        <span>{source.title}{!source.available && <small> · Unavailable</small>}</span>
      </label>)}
    </section>)}
  </div>;
}
