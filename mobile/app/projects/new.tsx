import React from 'react';
import { useRouter, type Href } from 'expo-router';
import { Alert } from 'react-native';

import { apiFetch } from '@/api/client';
import { ProjectEditor, ProjectScreen } from '@/components/projects/ProjectScreen';
import { projectsPath, type ProjectStatus } from '@/components/projects/data';

export default function NewProjectPage() {
  const router = useRouter();
  const [busy, setBusy] = React.useState(false);
  async function create(title: string, description: string, goal: string, status: ProjectStatus) {
    if (busy) return;
    setBusy(true);
    try {
      const result = await apiFetch(projectsPath, {
        method: 'POST',
        body: JSON.stringify({ title, description, goal, status }),
      });
      router.replace(('/projects/' + encodeURIComponent(result.project_id)) as Href);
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
    <ProjectScreen title="New project">
      <ProjectEditor
        submitLabel="Create project"
        busy={busy}
        onSave={create}
        onCancel={() => router.back()}
      />
    </ProjectScreen>
  );
}
