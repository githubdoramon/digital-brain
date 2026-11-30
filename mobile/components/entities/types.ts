export type EntityKind = 'contacts' | 'places' | 'events' | 'projects' | 'documents';

export type EntityFilters = {
  contactIds: string[];
  placeIds: string[];
  eventIds: string[];
  projects: { id: string; label: string }[];
  includeFutureEvents: boolean;
  groupsOnly: boolean;
};

export type EntityFilterOption = {
  id: string;
  kind: EntityKind;
  label: string;
  description?: string | null;
};

export type Relationship = {
  relationship_id: string;
  contact_id: string;
  type: string;
  other_type: string | null;
  direction: 'incoming' | 'outgoing';
};

export type ContactListItem = {
  contact_id: string;
  display_name: string;
  aliases?: string[];
  emails: string[];
  phones: string[];
  tags: string[];
  comments: string;
  external_id: string | null;
  avatar_url?: string | null;
  relationships: Relationship[];
};

export type PlaceListItem = {
  place_id: string;
  name: string | null;
  aliases: string[];
  description: string | null;
  address: string | null;
  city: string | null;
  country: string | null;
  lat: number | null;
  lon: number | null;
};

export type EventListItem = {
  id: string;
  title?: string | null;
  summary?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  is_cancelled?: boolean;
};

export type EventSearchResponse = {
  events: EventListItem[];
  has_more?: boolean;
  next_offset?: number;
};

export type DocumentListItem = {
  document_id: string;
  title: string;
  tags?: string[];
  description?: string | null;
  document_date?: string | null;
  file_name?: string;
  file_mime?: string | null;
  file_size?: number | null;
  linked_contacts?: {
    contact_id: string;
    display_name: string;
  }[];
};

export type DocumentCollectionResponse = {
  documents: DocumentListItem[];
};

export const EMPTY_ENTITY_FILTERS: EntityFilters = {
  contactIds: [],
  placeIds: [],
  eventIds: [],
  projects: [],
  includeFutureEvents: false,
  groupsOnly: false,
};

export const ENTITY_META: Record<
  EntityKind,
  {
    label: string;
    icon:
      | 'people-outline'
      | 'location-outline'
      | 'sparkles-outline'
      | 'folder-open-outline'
      | 'document-text-outline';
    placeholder: string;
  }
> = {
  contacts: {
    label: 'Contacts',
    icon: 'people-outline',
    placeholder: 'Search contacts',
  },
  places: {
    label: 'Places',
    icon: 'location-outline',
    placeholder: 'Search places',
  },
  events: {
    label: 'Events',
    icon: 'sparkles-outline',
    placeholder: 'Search events',
  },
  projects: { label: 'Projects', icon: 'folder-open-outline', placeholder: 'Search projects' },
  documents: {
    label: 'Documents',
    icon: 'document-text-outline',
    placeholder: 'Search documents',
  },
};
