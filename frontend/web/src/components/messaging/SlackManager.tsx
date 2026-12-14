"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import SourcePicker, { MessagingSource } from "./SourcePicker";
import styles from "./messaging.module.css";

type Connection = {
  configured: boolean;
  enabled: boolean;
  state?: string;
  workspace_name?: string;
  discovery_complete?: boolean;
  last_error?: string | null;
  last_sync_at?: string | null;
};

const basePath = "/messaging/slack";

export default function SlackManager() {
  const [connection, setConnection] = useState<Connection | null>(null);
  const [sources, setSources] = useState<MessagingSource[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const revision = useRef(0);

  const load = useCallback(async () => {
    const version = ++revision.current;
    try {
      const status = await api.get<Connection>(`${basePath}/connection`);
      const result = status.enabled
        ? await api.get<{ sources: MessagingSource[] }>(`${basePath}/sources`)
        : { sources: [] };
      if (revision.current !== version) return;
      setConnection(status);
      setSources(result.sources);
    } catch {
      if (revision.current === version) setError("Could not load Slack conversations. Please try again.");
    }
  }, []);

  useEffect(() => {
    if (new URLSearchParams(window.location.search).has("error")) {
      setError("Could not connect Slack. Check your workspace and permissions, then try again.");
    }
    void load();
    return () => { revision.current += 1; };
  }, [load]);

  useEffect(() => {
    if (!connection?.enabled || busy) return;
    const timer = window.setInterval(() => { void load(); }, 5000);
    return () => window.clearInterval(timer);
  }, [connection?.enabled, busy, load]);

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

  const needsReconnect = connection?.state === "attention";
  return <section className={styles.page}>
    <header className={styles.header}>
      <div><h1>Messengers</h1><p className={styles.muted}>Connect your conversations to your personal archive.</p></div>
      <span className={styles.status}>{needsReconnect ? "Reconnect required" : connection?.enabled ? "Connected" : connection ? "Disconnected" : "Loading…"}</span>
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
    <section className={styles.panel}>
      <div className={styles.row}>
        <div><h2>Slack</h2><p className={styles.muted}>{connection?.workspace_name || "Connect your workspace to choose conversations."}</p></div>
        {connection?.configured && (!connection.enabled || needsReconnect) &&
          <a className={styles.actionLink} href="/api/slack/connect">{needsReconnect ? "Reconnect Slack" : "Connect Slack"}</a>}
        {connection?.enabled &&
          <button disabled={busy} onClick={() => void update(() => api.delete(`${basePath}/connection`), "Could not disconnect Slack.")}>
            Disconnect
          </button>}
      </div>
      {connection && !connection.configured && <p>Slack connection setup is required.</p>}
      {connection?.enabled && <>
        <hr />
        <div className={styles.row}>
          <div><h2>Conversations</h2><p className={styles.muted}>Choose the channels and direct messages to sync.</p></div>
          <button disabled={busy || needsReconnect}
            onClick={() => void update(() => api.post(`${basePath}/refresh`), "Could not refresh Slack conversations.")}>
            Refresh conversations
          </button>
        </div>
        {!connection.discovery_complete && !needsReconnect && <p role="status">Finding Slack conversations…</p>}
        {connection.last_error && !needsReconnect && <p role="status">Slack sync is delayed. It will retry automatically.</p>}
        {connection.last_sync_at && <p className={styles.muted}>Last synced {new Date(connection.last_sync_at).toLocaleString()}</p>}
        {(sources.length > 0 || connection.discovery_complete) && <SourcePicker sources={sources} busy={busy || needsReconnect}
          onSelect={(source_key, selected) =>
            void update(() => api.put(`${basePath}/sources`, { source_key, selected }), "Could not update this conversation.")} />}
      </>}
    </section>
  </section>;
}
