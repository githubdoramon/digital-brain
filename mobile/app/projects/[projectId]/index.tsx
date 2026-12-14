import React from 'react';
import { useFocusEffect } from '@react-navigation/native';
import { useLocalSearchParams, useRouter, type Href } from 'expo-router';
import { Alert, Linking, Text, TextInput, View } from 'react-native';

import { apiFetch } from '@/api/client';
import { AppPressable } from '@/components/AppPressable';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import { ProjectEditor, ProjectScreen, styles } from '@/components/projects/ProjectScreen';
import {
  PROJECT_STATUSES,
  type Project,
  type ProjectRecord,
  type RecordKind,
  projectsPath,
  useProjectPage,
} from '@/components/projects/data';
import { theme } from '@/theme';

const labels: Record<RecordKind, string> = {
  task: 'Tasks',
  contact: 'Contributors',
  event: 'Events',
  document: 'Documents',
  thread: 'Brain chats',
  conversation: 'Messenger chats',
};
const recordRoutes = {
  task: '/todos/',
  contact: '/contacts/',
  event: '/events/',
  document: '/documents/',
  thread: '/chat/',
};

function Records({ base, archived }: { base: string; archived: boolean }) {
  const router = useRouter();
  const [adding, setAdding] = React.useState(false);
  const [kind, setKind] = React.useState<RecordKind>('event');
  const [query, setQuery] = React.useState('');
  const [search, setSearch] = React.useState('');
  const [saving, setSaving] = React.useState(false);
  const operationKeys = React.useRef(new Map<string, string>());
  const [notice, setNotice] = React.useState('');
  React.useEffect(() => {
    const timer = setTimeout(() => setSearch(query.trim()), 220);
    return () => clearTimeout(timer);
  }, [query]);
  const choosing = adding && !archived;
  const params = choosing
    ? '?candidates=true&kind=' + kind + '&q=' + encodeURIComponent(search)
    : '';
  const page = useProjectPage<ProjectRecord>(base + '/records' + params, 'records');
  async function change(record: ProjectRecord, add: boolean) {
    if (saving) return;
    setSaving(true);
    const episode = !add && record.membership_id != null
      ? '&membership_id=' + record.membership_id + '&membership_version=' + record.membership_version
      : '';
    const key = JSON.stringify([base, record.kind, record.record_id, add, episode]);
    const operationId = operationKeys.current.get(key) ?? (Date.now().toString(36) + Math.random().toString(36).slice(2));
    operationKeys.current.set(key, operationId);
    try {
      await apiFetch(
        base + '/links?kind=' + record.kind + '&record_id=' + encodeURIComponent(record.record_id) + episode + '&operation_id=' + operationId,
        { method: add ? 'PUT' : 'DELETE' },
      );
      operationKeys.current.delete(key);
      setNotice((add ? 'Linked ' : 'Unlinked ') + record.title + '.');
      page.refresh();
    } catch {
      Alert.alert('Could not change this link', 'Please refresh the project and try again.');
    } finally {
      setSaving(false);
    }
  }
  function open(record: ProjectRecord) {
    if (record.kind === 'conversation') {
      if (record.source_link)
        void Linking.openURL(record.source_link.url).catch(() =>
          Alert.alert('Could not open conversation'),
        );
    } else router.push((recordRoutes[record.kind] + encodeURIComponent(record.record_id)) as Href);
  }
  function unlink(record: ProjectRecord) {
    Alert.alert('Unlink this record?', record.title, [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Unlink', onPress: () => void change(record, false) },
    ]);
  }
  return (
    <>
      <View style={styles.actions}>
        <Text style={[styles.title, { flexGrow: 1 }]}>
          {choosing ? 'Link records' : 'Linked records'}
        </Text>
        {!archived && (
          <Button
            label={choosing ? 'Done' : 'Link records'}
            variant="secondary"
            disabled={saving}
            onPress={() => {
              setAdding(!choosing);
              setNotice('');
            }}
          />
        )}
      </View>
      {choosing && (
        <>
          <View style={styles.actions}>
            {(Object.keys(labels) as RecordKind[]).map((key) => (
              <AppPressable
                key={key}
                accessibilityRole="button"
                accessibilityState={{ selected: key === kind }}
                onPress={() => {
                  setKind(key);
                  setQuery('');
                  setSearch('');
                  setNotice('');
                }}
                style={[styles.chip, key === kind && styles.selected]}
              >
                <Text style={styles.body}>{labels[key]}</Text>
              </AppPressable>
            ))}
          </View>
          <TextInput
            accessibilityLabel="Search records"
            placeholder={'Search ' + labels[kind].toLowerCase()}
            placeholderTextColor={theme.colors.mutedInk}
            style={styles.input}
            value={query}
            onChangeText={setQuery}
            maxLength={200}
            returnKeyType="search"
          />
        </>
      )}
      {notice ? (
        <Text accessibilityLiveRegion="polite" style={styles.body}>
          {notice}
        </Text>
      ) : null}
      {page.items.map((record) => {
        const name =
          record.provider === 'whatsapp'
            ? 'WhatsApp'
            : record.provider === 'telegram'
              ? 'Telegram'
              : record.provider === 'teams'
                ? 'Teams'
                : record.provider === 'slack'
                  ? 'Slack'
                  : {
                    contact: 'Contact',
                    task: 'Task',
                    event: 'Event',
                    document: 'Document',
                    thread: 'Brain chat',
                    conversation: 'Conversation',
                  }[record.kind];
        const canOpen = record.kind !== 'conversation' || Boolean(record.source_link);
        return (
          <Card key={record.kind + ':' + record.record_id} style={styles.card}>
            <Text style={styles.body}>
              {name}
              {record.record_date ? ' · ' + new Date(record.record_date).toLocaleDateString() : ''}
            </Text>
            <Text style={styles.title}>{record.title}</Text>
            <View style={styles.actions}>
              {choosing ? (
                <Button
                  label="Link"
                  variant="secondary"
                  disabled={saving}
                  onPress={() => void change(record, true)}
                />
              ) : (
                <>
                  {canOpen && (
                    <Button
                      label={record.source_link?.label ?? 'Open'}
                      variant="secondary"
                      onPress={() => open(record)}
                    />
                  )}
                  {!archived && (
                    <Button
                      label="Unlink"
                      variant="clear"
                      disabled={saving}
                      onPress={() => unlink(record)}
                    />
                  )}
                </>
              )}
            </View>
          </Card>
        );
      })}
      {page.loading ? (
        <Text style={styles.body}>Loading records…</Text>
      ) : page.failed ? (
        <Button label="Retry loading records" variant="secondary" onPress={page.loadMore} />
      ) : page.more ? (
        <Button label="Show more records" variant="secondary" onPress={page.loadMore} />
      ) : !page.items.length ? (
        <Text style={styles.body}>
          {choosing ? 'No matching records available.' : 'No records linked yet.'}
        </Text>
      ) : null}
    </>
  );
}

export default function ProjectPage() {
  const router = useRouter();
  const { projectId } = useLocalSearchParams<{ projectId: string }>();
  const base = projectsPath + '/' + encodeURIComponent(projectId);
  const [project, setProject] = React.useState<Project | null>(null);
  const [failed, setFailed] = React.useState(false);
  const [editVersion, setEditVersion] = React.useState<number | null>(null);
  const [busy, setBusy] = React.useState(false);
  const read = React.useRef<AbortController | null>(null);
  const reload = React.useCallback(() => {
    read.current?.abort();
    const controller = new AbortController();
    read.current = controller;
    setFailed(false);
    apiFetch(base, { signal: controller.signal })
      .then((row) => {
        if (!controller.signal.aborted) setProject(row);
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setFailed(true);
          setProject(null);
        }
      });
  }, [base]);
  useFocusEffect(
    React.useCallback(() => {
      reload();
      return () => read.current?.abort();
    }, [reload]),
  );
  async function update(
    title: string,
    description: string,
    archived: boolean,
    goal = project?.goal ?? '',
    status = project?.status,
  ) {
    if (!project || busy) return;
    setBusy(true);
    try {
      setProject(
        await apiFetch(base, {
          method: 'PUT',
          body: JSON.stringify({
            title,
            description,
            goal,
            status,
            archived,
            version: editVersion ?? project.version,
          }),
        }),
      );
      setEditVersion(null);
    } catch (error) {
      if ((error as { status?: number }).status === 409) {
        Alert.alert('The project has changed', 'Reload its latest details before editing again.', [
          {
            text: 'Reload',
            onPress: () => {
              setEditVersion(null);
              reload();
            },
          },
        ]);
      } else if ((error as { status?: number }).status === 422) {
        Alert.alert('Choose another name', 'A project with this name already exists.');
      } else Alert.alert('Could not update project', 'Please try again.');
    } finally {
      setBusy(false);
    }
  }
  function changeArchive() {
    if (!project) return;
    if (project.archived) {
      void update(project.title, project.description, false);
      return;
    }
    Alert.alert('Archive this project?', 'You can find it under Archived and restore it later.', [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Archive', onPress: () => void update(project.title, project.description, true) },
    ]);
  }
  return (
    <ProjectScreen title="Project">
      {failed ? (
        <Button label="Retry loading project" onPress={reload} />
      ) : !project || project.project_id !== projectId ? (
        <Text style={styles.body}>Loading project…</Text>
      ) : (
        <>
          {editVersion !== null ? (
            <ProjectEditor
              title={project.title}
              goal={project.goal}
              status={project.status}
              description={project.description}
              submitLabel="Save changes"
              busy={busy}
              onSave={(title, description, goal, status) =>
                void update(title, description, project.archived, goal, status)
              }
              onCancel={() => setEditVersion(null)}
            />
          ) : (
            <Card style={styles.card}>
              <Text style={styles.title}>{project.title}</Text>
              <Text style={styles.body}>{PROJECT_STATUSES[project.status]}</Text>
              {project.goal ? (
                <View>
                  <Text style={styles.body}>Goal</Text>
                  <Text style={styles.title}>{project.goal}</Text>
                </View>
              ) : null}
              {project.description ? <Text style={styles.body}>{project.description}</Text> : null}
              <View style={styles.actions}>
                <Button
                  label="Project knowledge"
                  variant="secondary"
                  onPress={() =>
                    router.push({
                      pathname: '/knowledge/[entityRef]',
                      params: { entityRef: 'project:' + projectId, title: project.title },
                    })
                  }
                />
                {!project.archived && (
                  <Button
                    label="Edit project"
                    variant="secondary"
                    disabled={busy}
                    onPress={() => setEditVersion(project.version)}
                  />
                )}
                <Button
                  label={project.archived ? 'Restore project' : 'Archive'}
                  variant="clear"
                  disabled={busy}
                  onPress={changeArchive}
                />
              </View>
            </Card>
          )}
          <Records key={base} base={base} archived={project.archived} />
        </>
      )}
    </ProjectScreen>
  );
}
