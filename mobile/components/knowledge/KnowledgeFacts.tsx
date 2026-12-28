import React from 'react';
import { useFocusEffect } from '@react-navigation/native';
import { ActivityIndicator, Alert, Text, TextInput, View } from 'react-native';
import { apiFetch } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { ArchiveEvidence, type ArchiveSource } from '@/components/ArchiveEvidence';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import { useAppNotice } from '@/hooks/useAppNotice';
import { theme } from '@/theme';

type Fact = {
  knowledge_id: string;
  statement: string;
  category: string;
  inferred: boolean;
  manual: boolean;
  inference_reason?: string | null;
  status: string;
  evidence: ArchiveSource[];
};

async function readKnowledge<T>(
  path: string,
  token: string | null | undefined,
  signal: AbortSignal,
): Promise<T> {
  const request = new AbortController();
  const cancel = () => request.abort();
  signal.addEventListener('abort', cancel);
  const timeout = setTimeout(cancel, 30000);
  try {
    return await Promise.race([
      apiFetch(path, { token, signal: request.signal }) as Promise<T>,
      new Promise<never>((_, reject) => {
        request.signal.addEventListener('abort', () => reject(new Error('Cancelled')));
      }),
    ]);
  } finally {
    clearTimeout(timeout);
    signal.removeEventListener('abort', cancel);
  }
}

export function KnowledgeFacts({
  subject,
  query = '',
  profile = false,
  onChange,
}: {
  subject?: string;
  query?: string;
  profile?: boolean;
  onChange?: () => void;
}) {
  const { token } = useAuth();
  const { showError, showSuccess } = useAppNotice();
  const [facts, setFacts] = React.useState<Fact[]>([]);
  const [summary, setSummary] = React.useState<string | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [hasMore, setHasMore] = React.useState(false);
  const [editing, setEditing] = React.useState<string | null>(null);
  const [draft, setDraft] = React.useState('');
  const [saving, setSaving] = React.useState(false);
  const [conflicts, setConflicts] = React.useState(false);
  const [failed, setFailed] = React.useState(false);
  const factsRequest = React.useRef<AbortController | null>(null);
  const summaryRequest = React.useRef<AbortController | null>(null);
  const PAGE_SIZE = 30;
  const liveState = React.useRef({ editing, saving, failed, count: facts.length });
  liveState.current = { editing, saving, failed, count: facts.length };

  const load = React.useCallback(
    async (offset = 0, quiet = false) => {
      if (quiet && factsRequest.current) return;
      factsRequest.current?.abort();
      const current = new AbortController();
      factsRequest.current = current;
      if (!quiet) {
        setLoading(true);
        setFailed(false);
      }
      if (subject && !query && !conflicts && !offset && !(quiet && summaryRequest.current)) {
        summaryRequest.current?.abort();
        const overview = new AbortController();
        summaryRequest.current = overview;
        void readKnowledge<{ summary: string | null }>(
          `/mobile/knowledge/summary?subject=${encodeURIComponent(subject)}`,
          token,
          overview.signal,
        )
          .then((description) => {
            if (!overview.signal.aborted) setSummary(description.summary);
          })
          .catch(() => {
            // The overview is optional. Keep the last successful one until refresh.
          })
          .finally(() => {
            if (summaryRequest.current === overview) summaryRequest.current = null;
          });
      }
      const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
      if (subject) params.set('subject', subject);
      if (conflicts) params.set('conflicts_only', 'true');
      if (profile) params.set('profile', 'true');
      if (query.trim()) params.set('query', query.trim());
      try {
        const result = await readKnowledge<{ knowledge: Fact[] }>(
          `/mobile/knowledge?${params}`,
          token,
          current.signal,
        );
        if (current.signal.aborted) return;
        setFacts((previous) => (offset ? [...previous, ...result.knowledge] : result.knowledge));
        setHasMore(result.knowledge.length === PAGE_SIZE);
      } catch {
        if (!current.signal.aborted && !quiet) setFailed(true);
      } finally {
        if (factsRequest.current === current) {
          factsRequest.current = null;
          setLoading(false);
        }
      }
    },
    [profile, query, subject, token, conflicts],
  );

  useFocusEffect(
    React.useCallback(() => {
      setFacts([]);
      setHasMore(false);
      setSummary(null);
      setEditing(null);
      void load();
      const timer = setInterval(() => {
        if (
          !liveState.current.failed &&
          !liveState.current.editing &&
          !liveState.current.saving &&
          liveState.current.count <= PAGE_SIZE
        )
          void load(0, true);
      }, 10000);
      return () => {
        clearInterval(timer);
        factsRequest.current?.abort();
        factsRequest.current = null;
        summaryRequest.current?.abort();
        summaryRequest.current = null;
      };
    }, [load]),
  );

  const promote = (fact: Fact) =>
    Alert.alert('Always follow this instruction?', fact.statement, [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Make instruction',
        onPress: async () => {
          setSaving(true);
          try {
            await apiFetch('/mobile/rules', {
              token,
              method: 'POST',
              body: JSON.stringify({ knowledge_id: fact.knowledge_id, content: fact.statement }),
            });
            onChange?.();
            showSuccess('Added to your instructions.');
          } catch {
            showError('Could not make this an instruction. Refresh and review the fact.');
          } finally {
            setSaving(false);
          }
        },
      },
    ]);

  const remove = (fact: Fact) =>
    Alert.alert('Delete fact?', 'Remove this from what your Brain remembers.', [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Delete',
        style: 'destructive',
        onPress: async () => {
          setSaving(true);
          try {
            await apiFetch(`/mobile/knowledge/${encodeURIComponent(fact.knowledge_id)}`, {
              token,
              method: 'DELETE',
            });
            setSummary(null);
            setEditing(null);
            await load();
            showSuccess('Fact deleted.');
          } catch {
            showError('Could not delete this fact.');
          } finally {
            setSaving(false);
          }
        },
      },
    ]);

  const save = async (fact: Fact) => {
    if (draft.trim().length < 3) return;
    setSaving(true);
    try {
      await apiFetch(`/mobile/knowledge/${encodeURIComponent(fact.knowledge_id)}`, {
        token,
        method: 'PATCH',
        body: JSON.stringify({ statement: draft.trim() }),
      });
      setSummary(null);
      setEditing(null);
      await load();
      showSuccess('Correction saved.');
    } catch {
      showError('Could not save this correction.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <View style={{ gap: 14 }}>
      {profile ? (
        <Text style={{ color: theme.colors.ink, fontSize: 18, fontWeight: '600' }}>
          Learned facts
        </Text>
      ) : null}
      {profile ? (
        <Button
          variant="secondary"
          disabled={saving || !!editing}
          label={conflicts ? 'Show all facts' : 'Review conflicting facts'}
          onPress={() => setConflicts((value) => !value)}
        />
      ) : null}
      {summary && !query && !conflicts ? (
        <Card style={{ padding: 20, gap: 8 }}>
          <Text style={{ color: theme.colors.teal, fontSize: 13, fontWeight: '700' }}>
            OVERVIEW
          </Text>
          <Text style={{ color: theme.colors.ink, fontSize: 17, lineHeight: 25 }}>{summary}</Text>
        </Card>
      ) : null}
      {loading ? <ActivityIndicator color={theme.colors.teal} /> : null}
      {failed ? (
        <Text style={{ color: theme.colors.ink }}>
          Could not load facts. Tap Refresh to try again.
        </Text>
      ) : null}
      {!loading && !failed && facts.length === 0 ? (
        <Card style={{ padding: 22 }}>
          <Text style={{ color: theme.colors.ink, fontSize: 17 }}>
            {conflicts ? 'No conflicting facts found' : 'No facts here yet'}
          </Text>
          <Text style={{ color: theme.colors.mutedInk, marginTop: 8 }}>
            {query
              ? 'Try a different search.'
              : conflicts
                ? 'Show all facts to see your other memories.'
                : 'Things your Brain learns will appear here.'}
          </Text>
        </Card>
      ) : null}
      {facts.map((fact) => (
        <Card key={fact.knowledge_id} style={{ padding: 20, gap: 12 }}>
          <Text style={{ color: theme.colors.teal, fontSize: 12, fontWeight: '600' }}>
            {fact.manual ? 'Edited by you' : fact.inferred ? 'Inferred' : 'Learned'} ·{' '}
            {fact.category.replace(/_/g, ' ')}
            {fact.status === 'historical'
              ? ' · Historical'
              : fact.status === 'uncertain'
                ? ' · Uncertain'
                : fact.status === 'conflicted'
                  ? ' · Conflicting information'
                  : ''}
          </Text>
          {editing === fact.knowledge_id ? (
            <TextInput
              value={draft}
              onChangeText={setDraft}
              multiline
              autoFocus
              accessibilityLabel="Edit fact"
              style={{
                color: theme.colors.ink,
                fontSize: 17,
                lineHeight: 25,
                minHeight: 80,
                borderWidth: 1,
                borderColor: theme.colors.teal,
                borderRadius: 12,
                padding: 12,
              }}
            />
          ) : (
            <Text style={{ color: theme.colors.ink, fontSize: 17, lineHeight: 25 }}>
              {fact.statement}
            </Text>
          )}
          {fact.inferred && fact.inference_reason ? (
            <Text style={{ color: theme.colors.mutedInk, lineHeight: 20 }}>
              {fact.inference_reason}
            </Text>
          ) : null}
          <ArchiveEvidence sources={fact.evidence} />
          <View style={{ flexDirection: 'row', gap: 10, flexWrap: 'wrap' }}>
            {editing === fact.knowledge_id ? (
              <>
                <Button
                  label="Save correction"
                  disabled={saving || draft.trim().length < 3}
                  onPress={() => void save(fact)}
                />
                <Button
                  label="Cancel"
                  variant="secondary"
                  disabled={saving}
                  onPress={() => setEditing(null)}
                />
              </>
            ) : (
              <Button
                label="Edit"
                variant="secondary"
                disabled={saving}
                onPress={() => {
                  setEditing(fact.knowledge_id);
                  setDraft(fact.statement);
                }}
              />
            )}
            {profile && !editing && fact.status === 'current' ? (
              <Button
                label="Make instruction"
                variant="secondary"
                disabled={saving}
                onPress={() => promote(fact)}
              />
            ) : null}
            <Button
              label="Delete"
              variant="secondary"
              disabled={saving}
              onPress={() => remove(fact)}
            />
          </View>
        </Card>
      ))}
      {hasMore ? (
        <Button
          label="Load more"
          variant="secondary"
          disabled={loading}
          onPress={() => void load(facts.length)}
        />
      ) : null}
      <Button
        label="Refresh"
        variant="secondary"
        disabled={loading || saving}
        onPress={() => void load()}
      />
    </View>
  );
}
