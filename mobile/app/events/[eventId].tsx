import { useLocalSearchParams, useRouter } from 'expo-router';
import React from 'react';
import { Alert, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import Ionicons from '@expo/vector-icons/Ionicons';

import { apiFetch } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { AppPressable as Pressable } from '@/components/AppPressable';
import { Button } from '@/components/Button';
import { extractAssetCapturedAt } from '@/chat/mediaAttachments';
import {
  EventDetailsForm,
  EventDraftEditorScreen,
  type EventActionItem,
} from '@/components/event-draft/EventDraftEditorScreen';
import {
  type EventDraft,
  type EventPhoto,
  type EventPlaceOption,
} from '@/components/event-draft/types';
import { useAppNotice } from '@/hooks/useAppNotice';
import { useSingleImagePicker } from '@/hooks/useImagePicker';

import { resolvePickedImageAsset } from '@/media/pickedImageAsset';
import { theme } from '@/theme';

type EventDetail = {
  id: string;
  title?: string | null;
  summary?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  tags?: string[] | null;
  people?: (string | { contact_id?: string | null; display_name?: string | null })[] | null;
  place?: {
    place_id: string;
    name?: string | null;
    city?: string | null;
    country?: string | null;
  } | null;
  types?: string[] | null;
  external_id?: string | null;
  is_cancelled?: boolean;
  action_items?: EventActionItem[] | null;
  photos?: EventPhoto[] | null;
};

type Contact = {
  contact_id: string;
  display_name: string;
  aliases?: string[];
};

type RouteParams = {
  eventId: string;
  draftSessionId?: string;
  editable?: string;
};

type PlaceListResponse = {
  places: EventPlaceOption[];
};

function isEditableParam(value: string | undefined): boolean {
  if (!value) return false;
  return value === '1' || value.toLowerCase() === 'true';
}

function formatDateRange(start?: string | null, end?: string | null) {
  if (!start) return 'Date TBD';
  const startDate = new Date(start);
  const startLabel = Number.isNaN(startDate.getTime())
    ? start
    : startDate.toLocaleString(undefined, {
        weekday: 'short',
        month: 'short',
        day: 'numeric',
        hour: 'numeric',
        minute: '2-digit',
      });
  if (!end) return startLabel;
  const endDate = new Date(end);
  const endLabel = Number.isNaN(endDate.getTime())
    ? end
    : endDate.toLocaleString(undefined, {
        weekday: 'short',
        month: 'short',
        day: 'numeric',
        hour: 'numeric',
        minute: '2-digit',
      });
  return `${startLabel} – ${endLabel}`;
}

type EventPerson = {
  contactId: string;
  displayName: string;
};

function normalizeEventPeople(people: EventDetail['people']): EventPerson[] {
  if (!Array.isArray(people)) return [];

  const uniqueByContactId = new Map<string, EventPerson>();
  for (const person of people) {
    if (typeof person === 'string') {
      const contactId = person.trim();
      if (!contactId || uniqueByContactId.has(contactId)) continue;
      uniqueByContactId.set(contactId, {
        contactId,
        displayName: contactId,
      });
      continue;
    }

    if (!person || typeof person !== 'object') continue;

    const contactId = String(person.contact_id || '').trim();
    if (!contactId || uniqueByContactId.has(contactId)) continue;

    const rawDisplayName = String(person.display_name || '').trim();
    uniqueByContactId.set(contactId, {
      contactId,
      displayName: rawDisplayName || contactId,
    });
  }

  return Array.from(uniqueByContactId.values());
}

function toDraft(event: EventDetail): EventDraft {
  const placeLabel = [event.place?.name, event.place?.city, event.place?.country]
    .map((value) => String(value || '').trim())
    .filter(Boolean)
    .join(', ');

  return {
    title: String(event.title || '').trim(),
    summary: String(event.summary || '').trim(),
    when: String(event.start_date || '').trim(),
    endWhen: String(event.end_date || '').trim(),
    where: placeLabel,
    placeId: event.place?.place_id || null,
    tags: Array.isArray(event.tags)
      ? event.tags.map((tag) => String(tag || '').trim()).filter(Boolean)
      : [],
    types: Array.isArray(event.types)
      ? event.types.map((typeValue) => String(typeValue || '').trim()).filter(Boolean)
      : [],
    participants: normalizeEventPeople(event.people),
    operation: 'create',
    existingEventId: null,
    matchedEvent: null,
    mediaSuggestions: [],
  };
}

export default function EventScreenRoute() {
  const params = useLocalSearchParams<RouteParams>();
  const eventId = Array.isArray(params.eventId) ? params.eventId[0] : params.eventId;
  const draftSessionId = Array.isArray(params.draftSessionId)
    ? params.draftSessionId[0]
    : params.draftSessionId;
  const editableParam = Array.isArray(params.editable) ? params.editable[0] : params.editable;
  const editable = isEditableParam(editableParam);

  React.useEffect(() => {
    console.info('[event-draft-session] event-route-params', {
      eventId,
      draftSessionId: draftSessionId ?? null,
    });
  }, [draftSessionId, eventId]);

  if (draftSessionId) {
    return <EventDraftEditorScreen sessionId={draftSessionId} />;
  }

  return <EventDetailView key={eventId} eventId={eventId} editable={editable} />;
}

type EventDetailViewProps = {
  eventId?: string;
  editable: boolean;
};

function EventDetailView({ eventId, editable }: EventDetailViewProps) {
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const { token } = useAuth();
  const { showSuccess, showError } = useAppNotice();
  const { pickImages, imagePickerSheet } = useSingleImagePicker();
  const [event, setEvent] = React.useState<EventDetail | null>(null);
  const [loadError, setLoadError] = React.useState(false);
  const [loadAttempt, setLoadAttempt] = React.useState(0);
  const [availableContacts, setAvailableContacts] = React.useState<Contact[]>([]);
  const [availablePlaces, setAvailablePlaces] = React.useState<EventPlaceOption[]>([]);
  const [isEditing, setIsEditing] = React.useState(editable);
  const [isSaving, setIsSaving] = React.useState(false);
  const [isDeleting, setIsDeleting] = React.useState(false);
  const [isUploadingPhoto, setIsUploadingPhoto] = React.useState(false);
  const loadedEventId = event?.id;

  React.useEffect(() => {
    setIsEditing(editable);
  }, [editable]);

  React.useEffect(() => {
    if (!eventId) {
      setLoadError(true);
      return () => undefined;
    }

    setLoadError(false);
    const request = new AbortController();
    const deadline = setTimeout(() => {
      request.abort();
      setLoadError(true);
    }, 15000);
    (async () => {
      try {
        const result = (await apiFetch(
          `/mobile/events/${encodeURIComponent(eventId)}`,
          { signal: request.signal },
        )) as EventDetail;
        if (!request.signal.aborted) {
          setEvent(result);
        }
      } catch {
        if (!request.signal.aborted) {
          setLoadError(true);
        }
      } finally {
        clearTimeout(deadline);
      }
    })();

    return () => {
      clearTimeout(deadline);
      request.abort();
    };
  }, [eventId, loadAttempt]);

  React.useEffect(() => {
    if (!isEditing || !loadedEventId) return;
    let mounted = true;
    (async () => {
      try {
        const result = (await apiFetch('/mobile/contacts?include_relationships=false')) as { contacts: Contact[] };
        if (!mounted) return;
        setAvailableContacts(result.contacts || []);
      } catch {
        if (mounted) setAvailableContacts([]);
      }
    })();

    return () => {
      mounted = false;
    };
  }, [isEditing, loadedEventId]);

  React.useEffect(() => {
    if (!isEditing || !loadedEventId) return;
    let mounted = true;
    (async () => {
      try {
        const result = (await apiFetch('/mobile/places?limit=500')) as PlaceListResponse;
        if (mounted) {
          setAvailablePlaces(result.places || []);
        }
      } catch {
        if (mounted) {
          setAvailablePlaces([]);
        }
      }
    })();

    return () => {
      mounted = false;
    };
  }, [isEditing, loadedEventId]);

  const draft = React.useMemo(() => {
    if (!event) return null;
    return toDraft(event);
  }, [event]);

  const title = String(event?.title || '').trim() || 'Event details';
  const subtitle = formatDateRange(event?.start_date, event?.end_date);

  const photos = React.useMemo(() => event?.photos || [], [event?.photos]);
  const actionItems = React.useMemo(
    () =>
      Array.isArray(event?.action_items) ? event.action_items.filter((item) => item?.task) : [],
    [event?.action_items],
  );

  const handleSave = React.useCallback(
    async (nextDraft: EventDraft) => {
      if (!eventId || !event) return;
      const nextStartDate = nextDraft.when.trim() || String(event.start_date || '').trim();
      const parsedStart = new Date(nextStartDate);
      if (!nextStartDate || Number.isNaN(parsedStart.getTime())) {
        Alert.alert('Date required', 'Select a valid date before saving this event.');
        return;
      }

      const nextEndDate = nextDraft.endWhen.trim();
      let parsedEndIso: string | null = null;
      if (nextEndDate) {
        const parsedEnd = new Date(nextEndDate);
        if (Number.isNaN(parsedEnd.getTime())) {
          Alert.alert(
            'Invalid end date',
            'Select a valid end date and time before saving this event.',
          );
          return;
        }
        if (parsedEnd.getTime() < parsedStart.getTime()) {
          Alert.alert('Invalid date range', 'End date and time must be after the start date.');
          return;
        }
        parsedEndIso = parsedEnd.toISOString();
      }

      setIsSaving(true);
      try {
        await apiFetch('/mobile/ingest/event', {
          method: 'POST',
          body: JSON.stringify({
            id: eventId,
            startDate: parsedStart.toISOString(),
            endDate: parsedEndIso,
            placeId: nextDraft.placeId || null,
            people: nextDraft.participants.map((participant) => participant.contactId),
            tags: nextDraft.tags,
            types: nextDraft.types,
            title: nextDraft.title,
            summary: nextDraft.summary,
            raw: {},
            externalId: event.external_id || null,
          }),
        });

        const refreshed = (await apiFetch(
          `/mobile/events/${encodeURIComponent(eventId)}`,
        )) as EventDetail;
        setEvent(refreshed);
        setIsEditing(false);
        showSuccess('Event updated.');
      } catch (error) {
        console.warn('[events] save failed', error);
        showError('Unable to save this event right now.');
      } finally {
        setIsSaving(false);
      }
    },
    [event, eventId, showError, showSuccess],
  );

  const performDelete = React.useCallback(async () => {
    if (!eventId || isDeleting) return;
    setIsDeleting(true);
    try {
      await apiFetch(`/mobile/events/${encodeURIComponent(eventId)}`, {
        method: 'DELETE',
      });
      showSuccess('Event deleted.');
      router.back();
    } catch (error) {
      console.warn('[events] delete failed', error);
      showError('Unable to delete this event right now.');
    } finally {
      setIsDeleting(false);
    }
  }, [eventId, isDeleting, router, showError, showSuccess]);

  const handleDeletePress = React.useCallback(() => {
    if (!eventId || isDeleting) return;
    Alert.alert('Delete event?', 'This action cannot be undone.', [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Delete',
        style: 'destructive',
        onPress: () => {
          void performDelete();
        },
      },
    ]);
  }, [eventId, isDeleting, performDelete]);

  const reloadEvent = React.useCallback(async () => {
    if (!eventId) return;
    const refreshed = (await apiFetch(
      `/mobile/events/${encodeURIComponent(eventId)}`,
    )) as EventDetail;
    setEvent(refreshed);
  }, [eventId]);

  const handleAddPhoto = React.useCallback(async () => {
    if (!eventId || isUploadingPhoto) return;

    try {
      const assets = await pickImages({ maxSelection: 10 });
      if (assets.length === 0) {
        return;
      }

      setIsUploadingPhoto(true);
      for (const asset of assets) {
        if (!asset?.uri) {
          continue;
        }
        const resolvedAsset = await resolvePickedImageAsset(asset);

        const formData = new FormData();
        if (resolvedAsset.assetId) formData.append('local_asset_id', resolvedAsset.assetId);
        const capturedAt = extractAssetCapturedAt(resolvedAsset);
        if (capturedAt) formData.append('captured_at', capturedAt);
        formData.append('source', 'mobile_event_editor');
        formData.append('file', {
          uri: resolvedAsset.uri,
          name: resolvedAsset.fileName || `event-photo-${Date.now()}.jpg`,
          type: resolvedAsset.mimeType || 'image/jpeg',
        } as unknown as Blob);

        await apiFetch(`/mobile/events/${encodeURIComponent(eventId)}/photos`, {
          method: 'POST',
          body: formData,
          token,
        });
      }

      await reloadEvent();
      showSuccess(`Linked ${assets.length} ${assets.length === 1 ? 'photo' : 'photos'}.`);
    } catch (error) {
      console.warn('[events] photo upload failed', error);

      showError(error instanceof Error ? error.message : 'Unable to attach that photo right now.');
    } finally {
      setIsUploadingPhoto(false);
    }
  }, [eventId, isUploadingPhoto, pickImages, reloadEvent, showError, showSuccess, token]);

  const handleRemovePhoto = React.useCallback(
    (assetId: string) => {
      if (!eventId || !assetId) return;
      Alert.alert(
        'Unlink photo?',
        'This removes the photo from the event but keeps it in Immich.',
        [
          { text: 'Cancel', style: 'cancel' },
          {
            text: 'Unlink',
            style: 'destructive',
            onPress: () => {
              void (async () => {
                try {
                  await apiFetch(
                    `/mobile/events/${encodeURIComponent(eventId)}/photos/${encodeURIComponent(assetId)}`,
                    {
                      method: 'DELETE',
                      token,
                    },
                  );
                  setEvent((current) =>
                    current
                      ? {
                          ...current,
                          photos: (current.photos || []).filter((photo) => photo.asset_id !== assetId),
                        }
                      : current,
                  );
                  showSuccess('Photo unlinked.');
                } catch (error) {
                  console.warn('[events] photo unlink failed', error);
                  showError('Unable to unlink that photo right now.');
                }
              })();
            },
          },
        ],
      );
    },
    [eventId, showError, showSuccess, token],
  );

  if (!event || !draft) {
    return (
      <View style={[styles.loadState, { paddingTop: insets.top }]}>
        <Button label="Back" variant="clear" onPress={() => router.back()} />
        <Text style={styles.loadMessage}>
          {loadError ? 'Could not load the event.' : 'Loading event…'}
        </Text>
        {loadError && eventId && (
          <Button label="Try again" onPress={() => setLoadAttempt((attempt) => attempt + 1)} />
        )}
      </View>
    );
  }

  const content = (
    <EventDetailsForm
      initialDraft={draft}
      availableContacts={availableContacts}
      availablePlaces={availablePlaces}
      photos={photos}
      actionItems={actionItems}
      photoToken={token}
      isUploadingPhoto={isUploadingPhoto}
      onAddPhoto={eventId ? handleAddPhoto : undefined}
      onRemovePhoto={eventId ? handleRemovePhoto : undefined}
      editable={isEditing}
      headerKicker={
        event?.is_cancelled ? 'Canceled event' : isEditing ? 'Event editor' : 'Linked event'
      }
      headerTitle={title}
      headerSubtitle={subtitle}
      doneLabel={isSaving ? 'Saving...' : 'Save changes'}
      deleteLabel={isDeleting ? 'Deleting...' : 'Delete event'}
      onDelete={isEditing ? undefined : handleDeletePress}
      deleteDisabled={isDeleting}
      onDone={isEditing && !isSaving ? handleSave : undefined}
      onPressBack={() => router.back()}
    />
  );

  if (isEditing) {
    return (
      <>
        {content}
        {imagePickerSheet}
      </>
    );
  }

  return (
    <>
      {content}
      {imagePickerSheet}
      <Pressable
        accessibilityRole="button"
        accessibilityLabel="Edit event"
        onPress={() => setIsEditing(true)}
        disabled={isDeleting}
        style={({ pressed }) => [
          styles.fab,
          { bottom: insets.bottom + 20 },
          pressed && styles.fabPressed,
          isDeleting && styles.fabDisabled,
        ]}
      >
        <Ionicons name="create-outline" size={22} color="#fff" />
      </Pressable>
    </>
  );
}

const styles = StyleSheet.create({
  loadState: { flex: 1, alignItems: 'center', justifyContent: 'center', gap: 12 },
  loadMessage: { color: theme.colors.ink },
  fab: {
    position: 'absolute',
    right: 20,
    width: 56,
    height: 56,
    borderRadius: 28,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: theme.colors.accent,
    shadowColor: '#101214',
    shadowOffset: { width: 0, height: 10 },
    shadowOpacity: 0.3,
    shadowRadius: 14,
    elevation: 10,
  },
  fabPressed: {
    transform: [{ scale: 0.97 }],
    opacity: 0.92,
  },
  fabDisabled: {
    opacity: 0.7,
  },
});
