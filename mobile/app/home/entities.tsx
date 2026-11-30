import React from 'react';
import Ionicons from '@expo/vector-icons/Ionicons';
import { useBottomTabBarHeight } from '@react-navigation/bottom-tabs';
import { useFocusEffect } from '@react-navigation/native';
import { useLocalSearchParams, useRouter, type Href } from 'expo-router';
import {
  ActivityIndicator,
  Animated,
  KeyboardAvoidingView,
  Platform,
  Easing,
  LayoutChangeEvent,
  FlatList,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { apiFetch } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { Avatar } from '@/components/Avatar';
import { AppPressable as Pressable } from '@/components/AppPressable';
import { Card } from '@/components/Card';
import {
  COLLAPSING_CONTENT_TOP_PADDING,
  COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
  COLLAPSING_TOP_BAR_HEIGHT,
  CollapsingTopBar,
} from '@/components/CollapsingTopBar';
import { EntityFilterSheet } from '@/components/entities/EntityFilterSheet';
import {
  buildActiveFilterChips,
  buildFilterOptionMaps,
  countActiveFilters,
  formatDocumentDate,
  formatDocumentSubtitle,
  formatEventDate,
  formatEventFilterDescription,
  formatPlaceSubtitle,
} from '@/components/entities/helpers';
import {
  ENTITY_META,
  EMPTY_ENTITY_FILTERS,
  type ContactListItem,
  type DocumentCollectionResponse,
  type DocumentListItem,
  type EntityFilterOption,
  type EntityFilters,
  type EntityKind,
  type EventListItem,
  type EventSearchResponse,
  type PlaceListItem,
} from '@/components/entities/types';
import {
  PROJECT_STATUSES,
  projectsPath,
  useProjectPage,
  type Project,
} from '@/components/projects/data';
import { RelationshipChips } from '@/components/RelationshipChips';
import {
  fetchContactGroups,
  matchesContactGroupSearch,
  type ContactGroup,
} from '@/utils/contactGroups';
import { normalizeSearch } from '@/utils/text';
import { theme } from '@/theme';

const EVENT_PAGE_SIZE = 30;
type ContactGroupRow = { isContactGroupRow: true; group: ContactGroup };
type EntityListRow =
  ContactListItem | ContactGroupRow | PlaceListItem | EventListItem | DocumentListItem | Project;

function getEventSortTime(event: EventListItem): number {
  if (!event.start_date) return Number.NEGATIVE_INFINITY;
  const timestamp = new Date(event.start_date).getTime();
  return Number.isNaN(timestamp) ? Number.NEGATIVE_INFINITY : timestamp;
}

function sortEventsByStartDateDesc(events: EventListItem[]): EventListItem[] {
  return [...events].sort((left, right) => {
    const timeDiff = getEventSortTime(right) - getEventSortTime(left);
    if (timeDiff !== 0) return timeDiff;
    return right.id.localeCompare(left.id);
  });
}

function appendIds(searchParams: URLSearchParams, key: string, values: string[]) {
  for (const value of values) {
    searchParams.append(key, value);
  }
}

function EntityChip({
  kind,
  selected,
  onPress,
}: {
  kind: EntityKind;
  selected: boolean;
  onPress: () => void;
}) {
  return (
    <Pressable
      onPress={onPress}
      accessibilityRole="button"
      accessibilityState={{ selected }}
      style={({ pressed }) => [
        styles.entityChip,
        selected && styles.entityChipSelected,
        pressed && styles.entityChipPressed,
      ]}
    >
      <Ionicons
        name={ENTITY_META[kind].icon}
        size={16}
        color={selected ? '#fff' : theme.colors.mutedInk}
      />
      <Text style={[styles.entityChipText, selected && styles.entityChipTextSelected]}>
        {ENTITY_META[kind].label}
      </Text>
    </Pressable>
  );
}

function ContactCard({
  contact,
  contactMap,
  token,
  filterSelected,
  onToggleFilter,
  onPress,
}: {
  contact: ContactListItem;
  contactMap: Map<string, string>;
  token: string | null;
  filterSelected: boolean;
  onToggleFilter: () => void;
  onPress: () => void;
}) {
  const subtitle = contact.emails?.[0] || contact.phones?.[0] || 'No primary contact info yet';
  const chips = (contact.relationships || []).slice(0, 3).map((relationship) => ({
    label: `${relationship.type} · ${contactMap.get(relationship.contact_id) ?? 'Unknown'}`,
  }));

  return (
    <Card variant="elevated">
      <View style={styles.rowShell}>
        <Pressable onPress={onPress} style={styles.contactCardTapArea}>
          <Avatar name={contact.display_name} uri={contact.avatar_url ?? undefined} token={token} />
          <View style={styles.cardBody}>
            <Text style={styles.cardTitle}>{contact.display_name}</Text>
            <Text style={styles.cardSubtitle}>{subtitle}</Text>
            <RelationshipChips chips={chips} />
          </View>
        </Pressable>
        <Pressable
          onPress={onToggleFilter}
          accessibilityRole="button"
          accessibilityLabel={
            filterSelected ? 'Remove contact from filter' : 'Add contact to filter'
          }
          style={({ pressed }) => [
            styles.filterToggleButton,
            filterSelected && styles.filterToggleButtonActive,
            pressed && styles.filterToggleButtonPressed,
          ]}
        >
          <Ionicons
            name={filterSelected ? 'remove-circle' : 'add-circle-outline'}
            size={20}
            color={filterSelected ? theme.colors.teal : theme.colors.mutedInk}
          />
        </Pressable>
      </View>
    </Card>
  );
}

function ContactGroupCard({ group, onPress }: { group: ContactGroup; onPress: () => void }) {
  return (
    <Card variant="elevated">
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={`${group.name}, ${group.member_count} ${group.member_count === 1 ? 'person' : 'people'}`}
        onPress={onPress}
        style={({ pressed }) => [styles.groupCard, pressed && styles.groupCardPressed]}
      >
        <View style={styles.groupAvatar}>
          <Ionicons name="people" size={20} color={theme.colors.teal} />
        </View>
        <View style={styles.cardBody}>
          <Text numberOfLines={1} style={styles.cardTitle}>
            {group.name}
          </Text>
          <Text style={styles.cardSubtitle}>
            {group.member_count} {group.member_count === 1 ? 'person' : 'people'}
          </Text>
        </View>
        <Ionicons name="chevron-forward" size={18} color={theme.colors.mutedInk} />
      </Pressable>
    </Card>
  );
}

function PlaceCard({
  place,
  filterSelected,
  onToggleFilter,
  onPress,
}: {
  place: PlaceListItem;
  filterSelected: boolean;
  onToggleFilter: () => void;
  onPress: () => void;
}) {
  return (
    <Card style={styles.simpleCard}>
      <View style={styles.rowShell}>
        <Pressable onPress={onPress} style={styles.simpleCardTapArea}>
          <View style={styles.cardBody}>
            <Text style={styles.cardTitle}>{place.name?.trim() || place.place_id}</Text>
            <Text style={styles.cardSubtitle}>{formatPlaceSubtitle(place)}</Text>
          </View>
        </Pressable>
        <Pressable
          onPress={onToggleFilter}
          accessibilityRole="button"
          accessibilityLabel={filterSelected ? 'Remove place from filter' : 'Add place to filter'}
          style={({ pressed }) => [
            styles.filterToggleButton,
            filterSelected && styles.filterToggleButtonActive,
            pressed && styles.filterToggleButtonPressed,
          ]}
        >
          <Ionicons
            name={filterSelected ? 'remove-circle' : 'add-circle-outline'}
            size={20}
            color={filterSelected ? theme.colors.teal : theme.colors.mutedInk}
          />
        </Pressable>
      </View>
    </Card>
  );
}

function EventCard({
  event,
  filterSelected,
  onToggleFilter,
  onPress,
}: {
  event: EventListItem;
  filterSelected: boolean;
  onToggleFilter: () => void;
  onPress: () => void;
}) {
  return (
    <Card style={styles.simpleCard}>
      <View style={styles.rowShell}>
        <Pressable onPress={onPress} style={styles.simpleCardTapArea}>
          <View style={styles.cardBody}>
            <Text style={styles.cardTitle}>
              {String(event.title || '').trim() || 'Untitled event'}
            </Text>
            {event.is_cancelled ? <Text style={styles.cardCancelled}>Canceled</Text> : null}
            <Text style={styles.cardSubtitle}>{formatEventDate(event.start_date)}</Text>
            {event.summary ? (
              <Text style={styles.cardMeta} numberOfLines={2}>
                {event.summary}
              </Text>
            ) : null}
          </View>
        </Pressable>
        <Pressable
          onPress={onToggleFilter}
          accessibilityRole="button"
          accessibilityLabel={filterSelected ? 'Remove event from filter' : 'Add event to filter'}
          style={({ pressed }) => [
            styles.filterToggleButton,
            filterSelected && styles.filterToggleButtonActive,
            pressed && styles.filterToggleButtonPressed,
          ]}
        >
          <Ionicons
            name={filterSelected ? 'remove-circle' : 'add-circle-outline'}
            size={20}
            color={filterSelected ? theme.colors.teal : theme.colors.mutedInk}
          />
        </Pressable>
      </View>
    </Card>
  );
}

function DocumentCard({
  document,
  filterSelected,
  onToggleFilter,
  onPress,
}: {
  document: DocumentListItem;
  filterSelected: boolean;
  onToggleFilter: () => void;
  onPress: () => void;
}) {
  const linkedCount = document.linked_contacts?.length ?? 0;
  return (
    <Card style={styles.simpleCard}>
      <View style={styles.rowShell}>
        <Pressable onPress={onPress} style={styles.simpleCardTapArea}>
          <View style={styles.cardBody}>
            <Text style={styles.cardTitle}>
              {document.title?.trim() || document.file_name || 'Untitled document'}
            </Text>
            <Text style={styles.cardSubtitle}>{formatDocumentDate(document.document_date)}</Text>
            <Text style={styles.cardMeta} numberOfLines={2}>
              {formatDocumentSubtitle(document)}
            </Text>
            {linkedCount > 0 ? (
              <Text style={styles.cardMeta}>
                {linkedCount} linked contact{linkedCount === 1 ? '' : 's'}
              </Text>
            ) : null}
          </View>
        </Pressable>
        <Pressable
          onPress={onToggleFilter}
          disabled={linkedCount === 0}
          accessibilityRole="button"
          accessibilityLabel={
            filterSelected
              ? 'Remove linked document contacts from filter'
              : 'Add linked document contacts to filter'
          }
          style={({ pressed }) => [
            styles.filterToggleButton,
            filterSelected && styles.filterToggleButtonActive,
            linkedCount === 0 && styles.filterToggleButtonDisabled,
            pressed && styles.filterToggleButtonPressed,
          ]}
        >
          <Ionicons
            name={filterSelected ? 'remove-circle' : 'add-circle-outline'}
            size={20}
            color={
              filterSelected
                ? theme.colors.teal
                : linkedCount === 0
                  ? theme.colors.line
                  : theme.colors.mutedInk
            }
          />
        </Pressable>
      </View>
    </Card>
  );
}

export default function EntitiesScreen() {
  const { token, name, email, photo } = useAuth();
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const tabBarHeight = useBottomTabBarHeight();
  const scrollY = React.useRef(new Animated.Value(0)).current;
  const chipScrollRef = React.useRef<ScrollView | null>(null);
  const chipLayoutsRef = React.useRef<Partial<Record<EntityKind, { x: number; width: number }>>>(
    {},
  );
  const chipScrollXRef = React.useRef(0);
  const chipViewportWidthRef = React.useRef(0);
  const hasLoadedOnceRef = React.useRef<Record<Exclude<EntityKind, 'projects'>, boolean>>({
    contacts: false,
    places: false,
    events: false,
    documents: false,
  });
  const requestVersionRef = React.useRef(0);
  const eventNextOffsetRef = React.useRef(0);
  const eventHasMoreRef = React.useRef(false);
  const eventLoadingMoreRef = React.useRef(false);

  const { entity } = useLocalSearchParams<{ entity?: string }>();
  const [selectedEntity, setSelectedEntity] = React.useState<EntityKind>(
    entity === 'projects' ? 'projects' : 'contacts',
  );
  const [archivedProjects, setArchivedProjects] = React.useState(false);
  React.useEffect(() => {
    if (entity === 'projects') setSelectedEntity('projects');
  }, [entity]);
  const [queries, setQueries] = React.useState<Record<EntityKind, string>>({
    contacts: '',
    places: '',
    events: '',
    projects: '',
    documents: '',
  });
  const [debouncedQueries, setDebouncedQueries] = React.useState(queries);
  const [filters, setFilters] = React.useState<EntityFilters>(EMPTY_ENTITY_FILTERS);
  const [showFilterSheet, setShowFilterSheet] = React.useState(false);
  const [contacts, setContacts] = React.useState<ContactListItem[]>([]);
  const [contactGroups, setContactGroups] = React.useState<ContactGroup[]>([]);
  const [addMenuOpen, setAddMenuOpen] = React.useState(false);
  const addMenuProgress = React.useRef(new Animated.Value(0)).current;
  const [places, setPlaces] = React.useState<PlaceListItem[]>([]);
  const [events, setEvents] = React.useState<EventListItem[]>([]);
  const [documents, setDocuments] = React.useState<DocumentListItem[]>([]);
  const [filterOptions, setFilterOptions] = React.useState<EntityFilterOption[]>([]);
  const [isLoading, setIsLoading] = React.useState(true);
  const [isRefreshing, setIsRefreshing] = React.useState(false);
  const [isLoadingMore, setIsLoadingMore] = React.useState(false);
  const [loadError, setLoadError] = React.useState<string | null>(null);
  const [focusTick, setFocusTick] = React.useState(0);

  const filterSignature = React.useMemo(() => JSON.stringify(filters), [filters]);
  const projectIds = React.useMemo(() => filters.projects.map(({ id }) => id), [filters.projects]);
  const query = queries[selectedEntity];
  const searchQuery = debouncedQueries[selectedEntity];
  const showingProjects = selectedEntity === 'projects';
  const projectPage = useProjectPage<Project>(
    projectsPath +
      '?archived=' +
      archivedProjects +
      '&q=' +
      encodeURIComponent(debouncedQueries.projects.trim()),
    'projects',
    showingProjects,
  );

  React.useEffect(() => {
    const timeout = setTimeout(() => setDebouncedQueries(queries), 350);
    return () => clearTimeout(timeout);
  }, [queries]);

  const combinedFilterOptions = React.useMemo(() => {
    const optionsByKey = new Map<string, EntityFilterOption>();
    for (const option of filterOptions) {
      optionsByKey.set(`${option.kind}:${option.id}`, option);
    }
    for (const contact of contacts) {
      optionsByKey.set(`contacts:${contact.contact_id}`, {
        id: contact.contact_id,
        kind: 'contacts',
        label: contact.display_name,
        description:
          contact.emails?.[0] ||
          contact.phones?.[0] ||
          contact.tags?.slice(0, 2).join(' • ') ||
          null,
      });
    }
    for (const place of places) {
      optionsByKey.set(`places:${place.place_id}`, {
        id: place.place_id,
        kind: 'places',
        label: place.name?.trim() || place.place_id,
        description: formatPlaceSubtitle(place),
      });
    }
    for (const event of events) {
      optionsByKey.set(`events:${event.id}`, {
        id: event.id,
        kind: 'events',
        label: String(event.title || '').trim() || 'Untitled event',
        description: formatEventFilterDescription(event),
      });
    }
    for (const document of documents) {
      optionsByKey.set(`documents:${document.document_id}`, {
        id: document.document_id,
        kind: 'documents',
        label: document.title?.trim() || document.file_name || 'Untitled document',
        description: formatDocumentSubtitle(document),
      });
    }
    return Array.from(optionsByKey.values());
  }, [contacts, documents, events, filterOptions, places]);
  const contactMap = React.useMemo(() => {
    const map = new Map<string, string>();
    combinedFilterOptions.forEach((option) => {
      if (option.kind === 'contacts') {
        map.set(option.id, option.label);
      }
    });
    return map;
  }, [combinedFilterOptions]);
  const optionMap = React.useMemo(
    () => buildFilterOptionMaps(combinedFilterOptions),
    [combinedFilterOptions],
  );
  const activeFilterChips = React.useMemo(
    () => buildActiveFilterChips(filters, optionMap),
    [filters, optionMap],
  );
  const activeFilterCount = React.useMemo(() => countActiveFilters(filters), [filters]);
  const listData = React.useMemo<EntityListRow[]>(() => {
    if (selectedEntity === 'contacts') {
      const matchingMembers = projectIds.length ? new Set(contacts.map((c) => c.contact_id)) : null;
      const matchingGroups = contactGroups
        .filter(
          (group) =>
            !matchingMembers || group.members.some((m) => matchingMembers.has(m.contact_id)),
        )
        .filter((group) => matchesContactGroupSearch(group, query))
        .map((group): ContactGroupRow => ({ isContactGroupRow: true, group }));
      const visibleContacts = filters.groupsOnly ? [] : contacts;
      return [...visibleContacts, ...matchingGroups].sort((left, right) => {
        const leftName = 'isContactGroupRow' in left ? left.group.name : left.display_name;
        const rightName = 'isContactGroupRow' in right ? right.group.name : right.display_name;
        return normalizeSearch(leftName).localeCompare(normalizeSearch(rightName));
      });
    }
    if (selectedEntity === 'projects') return projectPage.items;
    if (selectedEntity === 'places') return places;
    if (selectedEntity === 'documents') return documents;
    return events;
  }, [
    contactGroups,
    contacts,
    documents,
    events,
    filters.groupsOnly,
    projectIds,
    projectPage.items,
    places,
    query,
    selectedEntity,
  ]);

  const loadFilterOptions = React.useCallback(async () => {
    try {
      const [contactsResult, placesResult, eventsResult] = await Promise.all([
        apiFetch('/mobile/contacts'),
        apiFetch('/mobile/places?limit=500'),
        apiFetch('/mobile/events/search?limit=50'),
      ]);
      const nextOptions: EntityFilterOption[] = [];
      const contactItems = ((contactsResult as { contacts?: ContactListItem[] }).contacts ||
        []) as ContactListItem[];
      const placeItems = ((placesResult as { places?: PlaceListItem[] }).places ||
        []) as PlaceListItem[];
      const eventItems = sortEventsByStartDateDesc(
        ((eventsResult as EventSearchResponse).events || []) as EventListItem[],
      );

      contactItems.forEach((contact) => {
        nextOptions.push({
          id: contact.contact_id,
          kind: 'contacts',
          label: contact.display_name,
          description:
            contact.emails?.[0] ||
            contact.phones?.[0] ||
            contact.tags?.slice(0, 2).join(' • ') ||
            null,
        });
      });
      placeItems.forEach((place) => {
        nextOptions.push({
          id: place.place_id,
          kind: 'places',
          label: place.name?.trim() || place.place_id,
          description: formatPlaceSubtitle(place),
        });
      });
      eventItems.forEach((event) => {
        nextOptions.push({
          id: event.id,
          kind: 'events',
          label: String(event.title || '').trim() || 'Untitled event',
          description: formatEventFilterDescription(event),
        });
      });
      setFilterOptions(nextOptions);
    } catch (error) {
      console.warn('[entities] filter options load failed', error);
    }
  }, []);

  const loadContactGroups = React.useCallback(async () => {
    try {
      setContactGroups(await fetchContactGroups());
    } catch (error) {
      console.warn('[entities] contact groups load failed', error);
      setContactGroups([]);
    }
  }, []);

  const isFilterSelected = React.useCallback(
    (kind: EntityKind, id: string) => {
      if (kind === 'contacts') return filters.contactIds.includes(id);
      if (kind === 'places') return filters.placeIds.includes(id);
      if (kind === 'projects') return projectIds.includes(id);
      if (kind === 'documents') {
        const document = documents.find((item) => item.document_id === id);
        const linkedContactIds = (document?.linked_contacts || []).map(
          (contact) => contact.contact_id,
        );
        return (
          linkedContactIds.length > 0 &&
          linkedContactIds.every((contactId) => filters.contactIds.includes(contactId))
        );
      }
      return filters.eventIds.includes(id);
    },
    [documents, filters.contactIds, filters.eventIds, filters.placeIds, projectIds],
  );

  const toggleFilter = React.useCallback(
    (kind: EntityKind, id: string, label?: string) => {
      setFilters((current) => {
        if (kind === 'projects') {
          const projects = current.projects.some((p) => p.id === id)
            ? current.projects.filter((p) => p.id !== id)
            : [...current.projects, { id, label: label ?? id }];
          return { ...current, projects };
        }
        if (kind === 'documents') {
          const document = documents.find((item) => item.document_id === id);
          const linkedContactIds = (document?.linked_contacts || [])
            .map((contact) => contact.contact_id)
            .filter(Boolean);
          if (linkedContactIds.length === 0) {
            return current;
          }
          const allSelected = linkedContactIds.every((contactId) =>
            current.contactIds.includes(contactId),
          );
          const nextContactIds = allSelected
            ? current.contactIds.filter((contactId) => !linkedContactIds.includes(contactId))
            : Array.from(new Set([...current.contactIds, ...linkedContactIds]));
          return {
            ...current,
            contactIds: nextContactIds,
          };
        }
        const key =
          kind === 'contacts' ? 'contactIds' : kind === 'places' ? 'placeIds' : 'eventIds';
        const nextValues = current[key].includes(id)
          ? current[key].filter((value) => value !== id)
          : current[key].concat(id);
        return {
          ...current,
          [key]: nextValues,
        };
      });
    },
    [documents],
  );

  const buildCommonSearchParams = React.useCallback(() => {
    const searchParams = new URLSearchParams();
    const trimmed = searchQuery.trim();
    if (trimmed) {
      searchParams.set('query', trimmed);
    }
    if (selectedEntity !== 'contacts') {
      appendIds(searchParams, 'contact_ids', filters.contactIds);
    }
    if (selectedEntity !== 'places') {
      appendIds(searchParams, 'place_ids', filters.placeIds);
    }
    if (selectedEntity !== 'events') {
      appendIds(searchParams, 'event_ids', filters.eventIds);
    }
    appendIds(searchParams, 'project_ids', projectIds);
    return searchParams;
  }, [
    filters.contactIds,
    filters.eventIds,
    filters.placeIds,
    projectIds,
    searchQuery,
    selectedEntity,
  ]);

  const loadContacts = React.useCallback(
    async ({ showInitialLoader = false, showRefreshSpinner = false } = {}) => {
      const requestId = ++requestVersionRef.current;
      if (showInitialLoader) setIsLoading(true);
      if (showRefreshSpinner) setIsRefreshing(true);
      setLoadError(null);
      try {
        const searchParams = buildCommonSearchParams();
        if (searchQuery.trim()) searchParams.set('include_knowledge', 'false');
        const path = searchParams.toString()
          ? `/mobile/contacts?${searchParams.toString()}`
          : '/mobile/contacts';
        const result = (await apiFetch(path)) as { contacts?: ContactListItem[] };
        if (requestId !== requestVersionRef.current) return;
        setContacts(result.contacts ?? []);
      } catch (error) {
        if (requestId !== requestVersionRef.current) return;
        console.warn('[entities] contacts load failed', error);
        setLoadError('Unable to load contacts. Pull to refresh.');
      } finally {
        if (requestId === requestVersionRef.current) {
          setIsLoading(false);
          setIsRefreshing(false);
        }
      }
    },
    [buildCommonSearchParams, searchQuery],
  );

  const loadPlaces = React.useCallback(
    async ({ showInitialLoader = false, showRefreshSpinner = false } = {}) => {
      const requestId = ++requestVersionRef.current;
      if (showInitialLoader) setIsLoading(true);
      if (showRefreshSpinner) setIsRefreshing(true);
      setLoadError(null);
      try {
        const searchParams = buildCommonSearchParams();
        searchParams.set('limit', '500');
        if (searchQuery.trim()) {
          searchParams.set('q', searchQuery.trim());
          searchParams.delete('query');
        }
        const result = (await apiFetch(`/mobile/places?${searchParams.toString()}`)) as {
          places?: PlaceListItem[];
        };
        if (requestId !== requestVersionRef.current) return;
        setPlaces(result.places ?? []);
      } catch (error) {
        if (requestId !== requestVersionRef.current) return;
        console.warn('[entities] places load failed', error);
        setLoadError('Unable to load places. Pull to refresh.');
      } finally {
        if (requestId === requestVersionRef.current) {
          setIsLoading(false);
          setIsRefreshing(false);
        }
      }
    },
    [buildCommonSearchParams, searchQuery],
  );

  const loadEvents = React.useCallback(
    async ({ showInitialLoader = false, showRefreshSpinner = false, append = false } = {}) => {
      if (append && (eventLoadingMoreRef.current || !eventHasMoreRef.current)) {
        return;
      }

      const requestId = ++requestVersionRef.current;
      const offset = append ? eventNextOffsetRef.current : 0;
      if (append) {
        eventLoadingMoreRef.current = true;
        setIsLoadingMore(true);
      } else {
        eventNextOffsetRef.current = 0;
        eventHasMoreRef.current = false;
      }
      if (showInitialLoader) setIsLoading(true);
      if (showRefreshSpinner) setIsRefreshing(true);
      setLoadError(null);

      try {
        const searchParams = buildCommonSearchParams();
        searchParams.set('limit', String(EVENT_PAGE_SIZE));
        searchParams.set('offset', String(offset));
        if (filters.includeFutureEvents) {
          searchParams.set('include_future', 'true');
        }
        const result = (await apiFetch(
          `/mobile/events/search?${searchParams.toString()}`,
        )) as EventSearchResponse;
        if (requestId !== requestVersionRef.current) return;
        const incomingEvents = sortEventsByStartDateDesc(result.events ?? []);
        setEvents((current) => {
          if (!append) return incomingEvents;
          const seen = new Set(current.map((event) => event.id));
          return sortEventsByStartDateDesc(
            current.concat(incomingEvents.filter((event) => !seen.has(event.id))),
          );
        });
        eventNextOffsetRef.current =
          typeof result.next_offset === 'number'
            ? result.next_offset
            : offset + incomingEvents.length;
        eventHasMoreRef.current = Boolean(result.has_more);
      } catch (error) {
        if (requestId !== requestVersionRef.current) return;
        console.warn('[entities] events load failed', error);
        setLoadError('Unable to load events. Pull to refresh.');
      } finally {
        if (requestId === requestVersionRef.current) {
          setIsLoading(false);
          setIsRefreshing(false);
          setIsLoadingMore(false);
          eventLoadingMoreRef.current = false;
        }
      }
    },
    [buildCommonSearchParams, filters.includeFutureEvents],
  );

  const loadDocuments = React.useCallback(
    async ({ showInitialLoader = false, showRefreshSpinner = false } = {}) => {
      const requestId = ++requestVersionRef.current;
      if (showInitialLoader) setIsLoading(true);
      if (showRefreshSpinner) setIsRefreshing(true);
      setLoadError(null);
      try {
        let result: DocumentCollectionResponse;
        if (searchQuery.trim()) {
          result = (await apiFetch('/mobile/documents/search', {
            method: 'POST',
            body: JSON.stringify({
              query: searchQuery.trim(),
              contact_ids: filters.contactIds,
              project_ids: projectIds,
              limit: 50,
            }),
          })) as DocumentCollectionResponse;
        } else {
          const searchParams = new URLSearchParams({ limit: '100' });
          appendIds(searchParams, 'contact_ids', filters.contactIds);
          appendIds(searchParams, 'project_ids', projectIds);
          result = (await apiFetch(
            `/mobile/documents?${searchParams.toString()}`,
          )) as DocumentCollectionResponse;
        }
        if (requestId !== requestVersionRef.current) return;
        setDocuments(result.documents ?? []);
      } catch (error) {
        if (requestId !== requestVersionRef.current) return;
        console.warn('[entities] documents load failed', error);
        setLoadError('Unable to load documents. Pull to refresh.');
      } finally {
        if (requestId === requestVersionRef.current) {
          setIsLoading(false);
          setIsRefreshing(false);
        }
      }
    },
    [filters.contactIds, projectIds, searchQuery],
  );

  const loadCurrentEntity = React.useCallback(
    async ({ showInitialLoader = false, showRefreshSpinner = false, append = false } = {}) => {
      if (selectedEntity === 'contacts') {
        await loadContacts({ showInitialLoader, showRefreshSpinner });
        return;
      }
      if (selectedEntity === 'places') {
        await loadPlaces({ showInitialLoader, showRefreshSpinner });
        return;
      }
      if (selectedEntity === 'documents') {
        await loadDocuments({ showInitialLoader, showRefreshSpinner });
        return;
      }
      await loadEvents({ showInitialLoader, showRefreshSpinner, append });
    },
    [loadContacts, loadDocuments, loadEvents, loadPlaces, selectedEntity],
  );

  useFocusEffect(
    React.useCallback(() => {
      setFocusTick((current) => current + 1);
      void loadFilterOptions();
      void loadContactGroups();
      return undefined;
    }, [loadContactGroups, loadFilterOptions]),
  );

  React.useEffect(() => {
    Animated.timing(addMenuProgress, {
      toValue: addMenuOpen ? 1 : 0,
      duration: addMenuOpen ? 230 : 170,
      easing: addMenuOpen ? Easing.out(Easing.cubic) : Easing.in(Easing.cubic),
      useNativeDriver: true,
    }).start();
  }, [addMenuOpen, addMenuProgress]);

  React.useEffect(() => {
    if (showingProjects) return;
    const shouldShowInitialLoader = !hasLoadedOnceRef.current[selectedEntity];
    void loadCurrentEntity({ showInitialLoader: shouldShowInitialLoader });
    hasLoadedOnceRef.current[selectedEntity] = true;
  }, [focusTick, filterSignature, loadCurrentEntity, selectedEntity, showingProjects]);

  const handleRefresh = React.useCallback(() => {
    void loadCurrentEntity({ showRefreshSpinner: true });
  }, [loadCurrentEntity]);

  const handleRemoveActiveFilter = React.useCallback(
    (kind: EntityKind, id: string) => {
      toggleFilter(kind, id);
    },
    [toggleFilter],
  );

  const ensureChipVisible = React.useCallback((kind: EntityKind) => {
    const layout = chipLayoutsRef.current[kind];
    const viewportWidth = chipViewportWidthRef.current;
    const currentScrollX = chipScrollXRef.current;
    if (!layout || !viewportWidth || !chipScrollRef.current) {
      return;
    }
    const chipStart = layout.x;
    const chipEnd = layout.x + layout.width;
    const viewportStart = currentScrollX;
    const viewportEnd = currentScrollX + viewportWidth;

    if (chipStart >= viewportStart && chipEnd <= viewportEnd) {
      return;
    }

    let targetX = currentScrollX;
    if (chipStart < viewportStart) {
      targetX = Math.max(0, chipStart);
    } else if (chipEnd > viewportEnd) {
      targetX = Math.max(0, chipEnd - viewportWidth);
    }

    if (Math.abs(targetX - currentScrollX) < 2) {
      return;
    }

    chipScrollRef.current.scrollTo({ x: targetX, animated: true });
  }, []);

  const handleChipPress = React.useCallback(
    (kind: EntityKind) => {
      setAddMenuOpen(false);
      setSelectedEntity(kind);
      ensureChipVisible(kind);
    },
    [ensureChipVisible],
  );

  const handleChipLayout = React.useCallback(
    (kind: EntityKind, event: LayoutChangeEvent) => {
      const { x, width } = event.nativeEvent.layout;
      chipLayoutsRef.current[kind] = { x, width };
      if (kind === selectedEntity) ensureChipVisible(kind);
    },
    [selectedEntity, ensureChipVisible],
  );

  const listHeader = (
    <View style={styles.header}>
      <ScrollView
        ref={chipScrollRef}
        horizontal
        showsHorizontalScrollIndicator={false}
        contentContainerStyle={styles.entityChipRow}
        onLayout={(event) => {
          chipViewportWidthRef.current = event.nativeEvent.layout.width;
          ensureChipVisible(selectedEntity);
        }}
        onScroll={(event) => {
          chipScrollXRef.current = event.nativeEvent.contentOffset.x;
        }}
        scrollEventThrottle={16}
      >
        {(['contacts', 'places', 'events', 'projects', 'documents'] as const).map((kind) => (
          <View key={kind} onLayout={(event) => handleChipLayout(kind, event)}>
            <EntityChip
              key={kind}
              kind={kind}
              selected={selectedEntity === kind}
              onPress={() => handleChipPress(kind)}
            />
          </View>
        ))}
      </ScrollView>

      <View style={styles.searchRow}>
        <View style={styles.searchInputWrap}>
          <Ionicons name="search-outline" size={18} color={theme.colors.mutedInk} />
          <TextInput
            value={query}
            onChangeText={(value) =>
              setQueries((current) => ({
                ...current,
                [selectedEntity]: value,
              }))
            }
            maxLength={showingProjects ? 200 : undefined}
            placeholder={ENTITY_META[selectedEntity].placeholder}
            placeholderTextColor={theme.colors.mutedInk}
            style={styles.searchInput}
          />
          {query ? (
            <Pressable
              onPress={() =>
                setQueries((current) => ({
                  ...current,
                  [selectedEntity]: '',
                }))
              }
              accessibilityRole="button"
              accessibilityLabel="Clear search"
              style={({ pressed }) => [
                styles.clearSearchButton,
                pressed && styles.clearSearchButtonPressed,
              ]}
            >
              <Ionicons name="close-circle" size={18} color={theme.colors.mutedInk} />
            </Pressable>
          ) : null}
        </View>
        {showingProjects ? (
          <Pressable
            accessibilityRole="button"
            accessibilityState={{ selected: archivedProjects }}
            accessibilityLabel="Show archived projects"
            onPress={() => setArchivedProjects(!archivedProjects)}
            style={[styles.entityChip, archivedProjects && styles.entityChipSelected]}
          >
            <Ionicons
              name="archive-outline"
              size={16}
              color={archivedProjects ? '#fff' : theme.colors.mutedInk}
            />
            <Text
              style={[styles.entityChipText, archivedProjects && styles.entityChipTextSelected]}
            >
              Archived
            </Text>
          </Pressable>
        ) : null}
        <Pressable
          onPress={() => setShowFilterSheet(true)}
          accessibilityRole="button"
          accessibilityLabel="Open filters"
          style={({ pressed }) => [
            styles.filterButton,
            activeFilterCount > 0 && styles.filterButtonActive,
            pressed && styles.filterButtonPressed,
          ]}
        >
          <Ionicons
            name="options-outline"
            size={20}
            color={activeFilterCount > 0 ? theme.colors.teal : theme.colors.ink}
          />
          {activeFilterCount ? (
            <View style={styles.filterBadge}>
              <Text style={styles.filterBadgeText}>{activeFilterCount}</Text>
            </View>
          ) : null}
        </Pressable>
      </View>
    </View>
  );

  return (
    <KeyboardAvoidingView
      style={styles.container}
      behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
    >
      <FlatList<EntityListRow>
        data={listData}
        automaticallyAdjustKeyboardInsets
        keyboardShouldPersistTaps="handled"
        keyboardDismissMode="on-drag"
        keyExtractor={(item) => {
          if ('isContactGroupRow' in item) return `group:${item.group.group_id}`;
          if ('project_id' in item) return item.project_id;
          if ('contact_id' in item) return item.contact_id;
          if ('place_id' in item) return item.place_id;
          if ('document_id' in item) return item.document_id;
          return item.id;
        }}
        onScroll={Animated.event([{ nativeEvent: { contentOffset: { y: scrollY } } }], {
          useNativeDriver: false,
        })}
        scrollEventThrottle={16}
        refreshing={showingProjects ? projectPage.refreshing : isRefreshing}
        onRefresh={showingProjects ? projectPage.refresh : handleRefresh}
        onEndReachedThreshold={0.35}
        onEndReached={
          showingProjects
            ? projectPage.failed
              ? undefined
              : projectPage.loadMore
            : selectedEntity === 'events'
              ? () => void loadEvents({ append: true })
              : undefined
        }
        progressViewOffset={insets.top + COLLAPSING_TOP_BAR_HEIGHT + 16}
        contentContainerStyle={[
          styles.listContent,
          {
            paddingTop: insets.top + COLLAPSING_TOP_BAR_HEIGHT + COLLAPSING_CONTENT_TOP_PADDING,
            paddingBottom: insets.bottom + tabBarHeight + 122,
          },
        ]}
        ListHeaderComponent={listHeader}
        ListEmptyComponent={
          (showingProjects ? projectPage.loading : isLoading) ? (
            <ActivityIndicator size="small" color={theme.colors.accent} style={styles.loader} />
          ) : (showingProjects ? projectPage.failed : loadError) ? (
            <Text style={[styles.empty, styles.errorText]}>
              {showingProjects ? 'Unable to load projects. Pull to refresh.' : loadError}
            </Text>
          ) : (
            <Text style={styles.empty}>
              No{' '}
              {selectedEntity === 'contacts' && filters.groupsOnly
                ? 'groups'
                : ENTITY_META[selectedEntity].label.toLowerCase()}{' '}
              found.
            </Text>
          )
        }
        ListFooterComponent={
          showingProjects && projectPage.items.length > 0 && projectPage.failed ? (
            <Pressable
              style={styles.entityChip}
              accessibilityRole="button"
              disabled={projectPage.loading}
              onPress={projectPage.loadMore}
            >
              <Text style={styles.entityChipText}>Retry loading projects</Text>
            </Pressable>
          ) : (
              showingProjects
                ? projectPage.loading && projectPage.items.length > 0 && !projectPage.refreshing
                : isLoadingMore
            ) ? (
            <ActivityIndicator size="small" color={theme.colors.accent} style={styles.loader} />
          ) : null
        }
        renderItem={({ item }) => {
          if ('project_id' in item) {
            const selected = isFilterSelected('projects', item.project_id);
            return (
              <Card variant="elevated" style={styles.simpleCard}>
                <View style={styles.rowShell}>
                  <Pressable
                    accessibilityRole="button"
                    style={styles.simpleCardTapArea}
                    onPress={() =>
                      router.push(('/projects/' + encodeURIComponent(item.project_id)) as Href)
                    }
                  >
                    <View style={styles.cardBody}>
                      <Text style={styles.cardTitle}>{item.title}</Text>
                      <Text style={styles.cardMeta}>{PROJECT_STATUSES[item.status]}</Text>
                      {item.goal || item.description ? (
                        <Text numberOfLines={2} style={styles.cardSubtitle}>
                          {item.goal || item.description}
                        </Text>
                      ) : null}
                    </View>
                    <Ionicons name="chevron-forward" size={18} color={theme.colors.mutedInk} />
                  </Pressable>
                  <Pressable
                    accessibilityRole="button"
                    accessibilityLabel={
                      selected ? 'Remove project from filter' : 'Add project to filter'
                    }
                    accessibilityState={{ selected }}
                    onPress={() => toggleFilter('projects', item.project_id, item.title)}
                    style={({ pressed }) => [
                      styles.filterToggleButton,
                      selected && styles.filterToggleButtonActive,
                      pressed && styles.filterToggleButtonPressed,
                    ]}
                  >
                    <Ionicons
                      name={selected ? 'remove-circle' : 'add-circle-outline'}
                      size={20}
                      color={selected ? theme.colors.teal : theme.colors.mutedInk}
                    />
                  </Pressable>
                </View>
              </Card>
            );
          }
          if (selectedEntity === 'contacts') {
            if ('isContactGroupRow' in item) {
              return (
                <ContactGroupCard
                  group={item.group}
                  onPress={() =>
                    router.push(
                      `/contact-groups/${encodeURIComponent(item.group.group_id)}` as Href,
                    )
                  }
                />
              );
            }
            const contact = item as ContactListItem;
            return (
              <ContactCard
                contact={contact}
                contactMap={contactMap}
                token={token}
                filterSelected={isFilterSelected('contacts', contact.contact_id)}
                onToggleFilter={() => toggleFilter('contacts', contact.contact_id)}
                onPress={() =>
                  router.push({
                    pathname: '/contacts/[contactId]',
                    params: { contactId: contact.contact_id },
                  })
                }
              />
            );
          }

          if (selectedEntity === 'places') {
            const place = item as PlaceListItem;
            return (
              <PlaceCard
                place={place}
                filterSelected={isFilterSelected('places', place.place_id)}
                onToggleFilter={() => toggleFilter('places', place.place_id)}
                onPress={() =>
                  router.push({
                    pathname: '/places/[placeId]',
                    params: { placeId: place.place_id },
                  })
                }
              />
            );
          }

          if (selectedEntity === 'documents') {
            const document = item as DocumentListItem;
            return (
              <DocumentCard
                document={document}
                filterSelected={isFilterSelected('documents', document.document_id)}
                onToggleFilter={() => toggleFilter('documents', document.document_id)}
                onPress={() =>
                  router.push({
                    pathname: '/documents/[documentId]',
                    params: { documentId: document.document_id },
                  })
                }
              />
            );
          }

          const event = item as EventListItem;
          return (
            <EventCard
              event={event}
              filterSelected={isFilterSelected('events', event.id)}
              onToggleFilter={() => toggleFilter('events', event.id)}
              onPress={() =>
                router.push({
                  pathname: '/events/[eventId]',
                  params: { eventId: event.id },
                })
              }
            />
          );
        }}
      />

      <CollapsingTopBar
        title="Entities"
        secondaryTitle="Skim through your entities"
        scrollY={scrollY}
        profileName={name || email || 'You'}
        profilePhoto={photo}
        token={token}
        onPressProfile={() => router.push('/settings')}
      />

      {selectedEntity === 'contacts' ? (
        <>
          <Animated.View
            pointerEvents={addMenuOpen ? 'auto' : 'none'}
            style={[
              styles.addMenuScrim,
              { opacity: addMenuProgress.interpolate({ inputRange: [0, 1], outputRange: [0, 1] }) },
            ]}
          >
            <Pressable
              accessibilityRole="button"
              accessibilityLabel="Close add menu"
              style={StyleSheet.absoluteFill}
              onPress={() => setAddMenuOpen(false)}
            />
          </Animated.View>
          <Animated.View
            pointerEvents={addMenuOpen ? 'auto' : 'none'}
            style={[
              styles.addMenu,
              { bottom: insets.bottom + tabBarHeight + 92 },
              {
                opacity: addMenuProgress,
                transform: [
                  {
                    translateY: addMenuProgress.interpolate({
                      inputRange: [0, 1],
                      outputRange: [18, 0],
                    }),
                  },
                ],
              },
            ]}
          >
            <Pressable
              accessibilityRole="button"
              onPress={() => {
                setAddMenuOpen(false);
                router.push('/contacts/new');
              }}
              style={({ pressed }) => [styles.addMenuItem, pressed && styles.addMenuItemPressed]}
            >
              <Text style={styles.addMenuLabel}>Single contact</Text>
              <View style={styles.addMenuIcon}>
                <Ionicons name="person-add-outline" size={19} color="#fff" />
              </View>
            </Pressable>
            <Pressable
              accessibilityRole="button"
              onPress={() => {
                setAddMenuOpen(false);
                router.push('/contact-groups/new' as Href);
              }}
              style={({ pressed }) => [styles.addMenuItem, pressed && styles.addMenuItemPressed]}
            >
              <Text style={styles.addMenuLabel}>Group</Text>
              <View style={styles.addMenuIcon}>
                <Ionicons name="people-outline" size={19} color="#fff" />
              </View>
            </Pressable>
          </Animated.View>
          <Pressable
            onPress={() => setAddMenuOpen((open) => !open)}
            accessibilityRole="button"
            accessibilityLabel={addMenuOpen ? 'Close add menu' : 'Add contact or group'}
            accessibilityState={{ expanded: addMenuOpen }}
            style={({ pressed }) => [
              styles.fab,
              { bottom: insets.bottom + tabBarHeight + 24 },
              pressed && styles.fabPressed,
            ]}
          >
            <Animated.View
              style={{
                transform: [
                  {
                    rotate: addMenuProgress.interpolate({
                      inputRange: [0, 1],
                      outputRange: ['0deg', '45deg'],
                    }),
                  },
                ],
              }}
            >
              <Ionicons name="add" size={26} color="#fff" />
            </Animated.View>
          </Pressable>
        </>
      ) : selectedEntity === 'places' ||
        selectedEntity === 'documents' ||
        (showingProjects && !archivedProjects) ? (
        <Pressable
          onPress={() =>
            router.push(
              showingProjects
                ? ('/projects/new' as Href)
                : selectedEntity === 'documents'
                  ? '/documents/new'
                  : '/places/new',
            )
          }
          accessibilityRole="button"
          accessibilityLabel={
            showingProjects
              ? 'Create project'
              : selectedEntity === 'documents'
                ? 'Upload document'
                : 'Create place'
          }
          style={({ pressed }) => [
            styles.fab,
            { bottom: insets.bottom + tabBarHeight + 24 },
            pressed && styles.fabPressed,
          ]}
        >
          <Ionicons name="add" size={24} color="#fff" />
        </Pressable>
      ) : null}

      <EntityFilterSheet
        visible={showFilterSheet}
        filters={filters}
        chips={activeFilterChips}
        onApply={setFilters}
        onRemove={handleRemoveActiveFilter}
        onClose={() => setShowFilterSheet(false)}
      />
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  container: {
    flex: 1,
    backgroundColor: theme.colors.background,
  },
  listContent: {
    paddingHorizontal: 20,
    gap: 14,
  },
  header: {
    paddingTop: COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
    paddingBottom: 12,
    gap: 12,
  },
  entityChipRow: {
    gap: 10,
    paddingRight: 20,
  },
  entityChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    borderRadius: 999,
    borderWidth: 1,
    borderColor: theme.colors.line,
    backgroundColor: 'rgba(255,255,255,0.78)',
    paddingHorizontal: 14,
    paddingVertical: 10,
  },
  entityChipSelected: {
    borderColor: theme.colors.accentDeep,
    backgroundColor: theme.colors.accentDeep,
  },
  entityChipPressed: {
    opacity: 0.82,
  },
  entityChipText: {
    fontSize: 14,
    fontWeight: '600',
    color: theme.colors.ink,
  },
  entityChipTextSelected: {
    color: '#fff',
  },
  searchRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
  },
  searchInputWrap: {
    flex: 1,
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
    borderWidth: 1,
    borderColor: theme.colors.line,
    backgroundColor: '#fff',
    borderRadius: theme.radius.lg,
    paddingHorizontal: 14,
    paddingVertical: 2,
  },
  searchInput: {
    flex: 1,
    paddingVertical: 12,
    color: theme.colors.ink,
  },
  clearSearchButton: {
    marginLeft: 4,
    paddingVertical: 6,
    paddingLeft: 4,
  },
  clearSearchButtonPressed: {
    opacity: 0.7,
  },
  filterButton: {
    width: 48,
    height: 48,
    borderRadius: 16,
    alignItems: 'center',
    justifyContent: 'center',
    borderWidth: 1,
    borderColor: theme.colors.line,
    backgroundColor: '#fff',
  },
  filterButtonActive: {
    borderColor: theme.colors.teal,
    backgroundColor: '#f4faf9',
  },
  filterButtonPressed: {
    opacity: 0.84,
  },
  filterBadge: {
    position: 'absolute',
    top: 7,
    right: 7,
    minWidth: 18,
    height: 18,
    borderRadius: 9,
    paddingHorizontal: 4,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: theme.colors.accent,
  },
  filterBadgeText: {
    fontSize: 10,
    fontWeight: '700',
    color: '#fff',
  },
  contactCardTapArea: {
    flexDirection: 'row',
    gap: 14,
    padding: 16,
    borderRadius: theme.radius.lg,
    flex: 1,
  },
  simpleCard: {
    padding: 0,
    overflow: 'hidden',
  },
  rowShell: {
    flexDirection: 'row',
    alignItems: 'stretch',
    borderRadius: theme.radius.lg,
    overflow: 'hidden',
  },
  simpleCardTapArea: {
    borderRadius: theme.radius.lg,
    paddingHorizontal: 14,
    paddingVertical: 14,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 12,
    flex: 1,
  },
  filterToggleButton: {
    width: 48,
    alignItems: 'center',
    justifyContent: 'center',
    borderLeftWidth: 1,
    borderLeftColor: theme.colors.line,
    backgroundColor: 'rgba(255,255,255,0.7)',
  },
  filterToggleButtonActive: {
    backgroundColor: '#f4faf9',
  },
  filterToggleButtonDisabled: {
    opacity: 0.45,
  },
  filterToggleButtonPressed: {
    opacity: 0.82,
  },
  cardBody: {
    flex: 1,
    gap: 5,
  },
  cardTitle: {
    fontSize: 16,
    fontWeight: '700',
    color: theme.colors.ink,
  },
  cardCancelled: {
    color: theme.colors.accent,
    fontSize: 12,
    fontWeight: '700',
  },
  cardSubtitle: {
    fontSize: 13,
    color: theme.colors.mutedInk,
  },
  cardMeta: {
    fontSize: 13,
    color: theme.colors.mutedInk,
    marginTop: 1,
  },
  empty: {
    fontSize: 14,
    color: theme.colors.mutedInk,
    textAlign: 'center',
    marginTop: 22,
  },
  errorText: {
    color: theme.colors.accent,
  },
  loader: {
    marginTop: 24,
  },
  fab: {
    position: 'absolute',
    right: 22,
    zIndex: 10,
    width: 56,
    height: 56,
    borderRadius: 28,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: theme.colors.accent,
    shadowColor: '#0f1113',
    shadowOpacity: 0.32,
    shadowRadius: 16,
    shadowOffset: { width: 0, height: 8 },
    elevation: 8,
  },
  fabPressed: {
    transform: [{ scale: 0.97 }],
    shadowOpacity: 0.18,
  },
  addMenuScrim: {
    ...StyleSheet.absoluteFillObject,
    backgroundColor: 'rgba(247, 242, 236, 0.88)',
    zIndex: 8,
  },
  addMenu: {
    position: 'absolute',
    right: 22,
    alignItems: 'flex-end',
    gap: 10,
    zIndex: 9,
  },
  addMenuItem: {
    minHeight: 48,
    paddingLeft: 13,
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
  },
  addMenuItemPressed: {
    opacity: 0.75,
  },
  addMenuIcon: {
    width: 48,
    height: 48,
    borderRadius: 24,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: theme.colors.accent,
    shadowColor: '#111',
    shadowOpacity: 0.2,
    shadowRadius: 7,
    shadowOffset: { width: 0, height: 3 },
    elevation: 4,
  },
  addMenuLabel: {
    color: theme.colors.ink,
    fontSize: 14,
    fontWeight: '600',
    backgroundColor: '#fff',
    borderRadius: 8,
    overflow: 'hidden',
    paddingHorizontal: 9,
    paddingVertical: 5,
    shadowColor: '#111',
    shadowOpacity: 0.08,
    shadowRadius: 5,
    shadowOffset: { width: 0, height: 2 },
    elevation: 2,
  },
  groupCard: {
    minHeight: 80,
    paddingHorizontal: 16,
    paddingVertical: 12,
    flexDirection: 'row',
    alignItems: 'center',
    gap: 14,
    borderRadius: theme.radius.lg,
  },
  groupCardPressed: {
    opacity: 0.82,
  },
  groupAvatar: {
    width: 48,
    height: 48,
    borderRadius: 17,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: theme.colors.paleTeal,
  },
});
