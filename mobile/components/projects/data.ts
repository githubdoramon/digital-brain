import React from 'react';
import { useIsFocused } from '@react-navigation/native';
import { apiFetch } from '@/api/client';

export const projectsPath = '/mobile/intelligence/projects';
export type Project = {
  project_id: string;
  title: string;
  description: string;
  goal?: string;
  version: number;
  archived: boolean;
};
export type RecordKind = 'task' | 'event' | 'document' | 'thread' | 'conversation';
export type ProjectRecord = {
  kind: RecordKind;
  record_id: string;
  title: string;
  record_date?: string;
  provider?: string;
  source_link?: { url: string; label: string } | null;
};

export function useProjectPage<T>(path: string, field: 'projects' | 'records') {
  const focused = useIsFocused();
  const [revision, refresh] = React.useReducer((n) => n + 1, 0);
  const [page, setPage] = React.useState<{
    path: string;
    items: T[];
    more: boolean;
    loading: boolean;
    failed: boolean;
  }>({
    path: '',
    items: [],
    more: false,
    loading: true,
    failed: false,
  });
  const controller = React.useRef<AbortController | null>(null);
  const load = React.useCallback(
    async (offset: number) => {
      controller.current?.abort();
      const request = new AbortController();
      controller.current = request;
      setPage((prev) => ({
        path,
        items: offset ? prev.items : [],
        more: offset ? prev.more : false,
        loading: true,
        failed: false,
      }));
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
            loading: false,
            failed: false,
          }));
      } catch {
        if (!request.signal.aborted) setPage((prev) => ({ ...prev, loading: false, failed: true }));
      }
    },
    [path, field],
  );
  React.useEffect(() => {
    if (!focused) return;
    void load(0);
    return () => controller.current?.abort();
  }, [focused, load, revision]);
  return {
    ...page,
    items: page.path === path ? page.items : [],
    refresh,
    loadMore: () => load(page.items.length),
  };
}
