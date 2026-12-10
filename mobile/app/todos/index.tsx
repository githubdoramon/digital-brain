import Ionicons from '@expo/vector-icons/Ionicons';
import { LinearGradient } from 'expo-linear-gradient';
import { useLocalSearchParams, useRouter } from 'expo-router';
import React from 'react';
import { DateType } from 'react-native-ui-datepicker';
import {
  ActivityIndicator,
  Animated,
  KeyboardAvoidingView,
  Platform,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { apiFetch } from '@/api/client';
import { AppPressable as Pressable } from '@/components/AppPressable';
import { BottomSheet } from '@/components/BottomSheet';
import { Card } from '@/components/Card';
import { Button } from '@/components/Button';
import { projectsPath, useProjectPage, type Project } from '@/components/projects/data';
import { ContactPicker } from '@/components/ContactPicker';
import {
  COLLAPSING_CONTENT_TOP_PADDING,
  COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
  COLLAPSING_TOP_BAR_HEIGHT,
  CollapsingTopBar,
} from '@/components/CollapsingTopBar';
import { FloatingSaveButton } from '@/components/FloatingSaveButton';
import { LightDateTimePicker } from '@/components/LightDateTimePicker';
import { TopNoticeProvider, useTopNotice } from '@/components/top-notice';
import { theme } from '@/theme';
import { ArchiveEvidence, type ArchiveSource } from '@/components/ArchiveEvidence';
import { fetchContactGroups, type ContactGroup } from '@/utils/contactGroups';
import { formatDateOnlyLocal } from '@/utils/date';

const dueDatePattern = /^\d{4}-\d{2}-\d{2}$/;

type Contact = {
  contact_id: string;
  display_name: string;
  aliases?: string[];
};

type EventResult = {
  id: string;
  title?: string | null;
  start_date?: string | null;
  end_date?: string | null;
};

type TodoDetail = {
  todo_id: string;
  description?: string | null;
  status?: string | null;
  due_date?: string | null;
  contacts?: string[];
  events?: EventResult[];
  assignee_kind?: string;
  assignee_name?: string | null;
  project_title?: string | null;
  projects?: Pick<Project, 'project_id' | 'title'>[];
  analysis_evidence?: { action: string; evidence: ArchiveSource[] }[];
};

type TodoSnapshot = {
  description: string;
  dueDate: string;
  status: string;
  contactIds: string[];
  eventIds: string[];
};

function formatIsoDate(value: Date) {
  return formatDateOnlyLocal(value);
}

function resolvePickerDate(value: DateType): Date | null {
  if (!value) return null;
  if (value instanceof Date) return value;
  if (typeof value === 'string' || typeof value === 'number') {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }
  const maybeDayjs = value as { toDate?: () => Date };
  if (typeof maybeDayjs.toDate === 'function') {
    const parsed = maybeDayjs.toDate();
    return parsed instanceof Date && !Number.isNaN(parsed.getTime()) ? parsed : null;
  }
  return null;
}

function createTodoId() {
  return `todo_${Date.now()}_${Math.random().toString(36).slice(2)}`;
}

function normalizeIds(values: string[]) {
  return Array.from(new Set(values.map((value) => value.trim()).filter(Boolean))).sort();
}

function buildTodoSnapshot(params: {
  description: string;
  dueDate: string;
  status: string;
  contactIds: string[];
  eventIds: string[];
}): TodoSnapshot {
  return {
    description: params.description.trim(),
    dueDate: params.dueDate.trim(),
    status: (params.status || 'pending').trim(),
    contactIds: normalizeIds(params.contactIds),
    eventIds: normalizeIds(params.eventIds),
  };
}

function TaskProjectPicker({
  todoId,
  onProject,
  onClose,
}: {
  todoId: string;
  onProject: (project: Pick<Project, 'project_id' | 'title'>) => void;
  onClose: () => void;
}) {
  const [query, setQuery] = React.useState('');
  const [search, setSearch] = React.useState('');
  const [limit, setLimit] = React.useState(8);
  const [adding, setAdding] = React.useState<string | null>(null);
  const [error, setError] = React.useState('');
  const operationKeys = React.useRef(new Map<string, string>());
  const inFlight = React.useRef(false);
  const active = React.useRef(false);
  const { showNotice } = useTopNotice();
  React.useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  React.useEffect(() => {
    const timer = setTimeout(() => {
      setSearch(query.trim());
      setLimit(8);
    }, 200);
    return () => clearTimeout(timer);
  }, [query]);
  const page = useProjectPage<Project>(
    projectsPath + '?q=' + encodeURIComponent(search),
    'projects',
  );
  const searching = query.trim() !== search;

  async function add(project: Project) {
    if (inFlight.current) return;
    inFlight.current = true;
    setAdding(project.project_id);
    setError('');
    const key = JSON.stringify([todoId, project.project_id]);
    const operationId = operationKeys.current.get(key) ?? createTodoId();
    operationKeys.current.set(key, operationId);
    try {
      await apiFetch(
        projectsPath +
          '/' +
          encodeURIComponent(project.project_id) +
          '/links?kind=task&record_id=' +
          encodeURIComponent(todoId) + '&operation_id=' + encodeURIComponent(operationId),
        { method: 'PUT' },
      );
      operationKeys.current.delete(key);
      if (active.current) {
        showNotice('Task added to ' + project.title + '.', 'success');
        onProject(project);
      }
    } catch (cause) {
      if (!active.current) return;
      if ((cause as { status?: number }).status === 409) {
        // Only reconcile the link. The editor may have other unsaved changes.
        try {
          const task: TodoDetail = await apiFetch('/mobile/todos/' + encodeURIComponent(todoId));
          if (!active.current) return;
          if (task.projects?.some((p) => p.project_id === project.project_id)) {
            showNotice('Task already belongs to ' + project.title + '.', 'success');
            onProject(project);
            return;
          }
        } catch {
          // Keep the picker available if the current assignment cannot be read.
        }
        setError('Couldn’t link this task to that project. Check the project and try again.');
        void page.refresh();
      } else {
        setError('Couldn’t add this task. Try again.');
      }
    } finally {
      inFlight.current = false;
      if (active.current) setAdding(null);
    }
  }

  return (
    <>
      <TextInput
        style={styles.input}
        accessibilityLabel="Search projects"
        placeholder="Search projects"
        placeholderTextColor={theme.colors.mutedInk}
        value={query}
        onChangeText={setQuery}
        editable={!adding}
        maxLength={200}
        returnKeyType="search"
      />
      {!searching && page.items.length > 0 && (
        <View style={styles.suggestionList}>
          {page.items.slice(0, limit).map((project) => (
            <Pressable
              key={project.project_id}
              accessibilityRole="button"
              accessibilityLabel={'Add task to ' + project.title}
              disabled={Boolean(adding)}
              onPress={() => void add(project)}
              style={({ pressed }) => [styles.suggestionRow, pressed && styles.suggestionPressed]}
            >
              <Text style={[styles.suggestionText, styles.eventTextWrap]}>{project.title}</Text>
              {adding === project.project_id ? (
                <ActivityIndicator size="small" color={theme.colors.accentDeep} />
              ) : (
                <Ionicons name="add" size={18} color={theme.colors.accentDeep} />
              )}
            </Pressable>
          ))}
        </View>
      )}
      {searching || page.loading ? (
        <ActivityIndicator size="small" color={theme.colors.accentDeep} />
      ) : page.failed ? (
        <Button label="Retry loading projects" variant="secondary" onPress={page.loadMore} />
      ) : page.more || limit < page.items.length ? (
        <Button
          label="Show more projects"
          variant="secondary"
          onPress={() => {
            if (limit >= page.items.length) page.loadMore();
            setLimit(Math.min(limit, page.items.length) + 8);
          }}
        />
      ) : page.items.length === 0 ? (
        <Text style={styles.helper}>
          {search ? 'No matching projects.' : 'No projects available.'}
        </Text>
      ) : null}
      {error ? (
        <Text accessibilityLiveRegion="polite" style={styles.helper}>
          {error}
        </Text>
      ) : null}
      <Button label="Cancel" variant="clear" disabled={Boolean(adding)} onPress={onClose} />
    </>
  );
}

function NewTodoContent() {
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const params = useLocalSearchParams<{ todoId?: string | string[]; due?: string }>();
  const { showNotice } = useTopNotice();
  const todoIdParam = React.useMemo(() => {
    if (Array.isArray(params.todoId)) {
      return params.todoId[0] || '';
    }
    return params.todoId || '';
  }, [params.todoId]);
  const isEditing = todoIdParam.trim().length > 0;
  const [draftTodoId] = React.useState(createTodoId);
  const lastSave = React.useRef<{ payload: string; operationId: string } | null>(null);
  const initialDue =
    !isEditing && typeof params.due === 'string' && dueDatePattern.test(params.due)
      ? params.due
      : '';
  const [description, setDescription] = React.useState('');
  const [dueDate, setDueDate] = React.useState(initialDue);
  const [saving, setSaving] = React.useState(false);
  const [failedTodoId, setFailedTodoId] = React.useState('');
  const [todoLoadAttempt, setTodoLoadAttempt] = React.useState(0);
  const [todoStatus, setTodoStatus] = React.useState('pending');
  const [choosingProject, setChoosingProject] = React.useState(false);
  const [analysisDetail, setAnalysisDetail] = React.useState<TodoDetail | null>(null);
  const [contacts, setContacts] = React.useState<Contact[]>([]);
  const [contactGroups, setContactGroups] = React.useState<ContactGroup[]>([]);
  const [contactQuery, setContactQuery] = React.useState('');
  const [selectedContacts, setSelectedContacts] = React.useState<Contact[]>([]);
  const [eventQuery, setEventQuery] = React.useState('');
  const [eventResults, setEventResults] = React.useState<EventResult[]>([]);
  const [selectedEvents, setSelectedEvents] = React.useState<EventResult[]>([]);
  const [eventsLoading, setEventsLoading] = React.useState(false);
  const [showDatePicker, setShowDatePicker] = React.useState(false);
  const [draftDate, setDraftDate] = React.useState<Date | null>(null);
  const scrollY = React.useRef(new Animated.Value(0)).current;
  const [initialSnapshot, setInitialSnapshot] = React.useState<TodoSnapshot>(() =>
    buildTodoSnapshot({
      description: '',
      dueDate: initialDue,
      status: 'pending',
      contactIds: [],
      eventIds: [],
    }),
  );

  const trimmedDescription = description.trim();
  const trimmedDueDate = dueDate.trim();
  const todoReady = !isEditing || analysisDetail?.todo_id === todoIdParam;
  const canSave = trimmedDescription.length > 0 && !saving && todoReady;
  const selectedContactIds = React.useMemo(
    () => new Set(selectedContacts.map((contact) => contact.contact_id)),
    [selectedContacts],
  );
  const selectedEventIds = React.useMemo(
    () => new Set(selectedEvents.map((event) => event.id)),
    [selectedEvents],
  );
  const quickDates = React.useMemo(() => {
    const today = new Date();
    const tomorrow = new Date();
    tomorrow.setDate(today.getDate() + 1);
    const nextWeek = new Date();
    nextWeek.setDate(today.getDate() + 7);
    return [
      { label: 'Today', value: formatIsoDate(today) },
      { label: 'Tomorrow', value: formatIsoDate(tomorrow) },
      { label: 'Next week', value: formatIsoDate(nextWeek) },
    ];
  }, []);
  const pickerDate = React.useMemo(() => {
    if (!trimmedDueDate) return new Date();
    const parsed = new Date(`${trimmedDueDate}T00:00:00`);
    return Number.isNaN(parsed.getTime()) ? new Date() : parsed;
  }, [trimmedDueDate]);
  const activePickerDate = draftDate ?? pickerDate;
  const currentSnapshot = React.useMemo(
    () =>
      buildTodoSnapshot({
        description,
        dueDate,
        status: todoStatus,
        contactIds: selectedContacts.map((contact) => contact.contact_id),
        eventIds: selectedEvents.map((event) => event.id),
      }),
    [description, dueDate, todoStatus, selectedContacts, selectedEvents],
  );
  const isDirty = React.useMemo(
    () => JSON.stringify(currentSnapshot) !== JSON.stringify(initialSnapshot),
    [currentSnapshot, initialSnapshot],
  );

  React.useEffect(() => {
    let mounted = true;
    (async () => {
      try {
        const result = (await apiFetch('/mobile/contacts?include_relationships=false')) as {
          contacts: Contact[];
        };
        if (mounted) {
          setContacts(result.contacts ?? []);
        }
      } catch {
        if (mounted) {
          setContacts([]);
        }
      }
    })();
    return () => {
      mounted = false;
    };
  }, []);

  React.useEffect(() => {
    let mounted = true;
    void fetchContactGroups()
      .then((groups) => {
        if (mounted) setContactGroups(groups);
      })
      .catch(() => {
        if (mounted) setContactGroups([]);
      });
    return () => {
      mounted = false;
    };
  }, []);

  React.useEffect(() => {
    setChoosingProject(false);
    if (!isEditing) {
      setDueDate(initialDue);
      setTodoStatus('pending');
      setInitialSnapshot(
        buildTodoSnapshot({
          description: '',
          dueDate: initialDue,
          status: 'pending',
          contactIds: [],
          eventIds: [],
        }),
      );
      return;
    }
    const request = new AbortController();
    const deadline = setTimeout(() => {
      request.abort();
      setFailedTodoId(todoIdParam);
    }, 15000);
    (async () => {
      try {
        const result = (await apiFetch(
          `/mobile/todos/${encodeURIComponent(todoIdParam)}`,
          { signal: request.signal },
        )) as TodoDetail;
        if (request.signal.aborted) return;
        setAnalysisDetail(result);
        setDescription(result.description?.trim() || '');
        setDueDate(result.due_date || '');
        setTodoStatus(result.status?.trim() || 'pending');
        setSelectedContacts(
          (result.contacts ?? []).map((contactId) => ({
            contact_id: contactId,
            display_name: contactId,
          })),
        );
        setSelectedEvents(
          (result.events ?? []).map((event) => ({
            id: event.id,
            title: event.title,
            start_date: event.start_date,
            end_date: event.end_date,
          })),
        );
        setInitialSnapshot(
          buildTodoSnapshot({
            description: result.description?.trim() || '',
            dueDate: result.due_date || '',
            status: result.status?.trim() || 'pending',
            contactIds: (result.contacts ?? []).map((contactId) => contactId),
            eventIds: (result.events ?? []).map((event) => event.id),
          }),
        );
      } catch {
        if (!request.signal.aborted) setFailedTodoId(todoIdParam);
      } finally {
        clearTimeout(deadline);
      }
    })();
    return () => {
      clearTimeout(deadline);
      request.abort();
    };
  }, [isEditing, initialDue, todoIdParam, todoLoadAttempt]);

  React.useEffect(() => {
    if (contacts.length === 0) return;
    setSelectedContacts((prev) =>
      prev.map((contact) => {
        const match = contacts.find((item) => item.contact_id === contact.contact_id);
        return match ? { contact_id: match.contact_id, display_name: match.display_name } : contact;
      }),
    );
  }, [contacts, analysisDetail?.todo_id]);

  React.useEffect(() => {
    const trimmed = eventQuery.trim();
    if (trimmed.length < 2) {
      setEventResults([]);
      setEventsLoading(false);
      return;
    }
    setEventsLoading(true);
    const handle = setTimeout(async () => {
      try {
        const result = (await apiFetch(
          `/mobile/events/search?query=${encodeURIComponent(trimmed)}`,
        )) as { events: EventResult[] };
        setEventResults((result.events ?? []).filter((event) => !selectedEventIds.has(event.id)));
      } catch {
        setEventResults([]);
      } finally {
        setEventsLoading(false);
      }
    }, 250);

    return () => {
      clearTimeout(handle);
    };
  }, [eventQuery, selectedEventIds]);

  const handleAddContact = React.useCallback((contact: Contact) => {
    setSelectedContacts((prev) => {
      if (prev.some((item) => item.contact_id === contact.contact_id)) return prev;
      return [...prev, contact];
    });
    setContactQuery('');
  }, []);

  const handleAddContactGroup = React.useCallback(
    (group: ContactGroup) => {
      const contactsById = new Map(contacts.map((contact) => [contact.contact_id, contact]));
      setSelectedContacts((previous) => {
        const next = [...previous];
        const seen = new Set(previous.map((contact) => contact.contact_id));
        group.members.forEach((member) => {
          const contact = contactsById.get(member.contact_id);
          if (contact && !seen.has(contact.contact_id)) {
            seen.add(contact.contact_id);
            next.push(contact);
          }
        });
        return next;
      });
      setContactQuery('');
    },
    [contacts],
  );

  const handleRemoveContact = React.useCallback((contactId: string) => {
    setSelectedContacts((prev) => prev.filter((contact) => contact.contact_id !== contactId));
  }, []);

  const handleAddEvent = React.useCallback((event: EventResult) => {
    setSelectedEvents((prev) => {
      if (prev.some((item) => item.id === event.id)) return prev;
      return [...prev, event];
    });
    setEventQuery('');
    setEventResults([]);
  }, []);

  const handleRemoveEvent = React.useCallback((eventId: string) => {
    setSelectedEvents((prev) => prev.filter((event) => event.id !== eventId));
  }, []);

  const handleOpenDatePicker = React.useCallback(() => {
    setDraftDate(pickerDate);
    setShowDatePicker(true);
  }, [pickerDate]);

  const handleCloseDatePicker = React.useCallback(() => {
    setShowDatePicker(false);
    setDraftDate(null);
  }, []);

  const handleConfirmDate = React.useCallback(() => {
    if (draftDate) {
      setDueDate(formatIsoDate(draftDate));
    }
    handleCloseDatePicker();
  }, [draftDate, handleCloseDatePicker]);

  const formatEventLabel = React.useCallback((event: EventResult) => {
    const label = event.title?.trim();
    return label && label.length > 0 ? label : event.id;
  }, []);

  const formatEventDate = React.useCallback((event: EventResult) => {
    if (!event.start_date) return null;
    const timestamp = Date.parse(event.start_date);
    if (Number.isNaN(timestamp)) return null;
    return new Date(timestamp).toLocaleDateString();
  }, []);

  const handleSave = React.useCallback(async () => {
    if (!trimmedDescription) {
      showNotice('Add a description for the todo.', 'error');
      return;
    }
    if (trimmedDueDate && !dueDatePattern.test(trimmedDueDate)) {
      showNotice('Use YYYY-MM-DD for the due date.', 'error');
      return;
    }

    setSaving(true);
    try {
      const payload = {
        todo_id: isEditing ? todoIdParam : draftTodoId,
        create_only: !isEditing,
        description: trimmedDescription,
        status: isEditing ? todoStatus : 'pending',
        due_date: trimmedDueDate || null,
        contact_ids: selectedContacts.map((contact) => contact.contact_id),
        event_ids: selectedEvents.map((event) => event.id),
        place_ids: [],
      };
      const serialized = JSON.stringify(payload);
      if (lastSave.current?.payload !== serialized) {
        lastSave.current = { payload: serialized, operationId: createTodoId() };
      }
      await apiFetch('/mobile/ingest/todo', {
        method: 'POST',
        body: JSON.stringify({ ...payload, operation_id: lastSave.current.operationId }),
      });
      showNotice(isEditing ? 'Todo updated.' : 'Todo added.', 'success');
      router.back();
    } catch (error) {
      console.error('[todos] error adding todo', error);
      showNotice(isEditing ? 'Unable to update todo.' : 'Unable to add todo.', 'error');
    } finally {
      setSaving(false);
    }
  }, [
    draftTodoId,
    isEditing,
    router,
    selectedContacts,
    selectedEvents,
    showNotice,
    todoIdParam,
    todoStatus,
    trimmedDescription,
    trimmedDueDate,
  ]);

  if (!todoReady) {
    const failed = failedTodoId === todoIdParam;
    return (
      <LinearGradient colors={theme.gradients.dusk} style={styles.container}>
        <View style={[styles.loadingContainer, { paddingTop: insets.top + 64 }]}>
          <Card style={styles.loadingCard}>
            {!failed && <ActivityIndicator size="small" color={theme.colors.accentDeep} />}
            <Text style={styles.loadingTitle}>{failed ? 'Couldn’t load this task' : 'Loading task'}</Text>
            {failed && (
              <Pressable onPress={() => {
                setFailedTodoId('');
                setTodoLoadAttempt((attempt) => attempt + 1);
              }} style={styles.cancelRow}>
                <Text style={styles.loadingTitle}>Try again</Text>
              </Pressable>
            )}
            <Pressable onPress={() => router.back()} style={styles.cancelRow}>
              <Text style={styles.loadingTitle}>Go back</Text>
            </Pressable>
          </Card>
        </View>
      </LinearGradient>
    );
  }

  return (
    <LinearGradient colors={theme.gradients.dusk} style={styles.container}>
      <KeyboardAvoidingView
        style={styles.container}
        behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
        keyboardVerticalOffset={0}
      >
        <Animated.ScrollView
          onScroll={Animated.event([{ nativeEvent: { contentOffset: { y: scrollY } } }], {
            useNativeDriver: false,
          })}
          scrollEventThrottle={16}
          contentContainerStyle={[
            styles.content,
            {
              paddingTop:
                insets.top +
                COLLAPSING_TOP_BAR_HEIGHT +
                COLLAPSING_CONTENT_TOP_PADDING +
                COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
              paddingBottom: insets.bottom + (isDirty ? 120 : 32),
            },
          ]}
          automaticallyAdjustKeyboardInsets
          keyboardDismissMode="on-drag"
          keyboardShouldPersistTaps="handled"
        >
          <Card style={styles.formCard}>
            <Text style={styles.label}>Todo</Text>
            <TextInput
              style={[styles.input, styles.descriptionInput]}
              value={description}
              onChangeText={setDescription}
              placeholder="Write the task in your words"
              placeholderTextColor={theme.colors.mutedInk}
              multiline
            />
            <Text style={styles.helper}>Be specific enough for future you.</Text>
            {analysisDetail?.assignee_kind && analysisDetail.assignee_kind !== 'user' ? (
              <Text style={styles.helper}>
                {analysisDetail.assignee_name
                  ? `Assigned to ${analysisDetail.assignee_name}`
                  : 'Assignee not yet confirmed'}
              </Text>
            ) : null}
            {analysisDetail?.analysis_evidence?.map((item, index) => (
              <View key={index} style={{ gap: 8, marginTop: 12 }}>
                <Text style={styles.label}>
                  {item.action === 'completed'
                    ? 'Completion confirmed'
                    : item.action === 'created'
                      ? 'Suggested from your conversations'
                      : 'Updated from your conversations'}
                </Text>
                <ArchiveEvidence sources={item.evidence} />
              </View>
            ))}

            <View style={styles.sectionDivider} />

            <Text style={styles.label}>Due date</Text>
            <Pressable
              onPress={handleOpenDatePicker}
              style={({ pressed }) => [styles.dateField, pressed && styles.dateFieldPressed]}
            >
              <Text style={dueDate ? styles.dateFieldText : styles.dateFieldPlaceholder}>
                {dueDate || 'YYYY-MM-DD (optional)'}
              </Text>
              <Ionicons name="calendar" size={18} color={theme.colors.accentDeep} />
            </Pressable>
            <View style={styles.quickPickRow}>
              {quickDates.map((option) => (
                <Pressable
                  key={option.label}
                  onPress={() => setDueDate(option.value)}
                  style={({ pressed }) => [styles.quickPick, pressed && styles.quickPickPressed]}
                >
                  <Text style={styles.quickPickText}>{option.label}</Text>
                </Pressable>
              ))}
              {dueDate ? (
                <Pressable
                  onPress={() => setDueDate('')}
                  style={({ pressed }) => [
                    styles.quickPick,
                    styles.quickPickClear,
                    pressed && styles.quickPickPressed,
                  ]}
                >
                  <Text style={styles.quickPickText}>Clear</Text>
                </Pressable>
              ) : null}
            </View>
            <Text style={styles.helper}>Leave blank to keep it open-ended.</Text>

            <View style={styles.sectionDivider} />

            {isEditing && analysisDetail?.todo_id === todoIdParam && (
              <>
                <Text style={styles.label}>Projects</Text>
                {(analysisDetail.projects ?? []).map((p) => (
                  <Text key={p.project_id} style={styles.suggestionText}>{p.title}</Text>
                ))}
                {!analysisDetail.projects && analysisDetail.project_title && (
                  <Text style={styles.suggestionText}>{analysisDetail.project_title}</Text>
                )}
                {choosingProject ? (
                  <TaskProjectPicker
                    key={todoIdParam}
                    todoId={todoIdParam}
                    onClose={() => setChoosingProject(false)}
                    onProject={(project) => {
                      setAnalysisDetail((task) =>
                        task?.todo_id === todoIdParam ? {
                          ...task, projects: [...(task.projects ?? []).filter((p) => p.project_id !== project.project_id), project],
                        } : task,
                      );
                      setChoosingProject(false);
                    }}
                  />
                ) : (
                  <Button
                    label="Add to project"
                    variant="secondary"
                    onPress={() => setChoosingProject(true)}
                  />
                )}
                <View style={styles.sectionDivider} />
              </>
            )}

            <Text style={styles.label}>Link contacts</Text>
            <ContactPicker
              query={contactQuery}
              onQueryChange={setContactQuery}
              contacts={contacts}
              groups={contactGroups}
              selectedContactIds={selectedContactIds}
              includeGroups
              onSelectContact={handleAddContact}
              onSelectGroup={handleAddContactGroup}
              placeholder="Search contacts"
              inputStyle={styles.input}
            />
            {selectedContacts.length > 0 ? (
              <View style={styles.chipRow}>
                {selectedContacts.map((contact) => (
                  <Pressable
                    key={contact.contact_id}
                    style={({ pressed }) => [styles.chip, pressed && styles.chipPressed]}
                    onPress={() => handleRemoveContact(contact.contact_id)}
                  >
                    <Text style={styles.chipText}>{contact.display_name}</Text>
                    <Ionicons name="close" size={12} color={theme.colors.mutedInk} />
                  </Pressable>
                ))}
              </View>
            ) : null}
            <Text style={styles.helper}>Add people connected to this task.</Text>

            <View style={styles.sectionDivider} />

            <Text style={styles.label}>Link events</Text>
            <TextInput
              style={styles.input}
              value={eventQuery}
              onChangeText={setEventQuery}
              placeholder="Search events"
              placeholderTextColor={theme.colors.mutedInk}
            />
            {eventsLoading ? <Text style={styles.helper}>Searching events...</Text> : null}
            {!eventsLoading && eventResults.length > 0 ? (
              <View style={styles.suggestionList}>
                {eventResults.map((event) => (
                  <Pressable
                    key={event.id}
                    onPress={() => handleAddEvent(event)}
                    style={({ pressed }) => [
                      styles.suggestionRow,
                      pressed && styles.suggestionPressed,
                    ]}
                  >
                    <View style={styles.eventTextWrap}>
                      <Text style={styles.suggestionText}>{formatEventLabel(event)}</Text>
                      {formatEventDate(event) ? (
                        <Text style={styles.eventMeta}>{formatEventDate(event)}</Text>
                      ) : null}
                    </View>
                    <Ionicons name="add" size={16} color={theme.colors.accentDeep} />
                  </Pressable>
                ))}
              </View>
            ) : null}
            {selectedEvents.length > 0 ? (
              <View style={styles.chipRow}>
                {selectedEvents.map((event) => (
                  <Pressable
                    key={event.id}
                    style={({ pressed }) => [styles.chip, pressed && styles.chipPressed]}
                    onPress={() => handleRemoveEvent(event.id)}
                  >
                    <Text style={styles.chipText}>{formatEventLabel(event)}</Text>
                    <Ionicons name="close" size={12} color={theme.colors.mutedInk} />
                  </Pressable>
                ))}
              </View>
            ) : null}
            <Text style={styles.helper}>Type at least 2 characters to search.</Text>
          </Card>

          <Pressable onPress={() => router.back()} style={styles.cancelRow}>
            <Text style={styles.cancelText}>Cancel</Text>
          </Pressable>
        </Animated.ScrollView>

        <CollapsingTopBar
          title="Todo"
          secondaryTitle={isEditing ? 'Refine this task' : 'Capture what matters'}
          scrollY={scrollY}
          onPressBack={() => router.back()}
        />

        <FloatingSaveButton
          visible={isDirty}
          label={saving ? 'Saving todo' : isEditing ? 'Save changes' : 'Create todo'}
          onPress={handleSave}
          disabled={!canSave}
          loading={saving}
        />
      </KeyboardAvoidingView>
      <BottomSheet visible={showDatePicker} onClose={handleCloseDatePicker} baseBottomPadding={12}>
        <View style={styles.datePickerHeader}>
          <Pressable
            onPress={handleCloseDatePicker}
            style={({ pressed }) => [
              styles.datePickerAction,
              pressed && styles.datePickerDonePressed,
            ]}
          >
            <Text style={styles.datePickerCancelText}>Cancel</Text>
          </Pressable>
          <Text style={styles.datePickerTitle}>Pick a date</Text>
          <Pressable
            onPress={handleConfirmDate}
            style={({ pressed }) => [
              styles.datePickerAction,
              pressed && styles.datePickerDonePressed,
            ]}
          >
            <Text style={styles.datePickerDoneText}>Done</Text>
          </Pressable>
        </View>
        <LightDateTimePicker
          mode="single"
          date={activePickerDate}
          onChange={({ date }: { date: DateType }) => {
            const resolved = resolvePickerDate(date);
            if (resolved) {
              setDraftDate(resolved);
            }
          }}
          styles={{
            today: {
              borderColor: theme.colors.accent,
            },
            selected: {
              backgroundColor: theme.colors.accent,
            },
            selected_label: {
              color: '#fff',
            },
            day: {
              borderRadius: 10,
            },
          }}
          style={styles.datePicker}
        />
      </BottomSheet>
    </LinearGradient>
  );
}

export default function NewTodoScreen() {
  return (
    <TopNoticeProvider>
      <NewTodoContent />
    </TopNoticeProvider>
  );
}

const styles = StyleSheet.create({
  container: {
    flex: 1,
  },
  content: {
    paddingHorizontal: 20,
    gap: 16,
  },
  subtitle: {
    fontSize: 14,
    color: theme.colors.mutedInk,
  },
  formCard: {
    padding: 18,
    gap: 10,
  },
  loadingContainer: {
    ...StyleSheet.absoluteFillObject,
    alignItems: 'center',
    justifyContent: 'flex-start',
    paddingHorizontal: 20,
    zIndex: 4,
  },
  loadingCard: {
    width: '100%',
    paddingVertical: 16,
    alignItems: 'center',
    gap: 6,
  },
  loadingTitle: {
    fontSize: 14,
    fontWeight: '700',
    color: theme.colors.ink,
  },
  label: {
    fontSize: 13,
    fontWeight: '600',
    color: theme.colors.ink,
  },
  input: {
    borderWidth: 1,
    borderColor: theme.colors.line,
    backgroundColor: '#fff',
    borderRadius: theme.radius.lg,
    paddingHorizontal: 14,
    paddingVertical: 12,
    color: theme.colors.ink,
    fontSize: 14,
  },
  dateField: {
    borderWidth: 1,
    borderColor: theme.colors.line,
    backgroundColor: '#fff',
    borderRadius: theme.radius.lg,
    paddingHorizontal: 14,
    paddingVertical: 12,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  dateFieldPressed: {
    borderColor: theme.colors.accent,
  },
  dateFieldText: {
    fontSize: 14,
    color: theme.colors.ink,
  },
  dateFieldPlaceholder: {
    fontSize: 14,
    color: theme.colors.mutedInk,
  },
  datePickerHeader: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 16,
    paddingBottom: 8,
    borderBottomWidth: 1,
    borderBottomColor: theme.colors.line,
  },
  datePickerTitle: {
    fontSize: 14,
    fontWeight: '600',
    color: theme.colors.ink,
  },
  datePickerAction: {
    paddingVertical: 6,
    paddingHorizontal: 4,
  },
  datePickerDonePressed: {
    opacity: 0.7,
  },
  datePickerDoneText: {
    fontSize: 13,
    fontWeight: '600',
    color: theme.colors.accentDeep,
  },
  datePickerCancelText: {
    fontSize: 13,
    fontWeight: '600',
    color: theme.colors.mutedInk,
  },
  datePicker: {
    height: 360,
  },
  descriptionInput: {
    minHeight: 120,
    textAlignVertical: 'top',
  },
  helper: {
    fontSize: 12,
    color: theme.colors.mutedInk,
  },
  quickPickRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
    marginTop: 10,
  },
  quickPick: {
    paddingHorizontal: 12,
    paddingVertical: 6,
    borderRadius: 14,
    backgroundColor: 'rgba(47, 111, 116, 0.12)',
    borderWidth: 1,
    borderColor: 'rgba(47, 111, 116, 0.2)',
  },
  quickPickClear: {
    backgroundColor: 'rgba(74, 79, 87, 0.08)',
    borderColor: 'rgba(74, 79, 87, 0.2)',
  },
  quickPickPressed: {
    opacity: 0.8,
  },
  quickPickText: {
    fontSize: 12,
    fontWeight: '600',
    color: theme.colors.ink,
  },
  suggestionList: {
    marginTop: 8,
    borderWidth: 1,
    borderColor: theme.colors.line,
    borderRadius: theme.radius.md,
    backgroundColor: '#fff',
    overflow: 'hidden',
  },
  suggestionRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 14,
    paddingVertical: 10,
    borderBottomWidth: 1,
    borderBottomColor: theme.colors.line,
  },
  suggestionPressed: {
    backgroundColor: theme.colors.paleTeal,
  },
  suggestionText: {
    fontSize: 14,
    color: theme.colors.ink,
  },
  eventTextWrap: {
    flex: 1,
    marginRight: 12,
  },
  eventMeta: {
    marginTop: 2,
    fontSize: 12,
    color: theme.colors.mutedInk,
  },
  chipRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
    marginTop: 10,
  },
  chip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
    paddingHorizontal: 12,
    paddingVertical: 6,
    borderRadius: 16,
    backgroundColor: theme.colors.paleTeal,
  },
  chipPressed: {
    opacity: 0.8,
  },
  chipText: {
    fontSize: 13,
    color: theme.colors.ink,
  },
  sectionDivider: {
    height: 1,
    backgroundColor: theme.colors.line,
    opacity: 0.6,
    marginVertical: 4,
  },
  cancelRow: {
    alignSelf: 'center',
    paddingVertical: 8,
    paddingHorizontal: 12,
  },
  cancelText: {
    fontSize: 13,
    fontWeight: '600',
    color: theme.colors.mutedInk,
  },
});
