"use client";
import { useState } from "react";
import Link from "next/link";
import { api } from "@/lib/api";
import s from "./feedback/feedback.module.css";

export const reasons: Record<string, string> = {
  useful: "Useful",
  already_done: "Already handled",
  duplicate: "Duplicate",
  not_mine: "Someone else’s responsibility",
  wrong_subject: "Wrong project or person",
  wrong_details: "Wrong details",
  wrong_voice: "Wrong voice or audience",
  timing: "Wrong timing",
  unfinished: "Suggested work instead of doing it",
  missed_context: "Missed existing evidence or work",
  wrong_research: "Researched the wrong question",
  monitor_noise: "Monitoring was noisy",
  too_verbose: "Too long",
  irrelevant: "Unnecessary",
  missed: "Missed an opportunity",
  other: "Other",
  not_task: "Not a task",
};

type Target = {
  kind: "subject" | "work" | "activity" | "visit";
  target: string;
  trial?: string;
  version: string | number;
};
export function Feedback(
  props: Target | { kind: "missed"; onSaved: (id: number) => void },
) {
  const [miss, setMiss] = useState("missed_work");
  const missing = props.kind === "missed";
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [note, setNote] = useState("");
  const [expected, setExpected] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState<number>();
  async function save() {
    setBusy(true);
    setError("");
    try {
      const data = await api.post<{ id: number }>(
        "/feedback",
        missing
          ? { kind: miss, expected, note }
          : {
              ...props,
              version: String(props.version),
              reason,
              note,
              expected,
            },
      );
      if (missing) props.onSaved(data.id);
      else setSaved(data.id);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Couldn’t save feedback. Try again.",
      );
    } finally {
      setBusy(false);
    }
  }
  if (saved)
    return (
      <p role="status">
        Feedback saved.{" "}
        <Link className={s.link} href={"/proactive/feedback?case=" + saved}>
          Review feedback
        </Link>
      </p>
    );
  return (
    <div className={s.inline}>
      <button
        className={s.toggle}
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        {open ? "Close feedback" : missing ? "Report a miss" : "Give feedback"}
      </button>
      {open && (
        <div className={s.form}>
          {missing ? (
            <label>
              What did Brain miss?
              <select value={miss} onChange={(e) => setMiss(e.target.value)}>
                <option value="missed_work">Proactive work</option>
                <option value="missed_task">A task</option>
                <option value="missed_event">An event</option>
              </select>
            </label>
          ) : (
            <label>
              How did Brain do?
              <select
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              >
                <option value="">Choose a reason (optional)</option>
                {Object.entries(reasons)
                  .filter(([k]) => k !== "not_task")
                  .map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
              </select>
            </label>
          )}
          <label>
            {missing ? "Where did you notice it?" : "What stood out?"}
            <textarea
              value={note}
              onChange={(e) => setNote(e.target.value)}
              maxLength={4000}
              rows={2}
              placeholder={
                missing
                  ? "For example, the meeting or conversation and when it happened."
                  : "What did Brain get right or miss?"
              }
            />
          </label>
          <label>
            What should Brain have done?
            <textarea
              value={expected}
              onChange={(e) => setExpected(e.target.value)}
              maxLength={12000}
              rows={2}
              placeholder="Describe the next step or paste your version."
            />
          </label>
          <small>
            {missing
              ? "This saves your feedback without creating anything on your behalf."
              : "Feedback leaves this item unchanged."}
          </small>
          {error && <p role="alert">{error}</p>}
          <button
            type="button"
            disabled={
              busy ||
              (missing
                ? !expected.trim()
                : !(reason || note.trim() || expected.trim()))
            }
            onClick={save}
          >
            {busy ? "Saving…" : "Save feedback"}
          </button>
        </div>
      )}
    </div>
  );
}
