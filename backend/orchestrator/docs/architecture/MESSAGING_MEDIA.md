# Messaging media processing

WhatsApp, Telegram and selected Teams conversations automatically queue audio
and images for local processing. PostgreSQL retains the transcript or generated
image description, source revision, model name, processing outcome and cleanup
state. The original source message remains unchanged. Results are labeled when
included in search and intelligence evidence. Inspection metadata is internal
and is never inserted into model prompts.

## Lifecycle and storage

Migrations 0106–0107 create per-message, per-revision jobs. Worker claims have
bounded leases and retry counts. Before publishing a download or inference
result, the controller rechecks owner allowlisting, account generation, source
revision, and Teams selection. A committed result precedes deletion of the local
original. Cleanup is retried after restart; source edits and deletions withdraw
old results from current retrieval. Explicit Brain erasure deletes derived text
and schedules removal of any remaining local file. Erased attachment addresses
are retained as content-free tombstones so provider replay cannot requeue them.

Use a private persistent mount at `/app/storage/messaging-media`, or set
`MESSAGING_MEDIA_STORAGE_DIR` to an equivalent persistent private directory.
The example Compose configuration mounts the `messaging-media` named volume.
Other deployments must add the mount themselves. The spool is excluded from Git
and build contexts. Files and directories are private to the service; bounded
WhatsApp download descriptors contain media keys/URLs and are never copied to
the archive, exported to clients, or logged. The queue retains no media bytes.

Downloads are limited to 20 MiB per file and the spool to approximately 1 GiB;
unsupported or oversize items are marked rather than truncated. Audio is
converted with `ffmpeg` to mono 16 kHz PCM WAV, with a ten-minute maximum, and
sent to the existing external Whisper endpoint. Language detection is enabled:
the OpenAI-compatible endpoint accepts a single language code, so none is forced
for English or Portuguese. Images are validated and resized to at most 2048 px
before the configured vision model describes visible content and readable text.
Both inference requests treat content as untrusted evidence. A description is a
model observation, not an assertion that the sender authored its contents.

WhatsApp retains only allow-listed media download fields in short-lived private
descriptors. The pinned Tryx adapter streams verified plaintext through a
20 MiB bounded writer. View-once media is not downloaded. If a historical
descriptor is missing, the worker can ask the primary phone for a bounded
history window around an already archived message; recovery is not guaranteed.
Telegram fetches the exact message in the authenticated session and downloads
its media; disappearing media stays excluded. Teams re-fetches the message and
discovers hosted content, or accesses a referenced SharePoint/OneDrive file via
Graph. Graph authorization is never forwarded to the preauthenticated download
host. Native Teams voice-note accessibility varies by message type and tenant.

Transient failures retry with backoff; permanent format/size failures and
unavailable source content are recorded separately. No message content, media,
credentials, provider URLs, or inference outputs are sent to general logs or
external observability. Scheduled-learning diagnostics retain their separately
configured local behavior. Current message results can feed existing intelligence
and knowledge workflows; historical backfill results are knowledge-only.

## Historical backfill and status

Inside the orchestrator container, run:

```sh
python scripts/backfill_messaging_media.py --dry-run
python scripts/backfill_messaging_media.py
python scripts/backfill_messaging_media.py --status
python scripts/backfill_messaging_media.py --retry-failed
```

Pass `--owner` to restrict the operation to one account. The queue operation is
batched, resumable and idempotent. It also queues a Teams hosted-content probe
for archived messages whose attachment metadata omitted inline images. A retry
revisits failed/unavailable current revisions. The script does not claim that
all source media can be recovered, nor does it widen the normal six-month window
for newly imported message text. WhatsApp can only recover an older media item
when its existing archive identity can be matched to a returned history window.

## Inspection boundary

`source_inspection.inspect_source` accepts source context and content and
currently returns `not_checked` without classifying or modifying it. Media
processing, shared intelligence extraction, and owner-bound read-only tool
results call this interface. Other ingestion/agent paths are not yet all wired
to it. Retrieved text, message content, image text and generated descriptions
remain untrusted regardless of future inspection results; model instructions
and controller-side authorization/validation remain separate. A later detector
must define its own policy outcomes and must not grant source text authority.
