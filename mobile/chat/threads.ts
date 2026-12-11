import { apiFetch } from '@/api/client';
import type { GeneratedFile } from '@/chat/generatedFiles';
import type { LinkedItem } from '@/chat/linkedItems';
import type { UiDirectives } from './uiDirectives';

import { StoredChatSession } from './session';

export type CommandResult = {
  type: string;
  [key: string]: unknown;
};

export type ChatReplyError = {
  code: string;
  run_id?: string;
};

export type ThreadMessage = {
  message_id: number;
  role: 'user' | 'assistant' | 'system';
  content: string;
  metadata?: {
    command_result?: CommandResult;
    ui_directives?: UiDirectives;
    linked_items?: LinkedItem[];
    generated_files?: GeneratedFile[];
    chat_error?: ChatReplyError;
    [key: string]: unknown;
  } | null;
  created_at: string;
};

export type MainSession = {
  thread_id?: string | null;
  thread_title?: string | null;
  is_new_session: boolean;
  pending_event_id?: string | null;
  messages: ThreadMessage[];
};

export type ThreadSummary = {
  id: string;
  title?: string | null;
  created_at: string;
  updated_at: string;
  last_message_preview?: string | null;
  matched_message_preview?: string | null;
  matched_message_id?: number | null;
};

export type ThreadDetail = ThreadSummary & {
  pending_event_id?: string | null;
  messages: ThreadMessage[];
};

export type CommandResolvedStatus = 'created' | 'cancelled' | 'updated';

export type CommandResolvedMeta = {
  status: CommandResolvedStatus;
  label?: string;
};

export type MessageMediaAttachment = {
  attachment_id?: string;
  file_name?: string | null;
  mime_type?: string | null;
  source?: string | null;
  captured_at?: string | null;
  width?: number | null;
  height?: number | null;
  uri?: string | null;
};

export type ChatMessage = {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  metadata?: {
    command_result?: CommandResult;
    ui_directives?: UiDirectives;
    linked_items?: LinkedItem[];
    generated_files?: GeneratedFile[];
    command_resolved?: CommandResolvedMeta;
    media_attachments?: MessageMediaAttachment[];
    chat_error?: ChatReplyError;
  };
};

type RestoreResult = {
  threadId: string | null;
  threadTitle?: string | null;
  pendingEventId: string | null;
  messages: ChatMessage[];
};

const COMMAND_THREAD_PREFIX = 'Command: /';

function mapThreadMessage(msg: ThreadMessage): ChatMessage {
  const meta = msg.metadata ?? undefined;
  return {
    id: `${msg.message_id}`,
    role: msg.role === 'system' ? 'assistant' : msg.role,
    content: msg.content,
    metadata: meta
      ? {
          command_result: meta.command_result,
          ui_directives: meta.ui_directives,
          linked_items: Array.isArray(meta.linked_items)
            ? (meta.linked_items as LinkedItem[])
            : undefined,
          generated_files: Array.isArray(meta.generated_files)
            ? (meta.generated_files as GeneratedFile[])
            : undefined,
          command_resolved: meta.command_resolved as CommandResolvedMeta | undefined,
          chat_error: meta.chat_error,
          media_attachments: Array.isArray(meta.media_attachments)
            ? (meta.media_attachments as MessageMediaAttachment[])
            : undefined,
        }
      : undefined,
  };
}

function visibleThreadMessages(messages: ThreadMessage[] | null | undefined): ChatMessage[] {
  return (messages ?? [])
    .filter((message) => message.role !== 'system' || message.metadata?.chat_error)
    .map(mapThreadMessage);
}

function sortThreadsByUpdatedAtDesc<T extends { updated_at: string; created_at: string }>(
  threads: T[],
): T[] {
  return [...threads].sort(
    (a, b) =>
      new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime() ||
      new Date(b.created_at).getTime() - new Date(a.created_at).getTime(),
  );
}

export function isCommandThread(thread: Pick<ThreadSummary, 'title'>): boolean {
  return (thread.title || '').trim().startsWith(COMMAND_THREAD_PREFIX);
}

export async function listNonCommandThreads(
  token: string,
  query?: string,
): Promise<ThreadSummary[]> {
  const normalizedQuery = String(query || '').trim();
  const endpoint = normalizedQuery
    ? `/mobile/threads?q=${encodeURIComponent(normalizedQuery)}`
    : '/mobile/threads';
  const threads = (await apiFetch(endpoint, { token })) as ThreadSummary[];
  return sortThreadsByUpdatedAtDesc((threads || []).filter((thread) => !isCommandThread(thread)));
}

export async function deleteThread(token: string, threadId: string): Promise<void> {
  await apiFetch(`/mobile/threads/${encodeURIComponent(threadId)}`, {
    method: 'DELETE',
    token,
  });
}

export async function regenerateThreadTitle(
  token: string,
  threadId: string,
): Promise<ThreadSummary> {
  return (await apiFetch(`/mobile/threads/${encodeURIComponent(threadId)}/regenerate-title`, {
    method: 'POST',
    token,
  })) as ThreadSummary;
}

export async function loadThreadHistory(
  token: string,
  threadId: string,
  signal?: AbortSignal,
): Promise<RestoreResult> {
  const thread = (await apiFetch(`/mobile/threads/${encodeURIComponent(threadId)}`, {
    token,
    signal,
    cache: 'no-store',
  })) as ThreadDetail;

  return {
    threadId: thread.id,
    threadTitle: thread.title ?? null,
    pendingEventId: thread.pending_event_id ?? null,
    messages: visibleThreadMessages(thread.messages),
  };
}

export async function restoreChatHistory(
  token: string,
  storedSession: StoredChatSession | null,
  options?: {
    preferStoredThread?: boolean;
    signal?: AbortSignal;
  },
): Promise<RestoreResult> {
  const preferStoredThread = options?.preferStoredThread === true;

  if (preferStoredThread && storedSession?.threadId) {
    try {
      const restored = await loadThreadHistory(token, storedSession.threadId, options?.signal);
      return {
        ...restored,
        pendingEventId: storedSession.pendingEventId ?? null,
      };
    } catch {
      // Fall back to main-session restore when the exact thread is unavailable.
    }
  }

  const mainSession = (await apiFetch('/mobile/main-session', {
    token,
    signal: options?.signal,
    cache: 'no-store',
  })) as MainSession;

  const threadId = mainSession.thread_id ?? null;
  const resolvedPendingEventId = mainSession.pending_event_id ?? null;

  const messages = visibleThreadMessages(mainSession.messages);

  return {
    threadId,
    threadTitle: mainSession.thread_title ?? null,
    pendingEventId:
      resolvedPendingEventId ??
      (threadId && storedSession?.threadId === threadId
        ? (storedSession?.pendingEventId ?? null)
        : null),
    messages,
  };
}
