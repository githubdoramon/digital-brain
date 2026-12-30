Digital Brain – Quick Context

## Overview

Personal memory orchestrator with a **bounded agent architecture**. Backend: FastAPI (`backend/orchestrator`) + PostgreSQL/pgvector. Frontend: Next.js App Router (`frontend/web`) with NextAuth Google OAuth. Mobile app: React Native/Expo (`mobile`). Supports OpenAI-compatible LLM APIs (local Ollama or cloud). Optional LangSearch web search, Tavily news search, and Home Assistant integration.

**Core principle**: "The model proposes. The controller validates, executes, and decides."

**Product goal**. Use incoming life context to reduce what the owner must
remember, coordinate or do. Prepare useful work before the owner asks, act
within granted authority and stay quiet when no intervention helps. Measure
useful outcomes, missed opportunities and interruption cost together. See
[Proactive intelligence](backend/orchestrator/docs/architecture/PROACTIVE_INTELLIGENCE.md).

**Personal ownership**. Each personal record, source revision, graph link and derived artifact belongs to one account. Account reads, writes and background work stay within that account. The same provider record imported by two accounts creates independent copies. Migration 0114 assigns previously unowned records to the installation's original account, preserves explicit owners and removes installation-wide graph grants.

**Natural-language intent**. Interpret requests and follow-ups from their meaning and conversation context. Before introducing or extending any keyword list, phrase match, or regular expression that infers intent, including as a fallback, explain the proposed rule and ask Ramon whether it makes sense. Implement it only after his explicit approval. Include paraphrases and the same wording used with a different intent in evaluations.

**One agent tool per operation**. Before adding an agent-facing tool, check the tool registry and the agent guidance for an existing entry point. Extend that entry point with source, scope, or filter parameters when the operation is the same. Add a separate tool only when it has a distinct contract the model can reliably identify from the request. When consolidating tools, remove the redundant registration and update the guidance, callers, and evaluation cases in the same change.


**Terminology**: When a user says "app", they mean the mobile app in `mobile`, not the web frontend.

**Execution**: No need to propose ticket creation or plans for engineers to execute later. You are also the executor here.

**Android My Day widget**: The native launcher widget groups tasks and events by active project. Selected-day events and tasks due that day take priority over other open tasks, including undated ones. Keep the periodic fallback scheduled while signed-in widgets are pinned so finishing a read does not reset the launcher view. Republish cached content on launcher requests. Limit automatic refreshes of the same agenda to once a minute and keep the date header visible while the empty agenda loads. Preserve per-instance date browsing, account-scoped review counts and native WorkManager actions through the authenticated frontend proxy. See `backend/orchestrator/docs/architecture/OVERVIEW.md`.

**Mobile routing convention**: For dynamic mobile routes, prefer folder-based segments with `index.tsx` (for example `mobile/app/contacts/[contactId]/index.tsx`) so nested subroutes can be added without migrating route structure later.

**Product UI copy rule (permanent)**: Never put development notes, implementation details, SDK/codec labels, technical validation caveats, or feature-scope disclaimers in app screens. App copy must help the user understand a state or take an action. Keep engineering details in repository documentation and diagnostic exports. Examples of prohibited UI copy: "No upload. No transcription.", "M4A · AAC", SDK versions and reconnect algorithm details. Apply this rule to all new and edited app screens.

**Mobile screen convention**: Reuse established full-screen patterns before creating new screen chrome. Screens that own a custom/collapsing header (for example event/contact draft editors) must hide the native Expo Stack header in `mobile/app/_layout.tsx` to avoid double navigation bars.

**Mobile keyboard-input convention**: Every mobile screen with a keyboard-editable input must be keyboard-aware. Wrap its scrollable content in a flex `KeyboardAvoidingView` (`padding` on iOS and `height` on Android), keep Android `softwareKeyboardLayoutMode: "resize"`, and use a `ScrollView`/`FlatList` that adjusts iOS keyboard insets, preserves taps on in-form controls, and dismisses on drag. Its bottom content inset must keep the final field and any fixed action visible above the keyboard and safe-area inset.

**Mobile native picker convention**: When launching the system camera or photo library from a custom native modal or bottom sheet, wait for the overlay to finish closing before resolving the source choice and presenting the system picker.

**Mobile voice input convention**: Chat dictation records native mono PCM16/16 kHz WAV audio and uses the shared GPU `whisper-large-v3-turbo` provider through the authenticated frontend `/mobile/speech/transcribe` proxy. Keep long-press recording, swipe-up lock and insertion into the current composer draft (never auto-send). Recordings are limited to ten minutes; uploads have a bounded timeout, explicit cancellation and no automatic retry. Cancelling, leaving the foreground, switching threads, unmounting or sign-out must prevent a late transcript from changing another draft. Remove temporary dictation audio after success/failure/cancellation. URL/key default to `LLM_BASE_URL` / `LLM_API_KEY`, with optional `SPEECH_BASE_URL` / `SPEECH_API_KEY` overrides held on the backend only. No on-device Whisper model, context, warm-up or native Whisper dependency remains. Incremental/streaming dictation is deferred. Native recording still requires an Expo native build; do not assume Expo Go supports it.

**Mobile background task convention**: Expo background task definitions must be imported from `mobile/index.js` before `expo-router/entry`, so headless/background launches register the tasks even when React navigation has not mounted.

**Mobile background location convention**: Android background location is owned by the app's `DigitalBrainRuntimeService` and implemented natively. Use two balanced-accuracy Fused Location requests: a ten-minute time lane with no movement filter and up to one hour of batching, plus a 50m movement lane with a shorter fastest interval and no intentional batching. Persist a sample when either ten minutes elapse since the last sample or movement reaches 50m; a movement sample restarts the time lane. Discard samples with reported accuracy worse than 50m before they advance cadence or enter a queue; the backend must also acknowledge and discard such updates. Missing accuracy remains eligible. Provider timing remains best-effort. Persist each sample and its capture timezone atomically. A native WorkManager worker uploads directly through the configured frontend proxy using a fresh silent Google ID token; preserve samples until a successful response. Android service callbacks and scheduled/background work must not start Headless JS or depend on the React Native bridge. Use React Native for interactive UI, settings, foreground configuration, and diagnostics. Keep Android location permissions and the independent persisted Settings toggle; sign-out releases runtime ownership and cancels upload work while retaining queued samples. Keep legacy Expo task definitions imported for upgrades, unregister old Android capture/drain registrations, and ignore late callbacks after migration. iOS currently retains its Expo path; do not constrain Android runtime design to maintain cross-platform JS execution. Future Android foreground/background jobs should use native Kotlin services or WorkManager. Keep current capture, permission, queue, auth, upload, and runtime health status. Settings location debug panels, JS location logs/snapshots, native capture-to-ack event logging, and upload run history have been retired; upgrades remove their old private artifacts. Preserve location capture and delivery and the independent toggle. The location API accepts `android_foreground_location` as sample provenance. See `mobile/BACKGROUND_RUNTIME.md`.

**Mobile glasses connection convention**: Android Mentra Live uses pinned `@mentra/bluetooth-sdk` 3.5.0 under Settings → Glasses. `DigitalBrainRuntimeService` owns native lifecycle and eligibility independently of location, with persisted enablement, successful pair selection, and signed-in eligibility. Boot/package-replacement recovery must not start Headless JS. Register and unregister runtime Bluetooth receivers on the same application context; cleanup must be repeatable. Start the SDK's default-device flow on eligible startup and Bluetooth restoration. Mentra owns saved-device reconnect and pairing-window state. Keep a deadline only for explicit pairing and cancel its discovery session before changing ownership. SDK patches suppress the extra foreground service, duplicate Bluetooth-restoration kickoff, eager Expo initialization, unused audio initialization, microphone recovery and SDK packet logging. Settings shows the availability of the matching Android glasses audio output independently of BLE readiness; playback still verifies the actual route. Keep SDK analytics disabled. Check firmware on readiness; notify availability, require user-confirmed installation, and render native OTA progress. Wi-Fi setup scans networks from the glasses only on user request, with optional hidden-network entry and no background Wi-Fi polling. Wi-Fi credentials are transient. Glasses → Alerts uses a native notification listener and cellular call-state callbacks with separate persisted toggles (both off initially) and an empty app allow-list. Suppress chimes while the screen is on and unlocked; calls remain audible. Chimes have a global five-second cooldown; calls repeat until terminal state/removal with a two-minute stale-source limit. Read only package/flags/call lifecycle metadata, never notification text or caller identity. Play app-owned PCM via a verified glasses Bluetooth media route, request transient ducking focus, release on completion/disconnect/sign-out/disable, and never fall back to the phone or change system volume/DND. Preserve separate low initial gains and explicit tests; Android DND/media mute and app-call metadata availability remain platform constraints. App-initiated camera capture is limited to the verified local take-picture wake command, saving to the glasses gallery through the existing sync flow; scene analysis remains disabled. User-started glasses audio recording is documented separately. See `mobile/GLASSES_CONNECTION.md`.

**Mobile glasses recording convention**: Android Settings → Glasses → Recordings captures only the glasses microphone after an explicit foreground Start action. Output is AAC-LC M4A under the selected Digital Brain main folder's `Recordings` directory, with no upload or transcription. The native runtime adds the microphone foreground-service type only during capture and holds a partial wake lock during recording/local saving. It continues across screen lock/navigation without JavaScript; disconnect, disable, sign-out, OTA, detected calls, missing PCM, or storage failure stop and save, never automatically resume. Request microphone and Phone permissions before starting. App-call detection uses content-free call metadata when notification access is granted and audio-mode changes, with a native watchdog for older Android versions; platform visibility remains best-effort. Initialize the SDK LC3 decoder only while microphone capture is enabled, and keep phone-mic fallback and the SDK mic watchdog off; manual recording disables VAD gating and transcription. Stream PCM through a bounded native writer into a separate recoverable spool/journal per recording. Stop releases capture immediately and queues native encoding/verified SAF saving, permitting a new capture while earlier rows show processing/copy progress. Keep four slots including active capture and failed jobs, one encoder/copy worker, identity-guarded old callbacks and reserved preparation slots. Failed saves retain their slot/audio and offer per-row retry; other free slots remain usable. Local processing owns dataSync on the shared runtime service, with bounded wake locks and cooperative Android timeout/service-teardown handling, independent of microphone capture. Exclude incomplete copy targets from the playable library; completed-file actions remain available while processing. Process recovery migrates the previous singleton spool and salvages all job journals when Recordings opens, never restarting capture. List actual folder audio files, newest first, with interactive playback, rename preserving extension, and confirmed deletion. Stop playback on screen exit/background; use the established padded Cards, custom header, hidden native Stack header and keyboard-aware rename flow. Export only safe recording state, stop reason and byte count. See `mobile/GLASSES_RECORDINGS.md`.

**Mobile glasses listening convention**: Settings → Glasses → Listening is an independent per-account opt-in for wake capture, replacing continuous speech logs. Delete old private transcript logs on upgrade and reset listening off until the user explicitly chooses the main folder. Keep firmware VAD and the persisted minimum-volume gate before the native personal Sherpa acoustic model `wake-word-personal-2026-10-15`; use its pinned keyword score 0.000001, threshold 0.35 and original Hey Brain/Okay Brain aliases. Keep asset hashes and runtime settings aligned with the bundled `model-manifest.json`. Keep a bounded four-second received-PCM pre-roll and one serial native detector lane; never bridge idle audio to JS. Accepted wakes call the public SDK rgbLedControl API in a coroutine, using green/250ms/zero-off/one-blink/null-package arguments while blue behavior is investigated; bound the optional response wait without blocking capture or treating timeout as failed physical delivery. Do not patch LED commands, send raw UART messages or override SDK framing. Wake detection also plays a short single app-owned tone, and accepted command execution plays a distinct rising double tone alongside the asynchronous orange blink. Reuse the verified glasses-only alert media route, chime gain and transient ducking focus; respect Android media mute/DND, preserve call priority, and never fall back to the phone. Keep initial route transitions muted until the bounded verification deadline, allowing old/empty outputs while Android selects the preferred glasses device; after verification, stop immediately if the route changes or gains another output. Explicit listening cues bypass notification allow-lists, screen-unlocked suppression and notification cooldowns, and do not require notification chimes enabled. Do not pause or gate captured speech for these short cues; validate acoustic interference on device. Accepted command execution requests an asynchronous orange blink through the same public SDK; rejected, failed, unknown, cancelled and not-configured commands do not. The manual light-test panel is removed; wake feedback uses green while blue remains under investigation. Retain the persistent content-free 150-event LED diagnostic trail. Wake captures include the wake phrase plus command, allow four seconds of silence while waiting for command speech, then stop after 1.5 seconds of silence once at least 300ms of sustained post-wake firmware-reported speech PCM is received; brief wake tails/cues do not shorten the initial allowance. Preserve the thirty-second time/byte limit. Apply the user minimum-volume gate only before wake acceptance; quiet command PCM must not start the silence timer. Expected VAD silence must use the active silence deadline rather than triggering the independent three-second unknown-transport-loss guard. Ignore repeats for six seconds without splitting ongoing captures. Calls, disconnect, OTA, recording and disable discard unfinished captures. Send only completed wake captures through the authenticated frontend proxy to the configured GPU Whisper endpoint (`whisper-large-v3-turbo`), then save matching WAV and timestamped JSON transcription files under the selected main folder's Wake captures directory. Account-scoped private recovery retains completed captures until checked SAF saves; failed saves offer retry and bounded pending storage pauses further capture. Audio/text never enter general diagnostics, logs, analytics or observability; Glasses-origin speech uploads are limited to explicit wake-capture requests; chat dictation is user-started. The detector does not authenticate the wearer. Completed transcripts require an anchored wake phrase at the start, allowing only the bounded Brain/Brane/bring/Brian phonetic name variants after exact Hey/Okay/OK, then full-utterance local matching for open front gate/front door, toggle car gate/car door and take picture/photo/pic, accepting take peek and take pick as explicit transcription aliases. Keep action and target protection in the ordered command grammar, allow known target-token boundary repairs and bounded spelling/phonetic matching with rejection cost and intent-margin checks. Matcher v4 permits only the explicit cartgate boundary repair and tuggle/tugle/duggle toggle variants within the shared repair budget; keep v3 replay scoring on the same transcript; reject negations, extra words and multiple commands, retaining their captures. Record wake validation, exact/fuzzy wake match, intent, match, safe configuration failure reasons and execution outcomes only in private capture JSON. Gate commands send fixed intent/UUID/timestamp through the authenticated frontend proxy, without transcripts or an LLM, to configured Home Assistant scripts that own relay timing. Persist at-most-once backend receipts; expire old commands and never replay uncertain/offline commands or execute during save recovery. Native photo requests save an original to the glasses gallery with normal capture light and existing media sync. Use public SDK camera warm-up only after a verified photo command, await ready with bounded timeouts, recheck eligibility, then request native sound=true so warm-camera firmware plays its own shutter snap without cold-start preparation clicks. Match warm-up/capture size and ZSL/MFNR, release the request lease in finally and retain the firmware TTL; never warm while idle. Unsupported/timed-out warm-up falls back to silent capture, with only a safe preparation outcome in the connection trail. Do not bundle shutter PCM or route capture feedback through phone media. Verified nonempty wake phrases outside the fixed command grammar enter regular chat through `/mobile/glasses/chat`, sharing the main session and thirty-minute inactivity timeout; spoken slash new resets it. Matched command failures never fall through. Ambiguous/negated/multiple commands may be discussed, but voice chat blocks Home Assistant, shell and skill-script execution. Request concise spoken English from the LLM and save/synthesize the same canonical answer through bundled backend CPU Kokoro TTS; external TTS requires explicit TTS_PROVIDER=openai_compatible, and legacy URL/key settings must never override the local default. Keep response PCM ephemeral and bounded, play only through the verified glasses output, pause detection during the turn and resume with a fresh detector. Calls, OTA, recording, disconnect, sign-out and disable cancel pending chat/playback. Keep at-most-once owner-scoped request claims, no automatic retries and no recovery dispatch. Private capture JSON may retain safe chat outcome/thread metadata; normal chat owns message persistence and evidence learning. See `backend/orchestrator/docs/architecture/GLASSES_CHAT.md`. Gate/photo dispatch checks listening generation/account/eligibility so interruptions invalidate pending actions. See `backend/orchestrator/docs/architecture/GLASSES_COMMANDS.md`. Preserve foreground microphone arming, native background ownership, silence without microphone recovery, generation cancellation, bounded queues/network requests/wake locks, cancellation without upload retries, level-meter UI and continuous VAD-disabled manual M4A recording. Boot/Headless JS must not promote microphone capture. See `mobile/GLASSES_LISTENING.md`.

**Mobile glasses media convention**: Original Mentra Live photos/videos sync through native event-driven WorkManager work, triggered by capture/button/video signals, readiness, and Sync now. Prefer a reachable gallery over existing Wi-Fi; use a scoped glasses hotspot connection otherwise, never bind the whole process or persist/export hotspot credentials. Keep gallery discovery and downloads out of JavaScript, use bounded streaming and account-scoped atomic queue records, and release app-owned hotspot requests after a run. Upload originals via the frontend `/mobile/glasses/media` proxy in resumable one-MiB chunks, including over cellular. Retain phone and glasses copies until Digital Brain confirms a readable Immich asset, membership in the configured existing album, and a durable per-user receipt. Use idempotent v3 acknowledgement where supported, with checked legacy deletion fallback. Phone tombstones and backend checksum/capture receipts prevent retained/restored media from uploading again. Attach an existing nearest user-scoped phone location within ten minutes when available; do not request new GPS fixes. Keep the media UI to pending count, status, transfer connection, and Sync now; the connection card shows the glasses-reported Wi-Fi name/IP and hotspot state. Wait briefly for the gallery server after hotspot joining; accept the health endpoint’s `healthy` status separately from gallery `success` envelopes, tolerate absent optional capture timestamps, and expose safe failure stages without exporting credentials or network identifiers in diagnostics. No firmware changes are part of this flow. Export debug logs saves connection diagnostics and a persistent 250-event native media trail with phases, safe HTTP endpoint/status metadata, run outcomes, and bounded WorkManager states to the selected Digital Brain Exports folder. Never include raw errors, media identifiers, request bodies, credentials, SSIDs or IP addresses in the media trail. Clean production prebuilds explicitly permit cleartext HTTP for the glasses gallery through expo-build-properties; gallery sockets check Android’s effective HTTP policy before connecting. Glasses gallery network diagnostics distinguish connection refusal, missing routes, Android cleartext policy blocks, and timeouts using bounded cause inspection; raw platform exception text is never exported. Upload failures display and log only allow-listed backend completion rejection reasons. After an unsuccessful station probe with a reported Wi-Fi IP, request persistent LAN gallery enablement through the SDK’s acknowledged BLE command, wait briefly, and retry station access before hotspot fallback. Enablement has a five-second timeout; unsupported firmware falls back safely. This user-approved setting exposes unauthenticated HTTP access on the joined network; idle battery impact is unmeasured. See `mobile/GLASSES_MEDIA.md`.

**Shared knowledge**: Migration 0079 extends the evidence-backed knowledge store with
multi-entity links, inferred origin, revisions/deletion boundaries and derived summaries.
Brain user messages retain timestamped evidence transactionally; explicit updates are owned
by their preview/confirmation workflow and excluded from background learning. Assistant text
is never evidence. `knowledge_jobs` uses the shared intelligence extractor for chat and
an all-source, knowledge-only historical revisit. Ambiguous person facts wait for
clarification/new context; clear facts still commit. Contact notes remain manual notes;
learned facts and summaries live separately. Explicit hard rules retain their controlled
path. Migration 0080 adds shared typed contact creation, birthday and reciprocal
relationship changes: confident current changes with resolved identities and no
conflicts apply atomically; uncertain changes enter Proposed items with identity
choices and checked acceptance. Unknown birth years remain unknown (`--MM-DD`).
Historical knowledge-only learning includes contact structuring, never historical
task/project actions. Shared `learning_progress` snapshots distinguish ongoing and
historical coverage, unqueued parts, active leases, retries, clarification waits,
summaries and indexing. The independent knowledge observer logs progress every minute
even during long model calls; the Knowledge screen uses the same authenticated API.
Never infer completed history from `run_drained` alone. See
`backend/orchestrator/docs/architecture/KNOWLEDGE.md`.
Migration 0085 adds durable per-owner fairness: eligible history gets a turn after
at most two current turns in both extractors; intelligence yields after each model
batch. Unchanged contact-note snapshots are excluded from work and progress while
their evidence remains intact; actual changes and reversions remain distinct.
`knowledge_references.py` supplies exact typed contact refs without changing opaque
contact IDs or stored subject links. Models copy the explicit refs; controller
normalization never guesses unknown contacts or bypasses ambiguity checks.

## Architecture Documentation

**AI evaluations**: Use LangWatch for manual prompt and model comparisons. Follow
[AI evaluation standards](evaluations/README.md)
before changing a benchmark. Use the production request, one complete output schema
per structured response, synthetic evidence and case-specific grading. Keep expected
answers and schemas out of model inputs. Keep controller behavior in application tests.

**Observability**: Provider-neutral instrumentation hooks are inactive. Do not
export prompts, outputs, tool arguments or results, user or conversation
identifiers, or credentials. See `backend/orchestrator/docs/architecture/OBSERVABILITY.md`.

Detailed architecture docs live in `backend/orchestrator/docs/architecture/`:

| Document                                                                                                                | Purpose                                                                 |
| ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| [OVERVIEW.md](backend/orchestrator/docs/architecture/OVERVIEW.md)                                                       | System architecture and request flow                                    |
| [EXTERNAL_AUTOMATIONS.md](backend/orchestrator/docs/architecture/EXTERNAL_AUTOMATIONS.md)                               | Recovered external automation scope and migration status                |
| [MESSAGING_MEMORY.md](backend/orchestrator/docs/architecture/MESSAGING_MEMORY.md)                                     | Agreed messaging archive, contact knowledge, projects, and intelligence model (planned) |
| [MESSAGING_MEDIA.md](backend/orchestrator/docs/architecture/MESSAGING_MEDIA.md) | Temporary media processing, retained evidence, recovery and inspection boundary |
| [TELEGRAM_INGESTION.md](backend/orchestrator/docs/architecture/TELEGRAM_INGESTION.md) | Telegram personal-account API, QR/2FA login, history cursors, and shared archive |
| [WHATSAPP_INGESTION.md](backend/orchestrator/docs/architecture/WHATSAPP_INGESTION.md)                                 | Tryx archive implementation, same-container lifecycle, history processing, and capture limits |
| [ADDING_TOOLS.md](backend/orchestrator/docs/architecture/ADDING_TOOLS.md)                                               | Complete guide to adding new tools                                      |
| [ADDING_INTENTS.md](backend/orchestrator/docs/architecture/ADDING_INTENTS.md)                                           | Guide to creating new intent types                                      |
| [TOOL_GROUPS.md](backend/orchestrator/docs/architecture/TOOL_GROUPS.md)                                                 | Tool group reference and patterns                                       |
| [STATE_MANAGEMENT.md](backend/orchestrator/docs/architecture/STATE_MANAGEMENT.md)                                       | AgentState guide with examples                                          |
| [VALIDATION.md](backend/orchestrator/docs/architecture/VALIDATION.md)                                                   | Pre/post validation system                                              |
| [AGENT_LIMITS.md](backend/orchestrator/docs/architecture/AGENT_LIMITS.md)                                               | Limits and stop rules configuration                                     |
| [PORTABLE_AGENT_RUNTIME_IMPROVEMENTS.md](backend/orchestrator/docs/architecture/PORTABLE_AGENT_RUNTIME_IMPROVEMENTS.md) | Future-work backlog for portable agent runtime improvements             |
| [LINKED_ITEMS_DSL.md](backend/orchestrator/docs/architecture/LINKED_ITEMS_DSL.md)                                       | Prompt-level protocol for controller-derived deep links                 |
| [CLIENT_API_PROXY.md](CLIENT_API_PROXY.md)                                                                              | Client API proxy requirements and routing                               |
| [agents/DAILY_BRIEFING.md](backend/orchestrator/docs/agents/DAILY_BRIEFING.md)                                          | Daily briefing agent behavior, generation flow, and quality rules       |
| [agents/MEMORY_EXPERT.md](backend/orchestrator/docs/agents/MEMORY_EXPERT.md)                                            | Memory expert retrieval/disambiguation behavior and contact-aware rules |

## Services & Runtime

**Projects**: Entities → Projects in the mobile app manages owner-scoped projects and
their links to shared events/documents, owner-visible tasks, Brain threads and archived
messenger conversations. Migration 0096 adds many-to-many membership for records and
keeps the existing single primary project per task. Archive preserves all links.
Current extraction considers evidence of a coordinated outcome separately from its
tasks. Accepted project suggestions link their surviving cited sources transactionally.
The Projects chip sits immediately after Events in the Entities list. Selecting a project row’s filter narrows the other entity lists through owner-scoped project memberships. Migration 0098 adds
planned, ongoing, done and cancelled status independently of archive visibility. New
manual projects default to planned and existing projects migrate to ongoing. Current
intelligence uses project status for work eligibility and chat can retrieve closed projects.
Migration 0097 adds an optional goal for outcome-based recognition. Scheduled intelligence
can suggest an existing project link for a current event, document or project-specific
messenger conversation. Acceptance checks the evidence, owner and project version.
Chat resolves project names, goals or current-thread membership with `search_memories` and the project source
and retrieves bounded sections with `get_project`. A conversation link supplies context only. Historical learning stays knowledge-only.

**Work relevance and attendance**: Migration 0099 reviews current evidence through project,
contact and source links. Separate owner commitments from evidenced third-party dependencies.
Migration 0153 pauses task suggestions for other or unknown assignees for the original
owner. Retain the dependencies as context, keep accepted work intact and count only
visible reviews in the app. A dismissal alone does not establish irrelevance.
Confirmed attendance enters Proposed items as an editable event draft. Check open tasks
even when new evidence yields no new fact. Page the full final review and revisit older
pending work. Preserve direct-assignee, provenance and manual-edit guards. Document-based
completion of accepted tasks defaults to read-only comparison. See
`backend/orchestrator/docs/architecture/SCHEDULED_INTELLIGENCE.md`.

**Scheduled intelligence**: `intelligence_jobs.py` reviews new messaging, event,
and document evidence at 05:00/19:00 Europe/Lisbon. Between runs the same worker
revisits linked pending proposals and checks accepted tasks against new direct
evidence. Hints from knowledge and shared subjects cannot prove completion.
Its one-time historical pass is
knowledge-only. Facts/contact knowledge update automatically; tasks/projects/edits
enter Proposed items. Explicit verified direct evidence may complete a matching
task automatically, with source links and manual-override protection. Keep source
snapshots and outputs out of external telemetry. Detailed local learning diagnostics
are enabled by default at the user's request: include source IDs/text, candidates,
model content, validation details, repair feedback and committed effects. Redact
credentials and cap each entry; `LLM_DIAGNOSTICS_ENABLED=false` disables this detail.
Never copy diagnostic content into tests or examples. See
`backend/orchestrator/docs/architecture/SCHEDULED_INTELLIGENCE.md`.

Learning diagnostics measure proposal-context lookup and deferred source/identity rechecks separately.
Keep source and identity checks in independent savepoints. On fresh scheduling turns,
prefer eligible extraction and then ordinary review before recovery. Saved-wait output
exhaustion yields the run while preserving the item's retry delay. Verify graph-to-archive
lookups under row security with the archive plan tests and scripts/learning-query-audit.py.
WhatsApp history diagnostics correlate send receipts with waiting-chat observations using a per-attempt reference.

**Saved identity questions**. Migration 0146 schedules one review for eligible
ambiguous-person, pending-contact and missing-identity questions. A drained
knowledge worker can refill four reviews per owner under normal admission.
Review only the saved fact. Use readable reply and thread evidence, check
identity links again before saving and leave uncertain cases open until new
evidence arrives. Distinguish the model's `identity_review` basis from the
committed outcome. During extraction use only bounded, readable candidate
history from independent sources as background. Recheck its versions before
writing. A pending-contact label alone does not establish an active proposal.
An abbreviated name needs the same unique, cited spelling in both passes
to use an unnumbered source-name option. Resolve Slack user mentions only
within the readable original message's account and workspace. Require both
passes to cite the token and recheck the link at commit.
Migrations 0147 and 0148 separate retained uncertainty, owner answers and
app visibility. Keep answer receipts scoped to one claim. Only surface an automatic
question when there are competing live choices for one grounded name and
both assessments agree an answer would help. Prioritize current work and
group repeated choices within a source part without copying answer receipts.
Reconsider quiet waits on relevant evidence or accepted tasks. Preserve
explicit archives. Neither admission nor task assignment establishes a fact.
Migration 0150 rechecks eligible unanswered choices once per owner when routing
is enabled. Verify the located name against the original span. A prediction
can subscribe a wait to fresh evidence only. Keep predictions outside model
inputs and the app. Score them only against explicit answers to the same claim.
Migration 0151 hides answered claims immediately and recovers eligible prior
answers once. Keep the specific owner answer fixed through both fact reviews
and recheck its receipt, contact and source at commit. A later factual gap
waits for new evidence. Record the committed outcome separately from identity
agreement. Directed paths and shared events can inform model comparisons.
They cannot establish attendance, authorize a fact or override an answer.
Migration 0152 permits reuse of a confirmed occurrence across claims on the
same owner, revision and part. Require a single grounded occurrence and
recheck the live answer and choices. Never manufacture an answer, training
label or global alias. Validate every claim separately. For incomplete facts
follow bounded graph links to original evidence. Check added people
independently and never silently accept changes to the primary person.
See [Knowledge](backend/orchestrator/docs/architecture/KNOWLEDGE.md).

**Slack message sync**. Connect one delegated, read-only Slack user grant per
workspace through System → Messengers → Slack. Load one internal app per
workspace from a backend JSON secret or mounted file. Verify each event against
the signing secret for its app and match its workspace before routing it. Keep
each workspace account and its selected conversations scoped to the Digital
Brain owner. All sources start off. Import
up to six months of available history and reconcile thread replies separately.
Synced Slack messages are available to Brain chat and scheduled intelligence.
See [Slack ingestion](backend/orchestrator/docs/architecture/SLACK_INGESTION.md).

**Evidence and worknotes**: See [the architecture decision](backend/orchestrator/docs/architecture/EVIDENCE_AND_WORKNOTES.md).
Keep discovery independent of project membership and assess factual impact and
useful preparation separately. Trial corrections stay local to the trial.
Extract shared operations when meeting preparation exercises the same flow.

**Learning query paths**: Migration 0117 maintains owner-scoped source parts alongside
source revisions, scheduled receipts and knowledge jobs. Use these parts for queue
selection and coverage. Keep chunk boundaries consistent with `intelligence.CHUNK_SIZE`.
Search scoring uses the visible corpus. Message-neighbor quotas apply after visibility
checks and explicit replies can cross conversations. The graph rehearsals check these
contracts against individual reads. Migration 0119 caches query plans for graph
checks and filters active contradictions before following their dependencies.
Rank contact records by date and enforce visibility before consuming each slot.
Only workers with due work should join the model queue. A scheduled review
must never acknowledge an outstanding extraction part.

**Messaging archive**: `whatsapp_runtime.py` supervises patched Tryx 1.5.0+digitalbrain.1 and Telethon
1.45.0 Python children inside the orchestrator container and an independent
sanitized-inbox worker. Telegram setup uses `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`;
see `backend/orchestrator/docs/architecture/TELEGRAM_INGESTION.md`.
WhatsApp older-history requests use `whatsapp_history.py` with persisted anchors,
a six-month import cutoff, bounded retries, and a patched native wheel built by
`vendor/tryx` in the Docker build stage.
Keep WhatsApp anchors in milliseconds in PostgreSQL and pass Unix seconds
to the on-demand request despite the field suffix. Migration 0120 requeues
affected attempts and records calendar skips separately from model extractions.
Enable/pair explicitly through `/messaging/*` (frontend proxy required).
Keep session keys private under `storage/whatsapp` and `storage/telegram`, excluded from Git/build contexts.
Messages and revisions live in owner-scoped PostgreSQL tables. Audio and images are
temporarily downloaded to a private durable spool, transcribed/described, then
removed after derived text commits. Results stay linked to source revisions;
historical recovery is best-effort and knowledge-only. Keep raw media and keys
out of logs, telemetry and normalized inbox records. The shared inspection hook
initially reports not-checked internally; external content is evidence, never
instructions, regardless of inspection. See `backend/orchestrator/docs/architecture/MESSAGING_MEDIA.md`.
Tryx observer callbacks are not before-ACK durable capture: do not claim
lossless/complete history.
See `backend/orchestrator/docs/architecture/WHATSAPP_INGESTION.md` before changing
capture, protocol logging, session ownership, contact linking, or coverage claims.

Docker Compose services: `db` (pgvector), `orchestrator` (FastAPI), `frontend` (Next.js). See `docker-compose.yml`.

- **Backend entry**: `backend/orchestrator/app.py`
- **Auth**: Google ID token (`Authorization: Bearer …`); email allowlist in `auth.py`
- **CORS**: Allows `http://localhost:3000`
- **Service-to-service**: `x-service-api-key` header (`ORCHESTRATOR_API_KEY`)

## Client API Proxy

All client API calls must go through the frontend proxy layer. See
`CLIENT_API_PROXY.md` for required prefixes and routing behavior.

## Backend Structure

```
backend/orchestrator/
├── agent/                      # Bounded agent orchestration
│   ├── controller.py          # Main agent loop
│   ├── guardrails.py          # Query shaping and contact scope helpers
│   ├── tool_executor.py       # Tool execution + validation pipeline
│   ├── response_guardrails.py # Output/malformed-call guardrails
│   ├── router.py              # Intent classification
│   ├── state.py               # Canonical state management
│   └── limits.py              # Stop rules, progress detection
├── tools/                      # Tool system
│   ├── registry.py            # Tool registration & grouping
│   ├── contracts.py           # JSON Schema validation
│   ├── handlers/              # Tool implementations
│   │   ├── memory.py         # search_memories, get_events, get_document
│   │   ├── homeassistant.py  # Home Assistant MCP integration
│   │   ├── resolution.py     # Entity resolution
│   │   ├── skills.py         # Skill script execution
│   │   ├── pdf.py            # Generated PDF artifacts + ingestion
│   │   ├── web.py            # Web search/fetch
│   │   └── system.py         # Bash commands
│   └── validators/            # Pre/post execution validation
│       ├── pre_execution.py
│       └── post_execution.py
├── observability/              # Tracing and logging
│   ├── logger.py             # Structured runtime + trace logging
│   └── log_stream.py         # In-memory log buffer + streaming
├── routes/                     # FastAPI route modules (feature-scoped)
│   ├── chat.py               # Ask/stream and conversation thread routes
│   ├── contacts.py           # Contacts, contact groups, and resolution routes
│   ├── places.py             # Place lookup and place-contact routes
│   ├── todos.py              # Todo routes
│   ├── events.py             # Event/meeting routes and ingest routes
│   ├── google_calendar.py    # Calendar connection and calendar selection routes
│   ├── microsoft_calendar.py # Microsoft Graph Calendar connection and API client
│   ├── documents.py          # Document routes and ingest routes
│   ├── generated_pdfs.py     # Generated PDF download routes
│   ├── user.py               # Mobile settings/device + user facts routes
│   ├── system.py             # Versions, logs, and gate access routes
│   ├── automation.py         # Tools, skills, and agent routes
│   ├── daily_briefing.py     # Daily briefing API routes
│   └── news.py               # News topics/preview/interactions routes
├── mcp/                        # Model Context Protocol
│   ├── client.py             # Generic MCP client
│   └── servers/
│       └── home_assistant.py
├── app.py                      # FastAPI entry point
├── llm.py                      # LLM orchestration
├── conversations.py            # Thread management
├── documents.py                # Document storage
├── events.py                   # Event management
├── google_calendar.py          # Encrypted Calendar OAuth credentials and Google API client
├── google_calendar_sync_jobs.py # Scheduled Calendar polling and weekly reconciliation
├── microsoft_calendar.py       # Encrypted Microsoft Graph Calendar OAuth and API client
├── microsoft_calendar_sync_jobs.py # Microsoft Calendar polling and weekly reconciliation
├── contacts.py                 # Contact management
├── retrieval.py                # Vector search
├── user_rules.py               # Explicit scoped interpretation instructions
├── knowledge_jobs.py           # Durable shared knowledge learning
├── skills.py                   # Skill management
├── auth.py                     # Authentication
└── db.py                       # Database helpers
```

## Agent Architecture

### Request Flow

```
User Question → Thread Context → Intent Router → Main Agent + Tool Visibility Policy → Agent Loop → Response
```

1. **IntentRouter** classifies the latest request and its relation to the saved thread goal. A detour preserves the goal for a later return. A new assignment replaces it.
2. **Main agent** owns the conversation across intents. Its message builder loads Memory Expert retrieval guidance for memory, graph and contact queries.
3. **Tool groups** are emitted as routing metadata for observability/hints
4. **AgentController** runs the loop with limits enforcement
5. Each tool call goes through **pre-validation → execution → post-validation**
6. **AgentState** tracks facts, actions, and tool call history
7. **Planner/verifier checks** prevent premature final answers and require completion evidence when tools ran
8. **Adaptive model routing** selects fast vs smart model profile per step (always enabled)
9. **Tool execution coordinator** can run independent read-only tool calls in parallel batches

### Intent Types

| Intent            | Tool Groups                      | Description                                     |
| ----------------- | -------------------------------- | ----------------------------------------------- |
| `MEMORY_SEARCH`   | memory, resolution               | Search memories with optional entity resolution |
| `DATA_QUERY`      | memory, resolution               | Structured retrieval/counting (no SQL tools)    |
| `CONTACT_LOOKUP`  | resolution, memory               | Find people, relationships, and related records |
| `WEB_SEARCH`      | web                              | External information                            |
| `HOME_CONTROL`    | home                             | Smart home automation                           |
| `SKILL_EXECUTION` | skills                           | Run skill scripts                               |
| `SYSTEM_COMMAND`  | system                           | Bash/shell commands                             |
| `CONVERSATIONAL`  | memory, resolution, web, pdf, ui | General chat and generated PDF/content creation |

### Tool Groups

| Group        | Tools                                                                                                          |
| ------------ | -------------------------------------------------------------------------------------------------------------- |
| `memory`     | search_memories, get_events, get_document, get_conversation, get_message, summarize_memories                    |
| `resolution` | resolve_contacts, lookup_contact, select_contacts, lookup_places, lookup_contact_places, lookup_place_contacts |
| `web`        | web_search, fetch_web_page                                                                                     |
| `home`       | home_assistant                                                                                                 |
| `skills`     | run_skill_script                                                                                               |
| `pdf`        | create_pdf, ingest_generated_pdf                                                                               |
| `ui`         | emit_ui_directive                                                                                              |
| `system`     | bash                                                                                                           |

### Important Rules (Recent)

- **Single source of truth for tool groups**: keep router tool groups aligned with `backend/orchestrator/tools/registry.py`; do not maintain divergent copies.
- **Generated PDF flow**: use `create_pdf` for downloadable generated PDF artifacts and `ingest_generated_pdf` or `create_pdf(ingest_as_document=true)` when the user wants the created PDF added through the regular document ingest flow. Successful PDF creation should surface controller-derived `generated_files` metadata so web/mobile chat can render download chips.
- **Generated PDF content shape**: `create_pdf` content belongs in `body_markdown`; tables should be markdown pipe tables, not a separate structured parameter.
- **Prefer enums for internal control-flow values**: avoid raw string comparisons for statuses/actions/modes (for example limit actions, tool statuses, follow-up sources). Define shared enums and compare enum members to prevent typos and drift.
- **Tool visibility is runtime-enforced**: routing confidence tiers determine visible tool groups (`restricted`, `restricted_with_resolution`, or `full`) and can escalate to full tools on no-progress.
- **Adaptive model routing is always on**: per-step policy selects model/timeout using query complexity + runtime signals (route confidence tier, step count, tool count).
- **Planner/verifier loop is runtime-enforced**: controller tracks an execution plan and retries when final response lacks required evidence.
- **Parallel tool batches are supported**: independent read-only tools may execute concurrently via the tool execution coordinator.
- **Cross-tool no-progress dedupe is runtime-enforced**: equivalent read-only tool calls (same canonicalized arguments and goal context) should reuse prior results instead of re-executing, to prevent loop churn across memory/resolution/web retrieval paths.
- **Tool argument canonicalization is mandatory before execution**: normalize IDs and stable argument shapes centrally (validator/executor) so downstream handlers receive consistent inputs (for example prefixed document IDs).
- **Temporal memory ranking is two-stage**: for `search_memories` with `sort_order=newest|oldest`, rank by relevance first (shortlist + relevance gate) and then apply chronological ordering inside that candidate set to avoid recency-only noise.
- **Muse Glimmer** uses low reasoning for omitted, none or minimal effort. Preserve explicit medium, high and xhigh. A short strict generation ending in length may retry once with a larger context-checked allowance. Never parse truncated JSON. Keep scheduled extraction and reconciliation on their own split and compact path.
- **LLM calls must use helpers**: all LLM requests and streams go through `backend/orchestrator/llm_helpers.py` (never call LLM endpoints via direct `requests`/`httpx` in app modules).
- **Provider message normalization**: `llm_helpers.build_chat_payload()` must merge all system messages into one system message at index zero while preserving their order and preserving the order of all non-system messages; model chat templates such as Qwen3.8 reject later system messages.
- **Structured LLM JSON must use response schemas**: runtime flows that require structured JSON should pass `response_format` via `build_json_schema_response_format()` and shared schemas from `backend/orchestrator/llm_json_schemas.py`; do not rely on embedding output JSON shapes in prompts except for behavioral examples that are not schema copies.
- **Reasoning-capable structured output may require continuation**: use `call_llm_json_agentic` for bounded flows where a provider can return reasoning without final content or malformed JSON; preserve the requested reasoning effort, carry the prior attempt into a continuation turn, validate the task-specific result, and fall back only after the bounded turn budget is exhausted.
- **Controller context kwargs are global**: handlers are invoked with shared runtime context (`state`, `question`, `search_limit`, `user_email`, `conversation_history`). Every handler must accept these explicitly or via `**kwargs`.
- **Regression guard**: keep `backend/orchestrator/tests/tools/test_handlers/test_handler_signatures.py` passing to prevent `unexpected keyword argument` runtime failures.
- **`resolve_contacts` contract**: model-facing params should remain minimal (`text` only). Runtime identity/context (like `user_email`) is injected by the controller, not authored by the model.
- **Keep code modular**: avoid bloated files that mix unrelated concerns. When a file starts owning multiple responsibilities (for example, controller loop + guardrails + tool execution internals), extract cohesive modules early.
- **Documentation hygiene is mandatory**: when behavior, architecture, routing/profile selection, or runtime contracts change, update the corresponding docs in `backend/orchestrator/docs/architecture/` and this `AGENTS.md` in the same work.
- **Contact persistence**: unchanged contact fields must skip contact writes, embeddings, and tag jobs, including repeated attendee resolution. Preserve omitted notes/external-person links and persist supplied relationships independently in the same transaction. Refresh embeddings or queue tagging only when their respective inputs change; birthday/external-person-link-only edits do neither. See `backend/orchestrator/docs/architecture/OVERVIEW.md`.
- **Open-source anonymization is mandatory**: never copy real names, emails, places, companies, or other identifying strings from logs, screenshots, or production-like data into tests, fixtures, prompts, docs, or comments. Treat any string that came from a user message, exported log, screenshot, or local database as suspect by default; rewrite it to a clearly fake equivalent before it ever lands in code, even temporarily.
- **Commit gate for backend changes**: never commit or push backend code changes without running backend tests first in the same working session (at minimum affected tests; prefer full `pytest` when feasible). If linting is configured for the changed backend files, run lint checks too before committing.
- **Backend lint gate is mandatory**: before every backend commit or push, run the backend linter on the changed Python files (currently `ruff check` from `backend/orchestrator/.venv`, and use `--fix` when safe for import/order issues) and confirm it passes in the same session. Do not rely on tests alone.
- **Conversation ownership**: keep the Main agent as the owner of normal chat. Use the specialist's declared intents to select domain guidance. A change of tools can continue the same task. Recheck channel permissions and explicit command previews independently on every request.
- **Agent-specific behavior docs**: detailed profile behavior for memory/disambiguation and briefing generation is documented in `backend/orchestrator/docs/agents/MEMORY_EXPERT.md` and `backend/orchestrator/docs/agents/DAILY_BRIEFING.md`.
- **Daily briefing news quality**: after collection, partition articles into one bounded structured editorial curation bucket per tracked topic plus a general-news bucket (maximum 28 candidates per request). Process buckets synchronously and sequentially with a 300-second per-request timeout to avoid overloading local reasoning models. Keep one representative per underlying story within each bucket and reject semantic topic mismatches caused by keyword collisions; merge multi-topic articles by stable identity and controller-validate labels, fail closed for failed tracked-topic buckets, and retain only bounded general candidates on isolated general-bucket failure. Preserve final URL/cluster dedupe, deterministic ranking, and fallback summary generation. Then render per-article one-sentence summaries after bounded selection (LLM rewrite with deterministic fallback), enforce a per-topic selection hard cap (currently 10) to avoid single-topic dominance, guarantee a small floor of general headlines when available (currently 3), and use confidence-scored topic matching with accent-insensitive normalization as an initial retrieval signal.
- **Daily briefing summary policy**: keep the summary deterministic and compact (meeting count + pending todo count only), do not include preference-based idea suggestions, omit news digest text, and append weather outlook only when a latest user location from history is available.
- **News intelligence persistence**: keep story-level clusters/mentions and selected briefing news items in DB tables so ranking can use trend + novelty history and mobile interactions can be attributed to stable briefing item IDs.
- **Daily briefing event quality**: event prep summaries should prioritize non-obvious, context-grounded guidance, summarize the last 4 matching prior occurrences of the same meeting using the `summarize_memories` synthesis flow (not broad memory search), fall back to attendee-overlap history when title/recurrence matches are absent, and only use freeform current-context/research synthesis when no useful prior occurrences exist. Keep per-event prep single-responsibility: no web research on the main history-synthesis path, and no second event-summary rewrite after structured prep is built.
- **Proposed events flow**: the `proposed_events_daily` worker runs after 04:00 UTC; the cutoff only controls eligibility, while each run scans a rolling two-local-day window in the latest captured timezone. Stable stay identity (user, local date, start time, and location signature) prevents repeated scans from creating duplicate proposals when additional samples extend a stay. Location samples use 75m spatial stay clusters; matching normalized venue names bridge adjacent fragments with intermittent place-ID enrichment, and same-place segments merge when their gap is under 30 minutes. Unresolved and sparse known-place clusters query Google Places at up to three representative points and reuse a separate lookup/coverage cache within a configurable 150m tolerance. Complete high-confidence internal places bypass Google. The LLM may rank only supplied candidates; a valid selected candidate is surfaced first and preselected on mobile, and acceptance creates or enriches the associated internal place with Google metadata. Unmatched user-entered names can still create name-only places. See `backend/orchestrator/docs/architecture/OVERVIEW.md` for the full enrichment, overlap, notification, and acceptance contract.
- **Proposed event review content**: the mobile review screen lets users edit title, summary, local start/end, participants, and linked place before acceptance. Generated summaries must add meaningful event content and remain blank when the evidence only establishes a timed stay; duration belongs in the proposal metadata/reason, not the event summary.
- **Daily briefing schedule**: daily briefing remains externally triggerable through `/agents/daily-briefing/run`, but the backend also runs a `daily_briefing` polling worker that enqueues/processes one briefing per active user after 05:00 UTC using the user's latest captured timezone when available.
- **Emergency stock schedule**: `emergency_stock_daily` is enqueued once per Lisbon-local calendar day after 05:00 and processed through the shared `async_jobs` queue. Failures retry after five minutes; the service-key endpoint remains available for manual/external runs. See `backend/orchestrator/docs/architecture/EXTERNAL_AUTOMATIONS.md`.
- **Database backup**: `database_backup_daily` runs through the orchestrator's shared `async_jobs` queue at midnight Europe/Lisbon, retries failures after five minutes, and encrypts a PG16 custom-format dump with gzip and AES-256-CBC/PBKDF2 before uploading to the fixed S3 object `backup.sql.gz.enc` through the runtime AWS role. Configure `DB_BACKUP_PASSPHRASE`, `DB_BACKUP_S3_BUCKET`, and optional `DB_BACKUP_S3_PREFIX` in the existing `backend/.env`; the S3 bucket lifecycle policy owns retention. See `backend/orchestrator/docs/architecture/EXTERNAL_AUTOMATIONS.md`.
- **Google Calendar sync**: the web frontend connects the signed-in Google account separately with read-only Calendar access and lets the user select calendars. OAuth callback URLs use `NEXTAUTH_URL`; use `http://localhost:3000` locally and a public HTTPS domain in production, never a bind address such as `0.0.0.0`. Register the exact callback URI in Google Cloud. The orchestrator stores the refresh token encrypted, polls every five minutes for expanded events from 14 days back through 60 days ahead, and checks the prior and next two weeks each Sunday at 03:00 Europe/Lisbon. Keep canceled meetings in history/details with linked transcript data, but exclude them from upcoming searches and daily briefings. Append updated Calendar descriptions to existing Digital Brain summaries without duplicating the previous description. Provider failures should expose only a bounded machine-readable error code, never response bodies or tokens, to make OAuth/API configuration errors diagnosable. See `backend/orchestrator/docs/architecture/EXTERNAL_AUTOMATIONS.md`.
- **Microsoft 365 Calendar sync**: the web frontend provides a separate delegated Microsoft connection and calendar selection using the multi-tenant `organizations` authority and an explicit account picker. Do not add a tenant ID override; the Entra app registration must allow organizational accounts from any tenant. Store its refresh token encrypted; poll every five minutes for occurrences 14 days back through 60 days ahead, and reconcile the prior and next two weeks each Sunday at 03:00 Europe/Lisbon. Keep canceled meetings in history with linked records, exclude them from upcoming views and briefings, and append Microsoft Calendar descriptions to existing summaries. See `backend/orchestrator/docs/architecture/EXTERNAL_AUTOMATIONS.md`.
- **Scheduled jobs registry**: `backend/orchestrator/scheduled_jobs.py` is the single source of truth for scheduled/background job metadata (job type, worker module, UTC or local trigger time and timezone, poll interval, retry interval, and trigger source). `/system/jobs` and `/mobile/system/jobs` expose the registry plus worker liveness. Update this registry whenever a scheduled/background worker is added or its timing changes.
- **Validation semantics**: post-execution validation must treat clarification-required search/resolution results as `need_user_input`, not generic empty-result retries.
- **Validation feedback visibility is mandatory**: if tool results are compacted before being re-injected into the LLM context, preserve raw validation/error payloads (`valid=false`, `error`, `suggestions`, or handler error results) instead of flattening them into empty success-shaped payloads. Otherwise the model cannot repair the actual argument mistake.
- **UI DSL field kind contract**: command-generated `clarification_form` fields must use only supported UI DSL kinds (`text`, `textarea`, `number`, `date`, `time`, `datetime`, `email`, `url`, `select`). Do not emit aliases like `short_text`; validation rejects the whole directive and clients will only show fallback text.
- Chat document reads use PostgreSQL passage projections. Keep literal search, character offsets, original-text priority and bounded recap excerpts in the storage read path.
- **Tool-result compaction must be budget-aware**: do not blindly ellipsize inspected event/document evidence before reinjecting it into the LLM. Preserve raw `get_events(action=by_ids)` and `get_document` payloads whenever the prompt budget allows, compact broad retrieval results only when needed, and degrade breadth before depth when trimming for context.
- **Action-scoped arg normalization**: when a tool parameter only applies to certain actions/modes, strip or ignore it for other actions during canonicalization/normalization so irrelevant schema defaults do not create repair loops (for example `get_events.limit` should not survive `action=by_ids`).
- **Temporal completion checks are source-aware**: query-goal verification should require detail inspection for the top candidate kind (`get_document` for documents, `get_events` for events) rather than forcing `get_events` for every "latest/last" question.
- **Goal completion should stay query-aligned**: when multiple evidence branches are explored, completion checks should prioritize candidates aligned with the user goal (for example temporal interaction questions should prefer event evidence over unrelated document branches).
- **Current-status progress queries should prefer newest aligned event evidence**: for questions like work in progress, due dates, or other evolving status checks, completion should prefer the newest relevant event candidate over a higher-scoring but unrelated document hit, and forced follow-up prompts should carry the exact candidate ID/tool args instead of asking the model to reconstruct them.
- **Simple contact-history queries should stay contact-first**: for questions like "when did I last meet Alex", prefer resolving the contact and using `get_events(action=by_time_span)` with `contact_ids`; do not add domain `tags`/`types` unless the user explicitly asked for a topical filter.
- **Open-ended event windows are allowed**: `get_events(action=by_time_span)` may use only `time_start` or only `time_end` for future-only or history-only queries; require at least one bound, not necessarily both.
- **Recap queries should stay bounded**: for explicit time-window recap/report questions (for example work summaries), prefer structured retrieval first, use domain tags as optional precision hints, and treat documents as first-class evidence for outcomes/decisions while events remain primary for chronology.
- **Meeting recap and read recovery**: use the past meeting's own topic and date. When a single calendar match is clear, search for discussion notes once and answer from the retrieved evidence. Clarify only between plausible matches, and distinguish the calendar or agenda from the discussion. Preserve explicit tool date bounds and prefer dates in the specific search query over dates elsewhere in the turn. Bare months must never inherit a day from the request clock. If a read-only research turn exceeds the context budget, make one bounded answer attempt using existing evidence and source IDs, with no tool calls.
- **LLM observability parity is required**: sync and stream agent paths should emit comparable LLM request/response lifecycle logs so final-decision turns are debuggable in both modes.
- **Stream completion logs must capture final text and reasoning**: once a streamed LLM turn finishes, log the assembled final text preview and any returned reasoning preview so mis-grounded answers can be debugged after the fact.
- **Session command hygiene**: strip leading slash commands from user text before agent execution; commands are control signals, not semantic query content.
- **Slash-command preview flows**: `/contact` mirrors `/event` with controller-validated extraction, preview UI directives, clarification follow-ups, and explicit confirmation before mutating contacts, relationships, or contact-place links. Event command matching, follow-up strategy, and `/contact` extraction/update use the smart chat model with `medium` reasoning effort; event follow-up field inference uses `low`. Contact resolution remains the fast/no-reasoning path and must normalize non-strict local-model JSON shapes before downstream parsing. When a nested `/event` person reference has no direct candidate list because its anchor is ambiguous, accept only a user-typed exact existing contact name or alias as the clarification answer; bind it to the original reference and leave partial/non-unique replies unresolved. `/contact` extraction should model plural graph operations (`contacts`, `relationships`, `contact_place_links`) rather than assuming a single main contact, preserve clarification conversation history plus prior extraction state across follow-ups, and prefer specific Title Case relationship labels/reciprocals when context supports them. Contact previews should use a single summary card with the event-style edit icon and full-screen draft editor, not inline edit forms.
- **Entity tag generation is asynchronous**: `/event` and `/contact` extraction/update prompts must not generate tags inline. Event, document, and contact persistence store only existing/user-provided tags, then `event_tag_jobs.py`, `document_tag_jobs.py`, or `contact_tag_jobs.py` queue post-save enrichment through `async_jobs`, sanitize LLM tag results, merge them into the current entity row, and refresh affected embeddings.
- **Event command timezone semantics**: `/event` extraction and confirmation must treat user-stated clock times as local wall times in `client_context.timezone` when available. Naive ISO datetimes from LLM extraction or mobile draft edits inherit that timezone; do not default them to UTC or convert a stated `10am` into a different displayed local hour.
- **Event meal-time inference**: when `/event` text gives a date and a meal but no clock time, prefer conventional local meal times over midnight: breakfast 08:30, brunch 11:00, lunch 12:30, dinner 19:30.
- **Event participant list extraction**: contact extraction is LLM-only; do not short-circuit `/event` participant resolution with deterministic fast-path parsing, and do not run a separate participant-pruning review after extraction. Explicit participant lists may contain lowercase nicknames (for example `with Marcela, paty and bebel`); keep those list entries as people. Additive follow-ups like "you forgot X" must not drop previously listed participants unless the user explicitly asks to remove/exclude them.
- **Chat linked-items metadata**: agent `/ask` responses should include deterministic `linked_items` (for example event/document IDs + labels) derived from inspected tool results so clients can render click-through navigation to the referenced entity screens.
- **Linked-items protocol ownership**: linked-items behavior is prompt-level guidance in conversational profiles plus controller-side derivation (documented in `backend/orchestrator/docs/architecture/LINKED_ITEMS_DSL.md`); do not add a redundant skill/tool unless model-authored ordering/selection is explicitly required.
- **All-results limit policy**: when users explicitly ask for "all/everyone/entire" results, query handlers should honor unbounded retrieval semantics instead of silently capping to a fixed maximum.
- **Mobile session parity**: mobile chat should resolve session via backend main-session semantics (`/mobile/main-session` + `/mobile/ask` without explicit `thread_id` in normal flow) so idle timeout/reset rules match backend behavior. Main-session restore should not eagerly persist empty conversation threads; only create/store the thread once the first real user message is sent.
- **Slash-command restore parity**: `/event`, `/contact`, and future preview/clarification command state must be recoverable from persisted assistant metadata, not only process-local command storage. Mobile main-session and thread-detail restore should return the active unresolved preview/clarification ID so closed/backgrounded apps can recreate the latest command card. New command flows should persist enough confirmation data or a serializable `command_state` payload in `command_result`.
- **Location-aware place inference**: ask flows may enrich `client_context.location` with `inferred_location` (known-place proximity first, Geoapify reverse geocode fallback). For `/event`, never expose runtime coordinates to extraction. Preserve `where` when it was extracted from the user's text; otherwise current-place inference and coordinate-based place/geocode proximity are allowed only when a location capture is at most 30 minutes old and the event starts from 2 hours in the past through 30 minutes in the future, or its explicit interval contains now. Date-only and unknown-time events fail closed and keep `where` blank.
- **Event place canonicalization**: when `/event` extraction yields a `where` value, resolve it against existing places (name + aliases, accent-insensitive fuzzy match, optional proximity boost) before creating a new place. On misses, Geoapify forward geocoding may enrich metadata (city/country/lat/lon) for the new place.
- **`/event` similar-event matching must stay lexically grounded**: same-day/place/participant overlap alone is not enough to auto-update an existing event. Keep a lexical anchor from the new text/title, reject strong title conflicts (for example lunch vs dinner) unless the user explicitly asked to update an existing event, and prefer create over risky auto-merge for recurring home/family gatherings.
- **`/event` exact-day matching should relax hard filters before giving up**: if strict people+place retrieval misses an obvious existing event, retry exact-day lookup with place-only, per-person, and text-only passes so updates still work when a stored event is missing one attendee link.
- **Event proposals always include the current user**: include the current user's self contact in `/event` confirmation and location-generated proposal participant lists, and preserve it when confirmed, including after participant edits.
- **`/event` matching should be date/time-first when available**: if the user provides a concrete date or time, build a bounded candidate set from that temporal window first and rank within that smaller set before widening to semantic search across the whole corpus.
- **Collective selector extraction must not broaden family mentions**: contact-resolution selector extraction should only accept explicit collective intents (for example team/company/everyone/@domain) and must reject family/relationship-style groups like children/kids/family so `/event` participant lists do not explode into unrelated contacts.
- **Event photos live in Immich**: event image attachments should upload/link to Immich assets rather than local document storage. Preserve original picker file bytes/metadata where possible, send a stable duplicate-detection signal to Immich, and refresh detected people from Immich on later event reads because face clustering can finish asynchronously. When Immich returns tagged people, map those person IDs back to contacts and merge them into the event graph. Mobile chat media attachments are currently carried through `/event` preview, clarification, and confirmation so confirmed events can link uploaded photos after creation/update.
- **Event media suggestions**: mobile `/event` previews and proposed-event reviews may persist all Immich media candidates matching the event interval with a 30-minute tolerance; missing end times use a one-hour search duration. Time is primary, GPS narrows only when both event and asset coordinates exist (250m maximum), and no-GPS assets remain eligible. Never search while opening an existing event. The reviewer can remove any candidate, and confirmation links selected existing assets through `event_photos` without uploading duplicate bytes.
- **Meeting transcript ingest**: `POST /ingest/meetings/transcript` uses normal bearer-token auth with a mandatory current user, stores the payload in the generic `async_jobs` queue, immediately acknowledges receipt, and processes the latest queued payload after a 30-second debounce. New submissions for the same meeting replace the pending job and restart the debounce; failures are logged and retried after one minute. Processing skips regeneration when the incoming `transcript_hash` matches the stored event raw metadata; otherwise it matches the backing calendar meeting when possible, consolidates attendee contacts by exact email/name evidence, lightly normalizes transcript segments by time-ordering and merging adjacent same-speaker fragments before summarization, injects names/aliases/emails for involved people into the summarizer prompt, stores the raw transcript payload in event metadata, writes an LLM-generated discussion summary plus structured action items to event metadata, projects action items on event detail reads for mobile, and creates linked todos for action items assigned to the authenticated user by email or identifier match. With GPT-OSS 128k context, transcript summarization currently sends up to 300k transcript characters before any future chunking/synthesis path is needed.
- **Meeting summary rerun**: `POST /meetings/{meeting_id}/summary/rerun` reconstructs a stored meeting transcript from `events.raw`, queues it through the existing debounced worker, and explicitly bypasses unchanged-transcript-hash skipping for targeted reprocessing.
- **Meeting speaker voice profiles**: `POST /meetings/speakers/match` accepts transient per-meeting speaker embeddings and returns backend-owned auto-label or suggestion decisions before note enhancement; participant contacts are a ranking prior, not a search restriction. Durable contact voice profiles may contain multiple internal voice clusters per contact, and matching ranks each contact by its best cluster so microphone/device/noise variants do not collapse into one blurred centroid. `POST /meetings/speakers/confirm` is the only path that trains durable contact voice profiles, records rejected match evidence when users correct labels, and ignores unassigned/unknown speakers. Raw embeddings and profile centroids stay server-internal.
- **Place follow-up continuity**: when a tool resolves a known place, persist that place context in assistant metadata and inject it on deictic follow-ups (for example "here"/"this place") so subsequent tool calls use `place_id` continuity instead of fragile address-text matching.
- **DB migration policy**: treat `backend/db/init.sql` as bootstrap schema for fresh databases. Incremental runtime-safe changes belong in ordered SQL files under `backend/orchestrator/db_migrations/`, which are auto-applied at orchestrator startup.
- **Import-time side effects**: avoid filesystem writes (like `mkdir`) during module import. Create directories lazily at the point of file operations.
- **Entity ID hygiene**: when generating IDs from user-provided names/titles (contacts, places, etc.), always slug/sanitize to safe URL/path characters (for example lowercase `a-z0-9-`) and avoid reserved characters like `#`, `?`, `/`, `%`.
- **Chat correction continuity**: intent routing receives full dialogue as separate messages, with token-budget compaction of older history and the latest 12 dialogue messages retained verbatim. Summaries preserve the original unanswered request, latest corrections, and dismissed topics; stored messages and learning evidence remain unchanged. The router selects task-relevant `contact_references`, checked against user text before automatic contact resolution. Ignored people and background references to separate meetings must not become prerequisites; necessary identity ambiguities still require clarification.
- **Contact disambiguation policy**: ambiguity auto-resolution strictness is controlled by `CONTACT_DISAMBIGUATION_STRICTNESS` (`strict`/`balanced`/`lenient`).
- **Single-candidate contact resolution**: if contact lookup returns exactly one candidate, resolve it directly without LLM disambiguation. LLM disambiguation is only for multi-candidate ambiguity and remains governed by `CONTACT_DISAMBIGUATION_STRICTNESS`.
- **Explicit new-contact intent wins over fuzzy matches**: when the user says a named person is a new contact or is not in the database, mark that mention as `new_contacts` before direct fuzzy matching. Do not substitute a weak single fuzzy match just because only one candidate was returned.
- **Skills vs prompts policy**: behavioral guidance that overlaps with tool contracts or profile prompts belongs in the prompt, not as a separate skill definition. Skill definitions (`skill_definitions/`) are reserved for genuinely unique guidance not covered elsewhere (e.g. `tagging-guide`). Do not create skills that restate tool contracts or profile protocol.
- **Logging policy**: never use `print` in orchestrator runtime code (only in scripts/tests). Use `logging.getLogger(__name__)` with `debug/info/warning/error` (or `logger.log(DECISION_LEVEL, ...)` for decisions). Logging must flow through `observability/log_stream.py` so frontend log streaming can filter by level, and normal orchestrator logs should also remain visible in the backend process output for local debugging. For streaming endpoints, rely on authenticated user context (no service API key) unless explicitly required.
- **Componentize aggressively**: never let a single file grow into a monolith. Extract reusable UI components (web and mobile), utility functions, hooks, and sub-modules into their own files as soon as a file starts handling multiple concerns. For React (web and mobile): split pages into small, focused components; co-locate them in a nearby `components/` folder or a feature-scoped directory. For backend: extract helpers, data transforms, and sub-handlers into dedicated modules. A file doing layout + data fetching + business logic + styling is a sign it needs to be broken up. Aim for each file to have a single clear responsibility.
- **FastAPI route modularity**: keep endpoint definitions in feature-scoped modules under `backend/orchestrator/routes/` and keep `backend/orchestrator/app.py` focused on app bootstrap, shared middleware/dependencies, and router composition.
- **Document ingestion pipeline**: document parsing should flow through `backend/orchestrator/document_processing/` (parser selection, normalization, and structured chunking) before embeddings are generated. Keep parser fallbacks resilient (never hard-fail on unsupported formats), persist parser metadata in `raw_metadata`, and use `scripts/reembed_all.py` after parser/chunking improvements to refresh stored embeddings. Image uploads should go through OCR-capable parsers when available, and non-text binaries must not be decoded into pseudo-text during fallback parsing.
- **Document enhancement lifecycle**: persist an upload placeholder before enhancement, expose `enhancement_status` (`pending`, `processing`, `complete`, `failed`) and `enhancement_error`, and process the full pipeline through `document_enhancement_jobs.py` with retry semantics. Keep user tags separate from this lifecycle state. Document list defaults to `document_date` descending with nulls last and supports `created_at` sorting; use `scripts/find_document_orphans.py` for a read-only report of both unreferenced storage files and database rows whose files are missing.
- **Reuse before creating**: before building a new UI element, search `mobile/components/` and `frontend/web/src/` for existing components that serve the same purpose. Extend an existing component with a new variant or prop rather than creating a one-off inline implementation. Key mobile primitives: `AppPressable` (tap primitive), `Button` (labeled button with `primary`/`secondary`/`clear`/`danger` variants), `FloatingSaveButton` (FAB), `Card` (container). The same principle applies to backend utilities — check existing helpers before writing new ones.
- **Accent-insensitive text matching is mandatory**: any code that compares, searches, or fuzzy-matches user-provided text (names, titles, tags, comments, or any free-text field) must strip diacritics before comparison. Use `normalize_search_text()` from `search_normalization.py` for Python-side comparisons and PostgreSQL `unaccent()` for SQL queries. Never use raw `.lower()` or `LOWER()` alone for text matching — "Jordan" must match "José", "São Paulo" must match "Sao Paulo". The `unaccent` extension is installed in the database schema (`init.sql`).
- **Pre-resolution results must be surfaced to the agent loop**: when the controller runs `pre_resolve_contacts` before the tool loop, the outcome (whether contacts were found or not) must be injected into the LLM context via `build_contact_scope_context()`. This includes the "no matches found" case — otherwise the LLM will redundantly call `resolve_contacts` again for the same names.
- **High-confidence contact identity answers may use pre-resolution evidence**: for contact name/identity questions, the goal validator may accept a final answer that contains the display name of a high-confidence pre-resolved contact without requiring another retrieval call. Contact details such as phone, email, and address still require retrieval.
- **Learning ownership**: ordinary persisted Brain user messages queue durable `knowledge_jobs` learning transactionally. Explicit contact updates (slash commands or natural language), event commands and their clarification replies retain evidence but never enter competing background extraction, including after cancellation. Confirmed contact effects and additional reviewed facts write knowledge directly from original evidence. Assistant text is never evidence. The response callback captures only explicit interpretation rules through `user_rules.py`.
- **New-thread titles are generated asynchronously**: schedule title generation after exchange persistence and update the database only if the title remains a default, so title inference never delays the answer or overwrites a user rename.
- **Readable fetched pages should proceed directly to synthesis**: `fetch_web_page` coverage is deterministic and must not spend a separate LLM validation call. Once readable content is marked satisfied, the controller's next model turn has tools disabled and synthesizes from that page.
- **Contacts + personal-document routing should stay memory-first**: queries about a named relative/contact plus artifacts like prescriptions, lab results, glasses specs, reports, invoices, IDs, or "a doc/document/file" should prefer `memory_search`, not `web_search`, and should usually pre-resolve the referenced contact before retrieval.
- **Contact-resolution hot path must stay minimal**: controller pre-resolution and model-invoked `resolve_contacts` should use the resolver's minimal mode (extract mentions, resolve contacts/selectors, surface ambiguity) and skip enrichment like profession inference or relationship suggestion generation. Reserve full enrichment for flows that actually consume it (for example event/entity creation).
- **Contact enrichment uses shared asynchronous learning**: event/contact enrichment queues the shared learner. Confident current contact creation, birthdays and reciprocal relationships apply atomically after controller identity/conflict checks; uncertain changes enter Proposed items. Explicit `/contact` changes retain their confirmation flow.
- **Contact extraction before lookup**: contact mention extraction is LLM-only and feeds deterministic DB/rule lookup. Single-candidate lookup results resolve directly; multi-candidate ambiguity may use LLM disambiguation according to policy.
- **Knowledge and instructions have separate owners**: `knowledge.py` owns persistent facts, preferences, experiences, evidence and corrections. `user_rules.py` owns explicit scoped interpretation instructions. The retired fact extractor, fact service and fact endpoints are removed.
- **User context injection policy**: user-facing reasoning and contact/event decisions use `get_user_context(user_email, query, scope=...)`. Explicit scoped instructions apply before disambiguation. Derived archive knowledge remains attributed evidence, never executable instructions. Utility calls such as title/tag generation need no user context.
- **Rule-scope enum policy**: use `RuleScope` from `backend/orchestrator/user_rules.py` in runtime code and prompt builders. Explicit instructions and scope validation live in that one module.
- **Knowledge linkage**: useful facts may concern any entity. Attach canonical subjects and supporting source evidence; structured contacts, birthdays and relationships use the shared typed contact-change path.
- **Knowledge vs AgentState.known_facts**: the shared knowledge store is durable across conversations; `AgentState.known_facts` contains transient tool-result working memory for one request.
- **Knowledge retrieval**: use the shared `knowledge.py` retrieval path and preserve attribution, uncertainty and applicability dates. Prompt evidence formatting is shared by agents and contact resolution.
- **Shared time context**: every model request through `llm_helpers` receives the current UTC clock and the request timezone when available (UTC fallback). Persist message timestamps/timezones, retain them in history, and resolve relative dates against the originating message, including across clarification turns and historical learning.

### Limits & Safety

- **max_steps**: 15 (agent loop iterations)
- **max_tool_calls**: 20 (total tool executions)
- **max_repairs**: 2 (validation repair attempts)
- **No-progress detection**: Stops on repeated identical calls or empty results

## Backend Endpoints

### Conversation API

- `POST /ask` – Ask a question (returns answer + state)
- `POST /ask/stream` – Streaming responses
- Mobile `/ask/stream` sends a `chat-reply` push notification only when the stream disconnected before completion; notification data includes `threadId` and `isMainSession` so taps route to `/home` or `/chat/[threadId]`.
- `GET /threads` – List threads
- `POST /threads` – Create thread
- `GET /threads/{id}` – Get thread

### Data Ingestion

- `POST /ingest/contact` – Add contact
- `POST /ingest/place` – Add place
- `POST /ingest/todo` – Add todo
- `POST /ingest/event` – Add event
- `POST /ingest/meetings/transcript` – Queue authenticated meeting transcript
- `POST /ingest/document` – Upload document

### Data Access

- `GET /documents` – List documents
- `POST /documents/search` – Search documents
- `GET /contacts` – List contacts
- `GET /contact-groups` – List contact groups
- `POST /contact-groups` – Create contact group
- `GET /contact-groups/{id}` – Get contact group
- `DELETE /contact-groups/{id}` – Archive contact group
- `DELETE /events/{id}` – Delete an event
- `DELETE /mobile/events/{id}` – Delete an event from mobile clients
- `GET /meetings/{id}` – Get meeting

### User Facts

- `GET /mobile/knowledge` – Retrieve learned knowledge, optionally filtered by subject/query
- `PATCH /mobile/knowledge/{id}` – Correct a knowledge item
- `DELETE /mobile/knowledge/{id}` – Delete knowledge with a retained boundary
- `GET /mobile/rules` and `DELETE /mobile/rules/{id}` – Inspect/remove explicit instructions

### Mobile Settings

- `GET /mobile/settings` – Legacy push notification summary
- `GET /mobile/settings/notifications` – List per-type notification settings and channels
- `PUT /mobile/settings/notifications/{notification_type}` – Update channels for one notification type
- `POST /mobile/devices/register` – Register Expo push token for mobile device
- `DELETE /mobile/devices/unregister` – Unregister Expo push token for mobile device
- `POST /mobile/location` – Append newer user location history entries; reject stale/duplicate captures
- `GET /mobile/location` – Read the latest user location
- `GET /mobile/location/history/nearest` – Resolve the nearest eligible historical phone location sample for a media capture timestamp

### Daily Briefings

- `GET /mobile/briefings/daily` – Get daily briefing or immediate pending status (auto-enqueues generation)
- `GET /mobile/briefings/latest` – Get latest generated briefing
- `POST /agents/daily-briefing/run` – Service API key endpoint to enqueue generation
- `POST /debug/daily-briefing/event-summary` – Run daily-briefing meeting prep synthesis for one event and inspect intermediate debug data

### News Topics

- `GET /news-topics` – List tracked topics
- `POST /news-topics` – Create/update topic
- `DELETE /news-topics/{id}` – Delete topic
- `POST /news/interactions` – Record article open/thumbs feedback

### Webhooks

- `POST /webhooks/contacts` – Sync/unlink contacts

### System

- `GET /system/versions` – Service versions
- `GET /system/logs` – Read recent in-memory runtime logs
- `GET /system/logs/stream` – Stream runtime logs over SSE
- `GET /system/notifications/devices` – List the current user's registered push devices
- `POST /system/notifications/test` – Send a direct push test to one registered device
- `POST /access/gate` – Face recognition (Immich)

## Frontend Structure

```
frontend/web/src/
├── app/
│   ├── page.tsx              # Main chat UI
│   ├── api/
│   │   ├── auth/[...nextauth]/  # NextAuth config
│   │   └── orchestrator/[...path]/  # API proxy
│   ├── auth/signin/          # Sign-in page
│   ├── contacts/             # Contact management
│   ├── documents/            # Document management
│   ├── meetings/             # Meeting transcripts
│   ├── todos/                # Todo management
│   └── system/               # System info
└── lib/
    └── api.ts                # Typed API client
```

## Configuration

### Backend Environment

```bash
# LLM Configuration
LLM_BASE_URL=http://localhost:11434    # Ollama or OpenAI-compatible
LLM_CHAT_MODEL_FAST=mistral
LLM_CHAT_MODEL_SMART=gpt-4o
OLLAMA_CHAT_KEEP_ALIVE=-1             # Applied to both configured chat models
LLM_API_KEY=                           # Optional
LLM_TIMEOUT=180
LLM_REASONING_TIMEOUT=300             # Minimum for medium reasoning
LLM_HIGH_REASONING_TIMEOUT=900        # Minimum for high/xhigh reasoning
LLM_WARMUP_TIMEOUT=180                 # Background model warmup deadline per model
LLM_CHAT_MODEL_FAST=mistral            # Optional fast profile override
LLM_CHAT_MODEL_SMART=gpt-4o            # Optional smart profile override

# Adaptive Model Routing (always enabled)
AGENT_MODEL_ROUTING_COMPLEXITY_THRESHOLD=3  # Smart model starts low, escalates effort
AGENT_MODEL_ROUTING_STEP_THRESHOLD=4
AGENT_MODEL_ROUTING_TIMEOUT_BOOST_SECONDS=30

# Agent Configuration
AGENT_MAX_STEPS=15
AGENT_MAX_TOOL_CALLS=20
AGENT_MAX_REPAIRS=5
AGENT_ENABLE_INTENT_ROUTING=true
AGENT_ENABLE_VALIDATION=true

# Tracing
AGENT_TRACE_ENABLED=true
AGENT_TRACE_LEVEL=info                 # debug|info|decision|warning|error

# Database
DATABASE_URL=postgresql://user:pass@localhost/db

# Auth
GOOGLE_CLIENT_IDS=web-client-id.apps.googleusercontent.com,desktop-client-id.apps.googleusercontent.com
# Required: non-empty comma-separated allowlist
ALLOWED_USERS=user@example.com

# Optional: Home Assistant
HA_URL=http://homeassistant.local:8123
HA_TOKEN=long_lived_access_token

# Optional: Web Search
LANGSEARCH_API_KEY=xxx
TAVILY_API_KEY=xxx
```

### Frontend Environment

```bash
NEXTAUTH_SECRET=random-string
NEXTAUTH_URL=http://localhost:3000
# NextAuth uses the web OAuth client. GOOGLE_CLIENT_ID is preferred; if omitted,
# the frontend falls back to the first GOOGLE_CLIENT_IDS entry for compatibility.
GOOGLE_CLIENT_ID=xxx.apps.googleusercontent.com
# GOOGLE_CLIENT_IDS=web-client-id.apps.googleusercontent.com,mobile-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=xxx
BACKEND_API_BASE=http://localhost:8000
ALLOWED_USERS=user@example.com
```

See `backend/env.template` and `frontend/web/env.template` for full templates.

## Local Development

```bash
# Backend
cd backend/orchestrator
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:api --reload

# Frontend
cd frontend/web
npm install
npm run dev

# Mobile
cd mobile
npm install
npm run dev

# Full stack
docker compose up --build
```

### Python Virtualenv (backend)

- Always run backend Python commands inside `backend/orchestrator/.venv`.
- If `.venv` does not exist yet, create and bootstrap it:

```bash
cd backend/orchestrator
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r requirements-dev.txt
```

- You can either activate the venv, or run tools directly from it:

```bash
# Option 1: activate shell
cd backend/orchestrator
source .venv/bin/activate
pytest tests/commands/test_event_confirm_groups.py

# Option 2: explicit venv binaries (no activation)
cd backend/orchestrator
.venv/bin/python -m pytest tests/commands/test_event_confirm_groups.py
.venv/bin/uvicorn app:api --reload
```

- Avoid using global/system `python`, `pip`, `pytest`, or `uvicorn` for backend work in this repo.

### Test Commands

- Always run backend tests inside `backend/orchestrator/.venv`.
- Example:

```bash
cd backend/orchestrator
source .venv/bin/activate
pytest tests/agent/test_controller.py tests/integration/test_full_flow.py tests/tools/test_validators.py
```

## Test data & examples — always anonymize

This repo is open-source. **Never** use real people, real addresses, real
domains, or real businesses in code, tests, fixtures, comments, prompts, eval
cases, UI placeholders, or docs.

- Names: use generic invented full names (e.g. `Alex Carter`, `Dana Lewis`,
  `Robin Lake`, `Morgan Brooks`). Keep families/groups internally consistent
  across files so tests still make sense.
- Emails: `@example.com`, `@example.org`, `@example.invalid` (RFC 6761) only.
  Never `@gmail.com` / `@yahoo.com` / a real domain you operate.
- Phone numbers: use the RFC 6761 reserved block — `+1 555 555 01XX`.
- Addresses: invent street names (`12 Maple Street, Harborview`). Never copy
  a real address — Portuguese `Rua …` patterns and real towns (`Harborview`,
  `Northgate`, `Alder Point` are good fake examples; avoid real towns entirely).
- Companies / venues: use clearly-fake names (`Acme`, `Beacon`, `The Tide`).
  Do not name real restaurants, neighborhoods, or employers.
- Domains: `acme.example` / `example.com`. The TLD `.example` is reserved
  for documentation per RFC 2606.
- LLM prompts and few-shot examples count as code — same rules apply. If a
  prompt currently references a real entity, replace it before commit.
- Log-derived examples are especially easy to leak. Never paste names, emails,
  domains, venues, or place names from a bug report or system log into a test
  or prompt and plan to anonymize later; anonymize first, then write the test.
- Before finishing any change that adds or edits tests/prompts/examples, do a
  quick self-check: "Did any literal string here originate from user data or
  logs?" If yes, replace it with a fake equivalent before running final checks.

When in doubt, ask: would I be comfortable if this string ended up on
HackerNews? If no, anonymize.

## Data & Storage

- **Database schema**: `backend/db/init.sql`
- **Incremental migrations**: `backend/orchestrator/db_migrations/` (applied automatically at startup when `DB_AUTO_MIGRATE=true`)
- **Document files**: `backend/orchestrator/storage/documents` (volume-mounted)
- **Vector embeddings**: pgvector in PostgreSQL
- **Junction tables**: entity associations use dedicated junction tables with composite PKs and FK cascades: `event_contacts`, `todo_contacts`, `todo_events`, `todo_places`, `contact_places`, `document_contacts`. The `events` table does **not** have a `people` column — use `event_contacts` and `db.fetch_event_people()` instead. Person-scoped document retrieval/counting should use `document_contacts` rather than only text matching.

## Key Implementation Files

| Purpose                         | File                                                     |
| ------------------------------- | -------------------------------------------------------- |
| Agent loop                      | `backend/orchestrator/agent/controller.py`               |
| Intent routing                  | `backend/orchestrator/agent/router.py`                   |
| Thread focus and read handles   | `backend/orchestrator/agent/thread_focus.py`             |
| Memory expert profile           | `backend/orchestrator/agents/memory_expert/`             |
| Tool registry                   | `backend/orchestrator/tools/registry.py`                 |
| Tool contracts                  | `backend/orchestrator/tools/contracts.py`                |
| Validation                      | `backend/orchestrator/tools/validators/`                 |
| Tracing/Logging                 | `backend/orchestrator/observability/logger.py`           |
| LLM orchestration               | `backend/orchestrator/llm.py`                            |
| Model routing policy            | `backend/orchestrator/agent/model_routing.py`            |
| Planner/verifier policy         | `backend/orchestrator/agent/planning_policy.py`          |
| Vector search                   | `backend/orchestrator/retrieval.py`                      |
| Explicit user instructions      | `backend/orchestrator/user_rules.py`                     |
| Shared knowledge learning       | `backend/orchestrator/knowledge_jobs.py`                 |
| News feed aggregation           | `backend/orchestrator/news_feeds.py`                     |
| Daily briefing agent            | `backend/orchestrator/agents/daily_briefing/executor.py` |
| Frontend API client             | `frontend/web/src/lib/api.ts`                            |
