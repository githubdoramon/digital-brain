"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import SourcePicker, { MessagingSource } from "./SourcePicker";
import styles from "./messaging.module.css";

type Connection = {
  workspace_id: string;
  workspace_name: string;
  configured: boolean;
  enabled: boolean;
  state: string;
  discovery_complete: boolean;
  last_error?: string | null;
  last_sync_at?: string | null;
};

const basePath = "/messaging/slack";

function SlackWorkspace({ initial }: { initial: Connection }) {
  const [connection, setConnection] = useState(initial);
  const [sources, setSources] = useState<MessagingSource[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const revision = useRef(0);
  const workspaceId = initial.workspace_id;
  const scope = `?workspace_id=${encodeURIComponent(workspaceId)}`;

  const load = useCallback(async () => {
    const version = ++revision.current;
    try {
      const status = await api.get<Connection>(`${basePath}/connection${scope}`);
      const result = status.enabled
        ? await api.get<{ sources: MessagingSource[] }>(`${basePath}/sources${scope}`)
        : { sources: [] };
      if (revision.current !== version) return;
      setConnection(status);
      setSources(result.sources);
    } catch {
      if (revision.current === version) setError("Could not load Slack conversations. Please try again.");
    }
  }, [scope]);

  useEffect(() => {
    void load();
    return () => { revision.current += 1; };
  }, [load]);

  useEffect(() => {
    if (!connection.enabled || busy) return;
    const timer = window.setInterval(() => { void load(); }, 5000);
    return () => window.clearInterval(timer);
  }, [connection.enabled, busy, load]);

  const update = async (action: () => Promise<unknown>, failure: string) => {
    revision.current += 1;
    setBusy(true);
    setError("");
    try {
      await action();
      await load();
    } catch {
      setError(failure);
    } finally {
      setBusy(false);
    }
  };

  const needsReconnect = connection.state === "attention";
  const ready = connection.configured && connection.state === "connected";
  const statusLabel = !connection.configured ? "Unavailable"
    : needsReconnect ? "Reconnect required" : connection.enabled ? "Connected" : "Disconnected";

  return <section className={styles.panel}>
    {error && <p role="alert" className={styles.error}>{error}</p>}
    <div className={styles.row}>
      <div><h2>{connection.workspace_name}</h2><span className={styles.status}>{statusLabel}</span></div>
      {connection.configured && (!connection.enabled || needsReconnect) &&
        <a className={styles.actionLink} href={`/api/slack/connect${scope}`}>{needsReconnect ? "Reconnect Slack" : "Connect Slack"}</a>}
      {connection.enabled &&
        <button disabled={busy} onClick={() => void update(() => api.delete(`${basePath}/connection${scope}`), "Could not disconnect Slack.")}>
          Disconnect
        </button>}
    </div>
    {connection.enabled && <>
      <hr />
      <div className={styles.row}>
        <div><h2>Conversations</h2><p className={styles.muted}>Choose the channels and direct messages to sync.</p></div>
        <button disabled={busy || !ready}
          onClick={() => void update(() => api.post(`${basePath}/refresh${scope}`), "Could not refresh Slack conversations.")}>
          Refresh conversations
        </button>
      </div>
      {!connection.discovery_complete && ready && <p role="status">Finding Slack conversations…</p>}
      {connection.last_error && ready && <p role="status">Slack sync is delayed. It will retry automatically.</p>}
      {connection.last_sync_at && <p className={styles.muted}>Last synced {new Date(connection.last_sync_at).toLocaleString()}</p>}
      {(sources.length > 0 || connection.discovery_complete) && <SourcePicker sources={sources} busy={busy || !ready}
        onSelect={(source_key, selected) =>
          void update(() => api.put(`${basePath}/sources${scope}`, { source_key, selected }), "Could not update this conversation.")} />}
    </>}
  </section>;
}

export default function SlackManager() {
  const [workspaces, setWorkspaces] = useState<Connection[] | null>(null);
  const [selectedId, setSelectedId] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    const params = new URLSearchParams(window.location.search);
    if (params.has("error")) {
      setError("Could not connect Slack. Check your workspace and permissions, then try again.");
    }
    void api.get<{ workspaces: Connection[] }>(`${basePath}/workspaces`).then(({ workspaces }) => {
      if (!active) return;
      const requested = params.get("workspace_id");
      setWorkspaces(workspaces);
      setSelectedId(workspaces.find((workspace) => workspace.workspace_id === requested)?.workspace_id ||
        workspaces[0]?.workspace_id || "");
    }).catch(() => {
      if (active) setError("Could not load Slack workspaces. Please try again.");
    });
    return () => { active = false; };
  }, []);

  const selected = workspaces?.find((workspace) => workspace.workspace_id === selectedId);
  return <section className={styles.page}>
    <header className={styles.header}>
      <div><h1>Messengers</h1><p className={styles.muted}>Connect your conversations to your personal archive.</p></div>
    </header>
    <nav className={styles.providers} aria-label="Messenger">
      <Link href="/system/messengers?provider=whatsapp">WhatsApp</Link>
      <Link href="/system/messengers?provider=telegram">Telegram</Link>
      <Link href="/system/messengers?provider=teams">Teams</Link>
      <Link href="/system/messengers?provider=slack" aria-current="page">Slack</Link>
    </nav>
    <nav className={styles.tabs} aria-label="Slack management">
      <button aria-current="page">Connection</button>
      <Link href="/system/messengers?provider=slack&view=people">People</Link>
      <Link href="/system/messengers?provider=slack&view=archive">Archive</Link>
    </nav>
    {error && <p role="alert" className={styles.error}>{error}</p>}
    {!workspaces && !error && <p role="status">Loading Slack workspaces…</p>}
    {workspaces?.length === 0 && <p>Slack connection setup is required.</p>}
    {workspaces && workspaces.length > 1 && <label>Workspace{" "}
      <select value={selectedId} onChange={(event) => { setSelectedId(event.target.value); setError(""); }}>
        {workspaces.map((workspace) =>
          <option key={workspace.workspace_id} value={workspace.workspace_id}>{workspace.workspace_name}</option>)}
      </select>
    </label>}
    {selected && <SlackWorkspace key={selected.workspace_id} initial={selected} />}
  </section>;
}
