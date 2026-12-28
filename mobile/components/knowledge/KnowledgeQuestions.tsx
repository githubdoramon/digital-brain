import React from 'react';
import { useFocusEffect } from '@react-navigation/native';
import { ActivityIndicator, Alert, StyleSheet, Text, View } from 'react-native';
import { apiFetch } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import { ContactPicker, type ContactPickerEntry } from '@/components/ContactPicker';
import { useAppNotice } from '@/hooks/useAppNotice';
import { theme } from '@/theme';

type Question = {
  source_id: string;
  part: number;
  key: string;
  version: string;
  source_total: number;
  source_position: number;
  statement: string;
  missing: string;
  kind: string;
  date: string;
  excerpt: string;
  contacts: (ContactPickerEntry & { selected: boolean })[];
};
type Page = { active: number; archived: number; offset: number; question: Question | null };
const kinds: Record<string, string> = {
  message: 'Message',
  event: 'Event',
  chat: 'Chat',
  document: 'Document',
  legacy_fact: 'Saved fact',
  contact_note: 'Contact note',
};

export function KnowledgeQuestions() {
  const { token } = useAuth();
  const { showError, showSuccess } = useAppNotice();
  const [open, setOpen] = React.useState(false);
  const [archived, setArchived] = React.useState(false);
  const [page, setPage] = React.useState<Page | null>(null);
  const [failed, setFailed] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [expanded, setExpanded] = React.useState(false);
  const [query, setQuery] = React.useState('');
  const [contacts, setContacts] = React.useState<ContactPickerEntry[]>([]);
  const [searchFailed, setSearchFailed] = React.useState(false);
  const generation = React.useRef(0);

  const load = React.useCallback(
    async (offset: number, archive: boolean, countsOnly = false) => {
      const id = ++generation.current;
      setArchived(archive);
      setPage(null);
      setExpanded(false);
      setFailed(false);
      setQuery('');
      setBusy(false);
      try {
        const result = (await apiFetch(
          `/mobile/knowledge/questions?offset=${offset}&archived=${archive}&counts_only=${countsOnly}`,
          { token },
        )) as Page;
        if (id === generation.current) setPage(result);
      } catch {
        if (id === generation.current) setFailed(true);
      }
    },
    [token],
  );

  useFocusEffect(
    React.useCallback(() => {
      setOpen(false);
      void load(0, false, true);
      return () => {
        ++generation.current;
        setPage(null);
        setQuery('');
      };
    }, [load]),
  );

  React.useEffect(() => {
    let active = true;
    setContacts([]);
    setSearchFailed(false);
    if (!query.trim()) return;
    const timer = setTimeout(() => {
      void (
        apiFetch(
          `/mobile/contacts?include_relationships=false&query=${encodeURIComponent(query.trim())}`,
          { token },
        ) as Promise<{ contacts: ContactPickerEntry[] }>
      )
        .then((result) => {
          if (active) setContacts(result.contacts);
        })
        .catch(() => {
          if (active) setSearchFailed(true);
        });
    }, 300);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [query, token]);

  const q = page?.question;
  const total = page ? (archived ? page.archived : page.active) : 0;
  const id = generation.current;
  async function decide(action: 'confirm' | 'archive' | 'restore', person?: ContactPickerEntry) {
    if (!q || !page || busy || id !== generation.current) return;
    setBusy(true);
    try {
      await apiFetch('/mobile/knowledge/questions', {
        token,
        method: 'POST',
        body: JSON.stringify({
          action,
          source_id: q.source_id,
          part: q.part,
          key: q.key,
          version: q.version,
          contact_id: person?.contact_id,
          display_name: person?.display_name,
        }),
      });
      if (id !== generation.current) return;
      showSuccess(
        action === 'confirm'
          ? 'Answer saved. Your Brain will check the evidence.'
          : action === 'archive'
            ? 'Question archived.'
            : 'Question restored.',
      );
    } catch {
      if (id !== generation.current) return;
      showError('Could not save your answer. Check the latest question and try again.');
    }
    await load(page.offset, archived);
  }
  function choose(person: ContactPickerEntry) {
    if (busy) return;
    Alert.alert(
      `Choose ${person.display_name}?`,
      'This identifies the person for this question only. Your Brain will check the original source before saving a fact.',
      [
        { text: 'Cancel', style: 'cancel' },
        { text: 'Confirm', onPress: () => void decide('confirm', person) },
      ],
    );
  }
  if (!page && !open && !failed) return null;
  if (page && !page.active && !page.archived) return null;
  return (
    <Card style={{ padding: 18, gap: 12 }}>
      <Text style={styles.title}>Questions for you</Text>
      {failed ? (
        <Button
          label="Try loading questions again"
          variant="secondary"
          onPress={() => void load(0, archived)}
        />
      ) : !page ? (
        <ActivityIndicator />
      ) : !open ? (
        <Button
          label={
            page.active
              ? `Review questions (${page.active})`
              : `Archived questions (${page.archived})`
          }
          onPress={() => {
            setOpen(true);
            void load(0, !page.active);
          }}
        />
      ) : (
        <>
          <View style={styles.row}>
            <Button
              label={`Open (${page.active})`}
              variant={archived ? 'clear' : 'secondary'}
              disabled={busy}
              onPress={() => void load(0, false)}
            />
            <Button
              label={`Archived (${page.archived})`}
              variant={archived ? 'secondary' : 'clear'}
              disabled={busy}
              onPress={() => void load(0, true)}
            />
          </View>
          <Text style={styles.muted}>
            {archived
              ? 'Restore a question to answer it.'
              : 'Unanswered questions move to Archived after 90 days. You can restore them anytime.'}
          </Text>
          {total ? (
            <>
              <Text style={styles.muted}>
                Question {page.offset + 1} of {total}
              </Text>
              {q && q.source_total > 1 ? (
                <Text style={styles.muted}>
                  From this source · {q.source_position} of {q.source_total}
                </Text>
              ) : null}
              {q ? (
                <>
                  <Text style={styles.title}>{q.missing}</Text>
                  <Text style={styles.muted}>Possible meaning</Text>
                  <Text style={styles.body}>{q.statement}</Text>
                  <Text style={styles.muted}>
                    {kinds[q.kind] ?? 'Source'} · {new Date(q.date).toLocaleDateString()}
                  </Text>
                  {!!q.excerpt && (
                    <Text selectable style={styles.body}>
                      {expanded
                        ? q.excerpt
                        : q.excerpt.slice(0, 300) + (q.excerpt.length > 300 ? '…' : '')}
                    </Text>
                  )}
                  {q.excerpt.length > 300 && (
                    <Button
                      variant="clear"
                      label={expanded ? 'Show less' : 'Read more'}
                      onPress={() => setExpanded(!expanded)}
                    />
                  )}
                  {!archived && (
                    <>
                      <Text style={styles.muted}>
                        Choose a contact only if you know who was meant.
                      </Text>
                      {q.contacts.map((c) => (
                        <Button
                          variant="secondary"
                          key={c.contact_id}
                          disabled={busy}
                          label={c.display_name + (c.selected ? ' · Previously chosen' : '')}
                          onPress={() => choose(c)}
                        />
                      ))}
                      <ContactPicker
                        query={query}
                        onQueryChange={setQuery}
                        contacts={contacts}
                        onSelectContact={choose}
                        placeholder="Find another contact"
                      />
                      {searchFailed && (
                        <Text style={styles.muted}>Could not search contacts. Try again.</Text>
                      )}
                    </>
                  )}
                  {q.source_position < q.source_total &&
                  page.offset + q.source_total - q.source_position + 1 < total ? (
                    <Button
                      variant="clear"
                      disabled={busy}
                      label="Skip to next source"
                      onPress={() =>
                        void load(page.offset + q.source_total - q.source_position + 1, archived)
                      }
                    />
                  ) : null}
                  <Button
                    variant="clear"
                    disabled={busy}
                    label={archived ? 'Restore question' : 'Archive question'}
                    onPress={() => void decide(archived ? 'restore' : 'archive')}
                  />
                </>
              ) : (
                <Text style={styles.muted}>This source is no longer available.</Text>
              )}
              <View style={styles.row}>
                <Button
                  label="Previous"
                  variant="secondary"
                  disabled={busy || !page.offset}
                  onPress={() => void load(page.offset - 1, archived)}
                />
                <Button
                  label="Next"
                  variant="secondary"
                  disabled={busy || page.offset + 1 >= total}
                  onPress={() => void load(page.offset + 1, archived)}
                />
              </View>
            </>
          ) : (
            <Text style={styles.muted}>
              {archived ? 'No archived questions.' : 'No open questions.'}
            </Text>
          )}
          <Button
            variant="clear"
            label="Close questions"
            disabled={busy}
            onPress={() => {
              setOpen(false);
              setQuery('');
            }}
          />
        </>
      )}
    </Card>
  );
}

const styles = StyleSheet.create({
  title: { fontSize: 18, fontWeight: '600', color: theme.colors.ink },
  body: { fontSize: 16, lineHeight: 22, color: theme.colors.ink },
  muted: { fontSize: 14, color: theme.colors.mutedInk },
  row: { flexDirection: 'row', flexWrap: 'wrap', gap: 6, justifyContent: 'space-between' },
});
