import React from 'react';
import { useIsFocused } from '@react-navigation/native';
import { apiFetch } from '@/api/client';

export const projectsPath = '/mobile/intelligence/projects';
export const PROJECT_STATUSES = {
  planned: 'Planned',
  ongoing: 'Ongoing',
  done: 'Done',
  cancelled: 'Cancelled',
} as const;
export type ProjectStatus = keyof typeof PROJECT_STATUSES;
export type Project = {
  project_id: string;
  title: string;
  description: string;
  goal?: string;
  version: number;
  archived: boolean;
  status: ProjectStatus;
};
export type RecordKind = 'task' | 'event' | 'document' | 'thread' | 'conversation' | 'contact';
export type ProjectRecord = {
  membership_id?: number;
  membership_version?: number;
  kind: RecordKind;
  record_id: string;
  title: string;
  record_date?: string;
  provider?: string;
  source_link?: { url: string; label: string } | null;
};

export function useProjectPage<T>(path: string, field: 'projects' | 'records', enabled = true) {
  const focused = useIsFocused();
  const [page, setPage] = React.useState<{
    path: string;
    items: T[];
    more: boolean;
    loading: boolean;
    failed: boolean;
    refreshing: boolean;
  }>({
    path: '',
    refreshing: false,
    items: [],
    more: false,
    loading: true,
    failed: false,
  });
  const lastOffset = React.useRef(0);
  const controller = React.useRef<AbortController | null>(null);
  const load = React.useCallback(
    async (offset: number, refreshing = false) => {
      controller.current?.abort();
      const request = new AbortController();
      controller.current = request;
      lastOffset.current = offset;
      setPage((prev) => ({
        path,
        items: prev.path === path && (offset || refreshing) ? prev.items : [],
        refreshing,
        more: offset ? prev.more : false,
        loading: true,
        failed: false,
      }));
      const deadline = setTimeout(() => {
        if (controller.current !== request) return;
        controller.current = null;
        request.abort();
        setPage((prev) => ({ ...prev, loading: false, refreshing: false, failed: true }));
      }, 15000);
      try {
        const result = await apiFetch(
          path + (path.includes('?') ? '&' : '?') + 'offset=' + offset,
          { signal: request.signal },
        );
        if (!request.signal.aborted)
          setPage((prev) => ({
            path,
            items: [...(offset ? prev.items : []), ...result[field]],
            more: result.has_more,
            refreshing: false,
            loading: false,
            failed: false,
          }));
      } catch {
        if (!request.signal.aborted)
          setPage((prev) => ({ ...prev, loading: false, refreshing: false, failed: true }));
      } finally {
        clearTimeout(deadline);
        if (controller.current === request) controller.current = null;
      }
    },
    [path, field],
  );
  React.useEffect(() => {
    if (!focused || !enabled) return;
    void load(0);
    return () => controller.current?.abort();
  }, [focused, enabled, load]);
  return {
    ...page,
    items: page.path === path ? page.items : [],
    loading: page.path !== path || page.loading,
    refresh: () => load(0, true),
    loadMore: () => {
      if (page.path === path && !controller.current && (page.more || page.failed)) {
        void load(page.failed ? lastOffset.current : page.items.length);
      }
    },
  };
}
