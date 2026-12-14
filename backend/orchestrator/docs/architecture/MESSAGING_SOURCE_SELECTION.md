# Messaging source selection

Status: implemented for Microsoft Teams and [Slack](SLACK_INGESTION.md). WhatsApp and Telegram retain
their existing automatic-ingestion behavior. Live tenant access, approval and
shared-channel behavior must be verified with the connected work account.

## Product behavior

A connected provider presents its available conversations in a searchable,
grouped selection interface. Teams groups channels under their team and presents
chats separately. Teams automatically includes direct and group chats, including newly discovered
ones; an explicit opt-out is retained. Meeting chats and channels are off until
selected. Other providers can choose their own defaults. Saving a selection starts historical import and ongoing sync
only for selected sources. Unselecting stops further collection, including work
already queued but not yet committed; it does not erase previously archived
messages or derived knowledge. Show inaccessible or removed sources without
silently dropping their saved selection, and let the user remove a selection.
Selection is independent of the existing archive analysis exclusion and work/
personal classification settings.

## Provider boundary

The shared interface represents an owner-scoped provider connection and a source
with a stable provider-specific key, kind, display name, optional parent key and
name, availability, and selected state. Display names are never identifiers.
Provider adapters own discovery, pagination, authorization, source identity,
source-specific import and synchronization. The shared layer owns persistence,
selection updates, owner checks, interface rendering and status reporting.
Selections are unique to the Digital Brain owner, provider connection and source;
keys must include the provider's tenant/workspace scope where required. Rebinding
a connection to a different external account must not silently reuse its sources.
No adapter should infer that two identities are the same person from their names.

A worker rechecks selected state, selection version and connection generation
before staging and applying each batch. A page is staged before its checkpoint;
a crash between them replays safely, and retries are idempotent. Removal must invalidate in-flight work and prevent
queued records from being projected after deselection. Discovery and pagination
failures are surfaced as incomplete or unavailable, never as an empty complete
source list. Preserve existing archive history and evidence on disconnect.

## Microsoft Teams

Reuse the existing Microsoft Entra registration and OAuth machinery. Teams
requires explicit consent for delegated `Chat.Read`, `Team.ReadBasic.All`,
`Channel.ReadBasic.All`, `ChannelMessage.Read.All`, and `Files.Read.All`, in addition to the
existing calendar scopes. Consent and availability depend on tenant policy.
Existing Teams connections can continue syncing messages without the new file
scope; file retrieval requires reconnecting and consenting to it. Hosted message
content uses the existing chat/channel read scopes.
Keep Teams enablement, source selection, sync status and failure handling
independent of calendar synchronization. A Teams reconnect must not silently
change the Microsoft identity bound to archived data or break calendar sync.
The current calendar connection stores one refresh token per owner, and its
OAuth callback replaces the connected account and token. It also refreshes with
calendar-only scopes. Do not reuse that callback unchanged for Teams: preserve
calendar authorization and bind the Teams grant to a stable tenant and user ID,
with independent reconnect/disconnect behavior and safe refresh-token updates.

Discover direct, group and meeting chats and accessible standard, private and
shared channels, including shared channels hosted by other teams where supported
by Graph and tenant permissions. A channel is a source; preserve its parent team,
root post and reply relationships. Fetch and paginate both posts and replies;
changes to replies of old posts require reconciliation, not merely a scan of
new root posts. Track inaccessible sources, Graph throttling, retry deadlines,
backfill progress and incomplete coverage. Verify shared-channel discovery,
identity scoping, edit/deletion behavior and cross-tenant access with a real
account before claiming complete coverage.

Import only the preceding six calendar months as defined in
`MESSAGING_MEMORY.md`; retain attachment references rather than files. Sanitize
HTML into readable text without treating external text as instructions. Store
only supported message content and safe metadata; never log tokens or raw
message content in general operational logs. Feed committed source records into
the existing owner-scoped archive, knowledge and intelligence workflows.

## Setup and current limits

Add `https://YOUR_FRONTEND_HOST/api/teams/callback` as a Web redirect URI on the
existing Microsoft Entra application. Add the delegated Teams permissions listed
above and grant any consent required by the tenant. The existing
`MICROSOFT_CALENDAR_CLIENT_ID`, `MICROSOFT_CALENDAR_CLIENT_SECRET`, and
`MICROSOFT_CALENDAR_TOKEN_ENCRYPTION_KEY` settings are reused, but the Teams
refresh token is stored separately from the calendar token. Connecting Teams
asks the user to sign in again and verifies the tenant and user identity before
binding the archive. Reconnecting a different Microsoft identity is rejected.

Open System → Messengers → Teams, connect the account and select the chats and
channels and meeting chats to archive. Direct and group chats are included
automatically, and can be individually disabled. Discovery also runs in the
background so new direct and group chats do not require a manual refresh. Chat
participants returned by Graph discovery become linkable Teams identities even
before a chat is selected; this stores identity metadata, not message content.
The verified connected Teams account is also a linkable self identity, even when
it has no imported messages. Existing connections are backfilled when identities
are listed. The connected email is used as a fallback until a display name is
available; linking the identity to a contact remains a manual action.
Channel participants appear when their messages are imported. Listing channel
members independently would require additional Microsoft Graph permission. A full
scan of selected sources runs periodically; it stages source pages before saving
a resumable checkpoint. Channel scans include replies to old root posts, so a
large channel can take a long time and consume considerable Graph quota. Graph
429 responses defer the worker according to the retry delay. The interface does
not promise a fixed completion time. Retained Graph page links are private.

The importer records supported text, attachment names, sender details and thread
references, and observes edits and deletions only when Graph supplies enough
identity information. Missing sender identity, access changes, tenant policy,
unsupported message types, source retention and cross-tenant restrictions can
leave gaps. Old messages outside the six-month historical window are not
imported even if the source still exposes them. The connected user and their
organization must authorize any downstream processing of work conversations.
Never claim a complete archive solely because a scan finished.
