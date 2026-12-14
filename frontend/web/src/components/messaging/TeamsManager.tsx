"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import SourcePicker, { MessagingSource } from "./SourcePicker";
import styles from "./messaging.module.css";

type Connection = { enabled: boolean; connected_email?: string; last_error?: string | null; last_sync_at?: string | null };

export default function TeamsManager() {
  const [connection, setConnection] = useState<Connection | null>(null);
  const [sources, setSources] = useState<MessagingSource[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const load = useCallback(async (refresh = false) => {
    setBusy(true);
    setError("");
    try {
      const status = await api.get<Connection>("/messaging/teams/connection");
      setConnection(status);
      if (status.enabled) {
        const result = await api.get<{ sources: MessagingSource[]; complete: boolean }>(`/messaging/teams/sources${refresh ? "?refresh=true" : ""}`);
        setSources(result.sources);
        if (!result.complete) setError("Some teams could not be loaded. Your existing selections have been kept.");
      }
    } catch { setError("Could not load Teams conversations. Please try again."); }
    finally { setBusy(false); }
  }, []);
  useEffect(() => {
    const authorizationFailed = new URLSearchParams(window.location.search).has("error");
    void load(true).then(() => {
      if (authorizationFailed) setError("Could not connect Teams. Check the account and permissions, then try again.");
    });
  }, [load]);
  const select = async (source_key: string, selected: boolean) => {
    setBusy(true);
    setError("");
    try {
      await api.put("/messaging/teams/sources", { source_key, selected });
      setSources((current) => current.map((source) => source.source_key === source_key ? { ...source, selected } : source));
    } catch { setError("Could not update this conversation. Please try again."); }
    finally { setBusy(false); }
  };
  const disconnect = async () => {
    setBusy(true);
    try { await api.delete("/messaging/teams/connection"); setConnection({ enabled: false }); setSources([]); }
    catch { setError("Could not disconnect Teams. Please try again."); }
    finally { setBusy(false); }
  };
  return <section className={styles.page}>
    <header className={styles.header}><div><p className={styles.eyebrow}>CONVERSATIONS & PEOPLE</p><h1>Messengers</h1>
      <p className={styles.muted}>Connect your conversations to your personal archive.</p></div>
      <span className={styles.status}>{connection?.enabled ? "Connected" : connection ? "Disconnected" : "Loading…"}</span></header>
    <nav className={styles.providers} aria-label="Messenger">
      <Link href="/system/messengers?provider=whatsapp">WhatsApp</Link>
      <Link href="/system/messengers?provider=telegram">Telegram</Link>
      <Link href="/system/messengers?provider=teams" aria-current="page">Teams</Link>
      <Link href="/system/messengers?provider=slack">Slack</Link>
    </nav>
    {connection?.enabled && <nav className={styles.tabs} aria-label="Teams management">
      <button aria-current="page">Connection</button>
      <Link href="/system/messengers?provider=teams&view=people">People</Link>
      <Link href="/system/messengers?provider=teams&view=archive">Archive</Link>
    </nav>}
    {error && <p role="alert" className={styles.error}>{error}</p>}
    <section className={styles.panel}>
      <div className={styles.row}><div><h2>Microsoft Teams</h2>
        <p className={styles.muted}>{connection?.enabled ? connection.connected_email : "Connect your work account to choose conversations."}</p></div>
        {connection?.enabled ? <button disabled={busy} onClick={() => void disconnect()}>Disconnect</button> : <a className={styles.actionLink} href="/api/teams/connect">Connect Teams</a>}
      </div>
      {connection?.enabled && <><hr /><div className={styles.row}><div><h2>Conversations</h2>
        <p className={styles.muted}>Individual and group chats are included automatically. Choose which channels and meeting chats to include.</p></div>
        <button disabled={busy} onClick={() => void load(true)}>Refresh conversations</button></div>
        {connection.last_error && <p role="alert" className={styles.error}>Teams sync needs attention. Try reconnecting your account.</p>}
        {(sources.length > 0 || (!busy && !error)) && <SourcePicker sources={sources} onSelect={(key, selected) => void select(key, selected)} busy={busy} />}
      </>}
    </section>
  </section>;
}
