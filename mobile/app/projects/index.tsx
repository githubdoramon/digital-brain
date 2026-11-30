import React from 'react';
import { useRouter, type Href } from 'expo-router';
import { Alert, Text, View } from 'react-native';

import { apiFetch } from '@/api/client';
import { AppPressable } from '@/components/AppPressable';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import { ProjectEditor, ProjectScreen, styles } from '@/components/projects/ProjectScreen';
import { type Project, projectsPath, useProjectPage } from '@/components/projects/data';

export default function ProjectsPage() {
  const router = useRouter();
  const [archived, setArchived] = React.useState(false);
  const [creating, setCreating] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const page = useProjectPage<Project>(projectsPath + '?archived=' + archived, 'projects');
  const open = (id: string) => router.push(('/projects/' + encodeURIComponent(id)) as Href);
  async function create(title: string, description: string, goal: string) {
    if (busy) return;
    setBusy(true);
    try {
      const result = await apiFetch(projectsPath, {
        method: 'POST',
        body: JSON.stringify({ title, description, goal }),
      });
      setCreating(false);
      setArchived(false);
      open(result.project_id);
    } catch (error) {
      Alert.alert(
        'Could not create project',
        (error as { status?: number }).status === 409
          ? 'A project with this name already exists.'
          : 'Please try again.',
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <ProjectScreen title="Projects">
      {creating ? (
        <ProjectEditor
          submitLabel="Create project"
          busy={busy}
          onSave={create}
          onCancel={() => setCreating(false)}
        />
      ) : (
        <Button label="New project" onPress={() => setCreating(true)} />
      )}
      <View style={styles.actions}>
        {[false, true].map((value) => (
          <AppPressable
            key={String(value)}
            accessibilityRole="button"
            accessibilityState={{ selected: archived === value }}
            style={[styles.chip, archived === value && styles.selected]}
            onPress={() => setArchived(value)}
          >
            <Text style={styles.body}>{value ? 'Archived' : 'Active'}</Text>
          </AppPressable>
        ))}
      </View>
      {page.items.map((project) => (
        <AppPressable
          key={project.project_id}
          accessibilityRole="button"
          onPress={() => open(project.project_id)}
        >
          <Card style={styles.card}>
            <Text style={styles.title}>{project.title}</Text>
            {project.goal || project.description ? (
              <Text numberOfLines={2} style={styles.body}>
                {project.goal || project.description}
              </Text>
            ) : null}
          </Card>
        </AppPressable>
      ))}
      {page.loading ? (
        <Text style={styles.body}>Loading projects…</Text>
      ) : page.failed ? (
        <Button label="Retry loading projects" variant="secondary" onPress={page.loadMore} />
      ) : page.more ? (
        <Button label="Show more projects" variant="secondary" onPress={page.loadMore} />
      ) : !page.items.length ? (
        <Text style={styles.body}>
          {archived ? 'No archived projects.' : 'No active projects yet.'}
        </Text>
      ) : null}
    </ProjectScreen>
  );
}
