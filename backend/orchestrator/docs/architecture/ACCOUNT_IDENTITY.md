# Account identity and the offline cutover

Digital Brain assigns a random UUID to each personal account. Google sign-in verifies the token signature, audience, issuer, expiration, subject and verified email. Both Google issuer spellings resolve to the same issuer. A verified email must pass the sign-in allowlist. A changed address on the same subject updates the profile. A different subject cannot claim an existing account by presenting its email.

Migration 0117 preserves graph scope IDs and native record IDs. The 49 existing database tables with `user_email` or `owner_email` columns retain their SQL interfaces. Those columns and `todos.analysis_owner` now reference `brain.personal_accounts.account_id`. The installation services keep separate non-login principals. An unbound legacy owner retains an independent account until the operator binds it.

Workers select accounts through the registry and claim existing jobs by their original IDs. Messaging account IDs, generations, cursor positions, inboxes, message IDs and revisions survive. Calendar credentials and Teams connections stay attached to their original rows. Google Calendar consent checks the Google subject. OAuth state for each connector is bound to the initiating signed-in Google account.

Each account has an immutable storage namespace. Existing deterministic hashes for graph erasures, imported record suffixes, PDFs, glasses action and chat receipts, upload sessions and Immich asset IDs continue to work. The graph operator’s `--brain-owner` argument takes the internal account ID after cutover. A migrated namespace can contain the historical email. Only the authenticated account supplies that namespace. New accounts use their own UUID. PDF sidecars and partial upload manifests remain usable in place. The cutover inventories explicit owners in both file formats. Historical email mentioned within a contact, transcript, document or robot command audit entry remains part of that record.

Android fetches its account binding through the authenticated mobile proxy. Native workers check the cached Google subject when getting a fresh token. Foregrounding the app retries a failed binding. The original widget can keep its date, session and pending actions when its legacy namespace matches. Wake captures and speech-test jobs retain their existing private storage key. Glasses media already uses the Google subject. The original installation account retains the previous unlabelled location queue. Other accounts use separate queue files.

## Before the maintenance window

- Confirm which exact legacy owner belongs to each Google identity. Case variants that collide in old case-insensitive file formats need review. The transaction rejects ambiguous namespaces. Identify any owner present only in hashed receipt directories or offline device storage and supply it with `--file-owner`.
- Configure the Google client audiences and both sign-in allowlists. When changing address, add the new verified email before signing in. The first successful sign-in updates the worker account selection. Keep the existing connector encryption keys, private storage volumes and mount paths.
- For a phone used by several people, resolve or drain the old unlabelled location queue with its original owner signed in before upgrading. An existing single-user phone can resume the queue after its first foreground sign-in on the new build.
- Obtain a fresh Google ID token from the intended account using a configured OAuth client. The signed-in web session exposes its ID token through NextAuth's session endpoint. Enter the token at the command's private terminal prompt. Keep it out of command arguments, logs and chat. Production requires Google authentication with development bypass disabled.
- Use matching backend, web and native Android builds. Reserve disk and WAL capacity for rewriting owner columns, rebuilding affected indexes and validating foreign keys. The migration role needs DDL access to both schemas and permission to set `session_replication_role`.

## Coordinated cutover

1. Stop all application writers, workers, connector children, upload handlers and other replicas. Take a consistent, restorable backup of PostgreSQL and the corresponding private volumes. Keep the old builds available.
2. Use a one-off shell in the new orchestrator image with its usual database settings and mounted storage volumes, bypassing normal service startup. The database must have the graph release through 0116. New installations can use the existing graph conversion procedure through 0116 before binding the installation owner. If graph conversion leaves admission fenced, use the graph release procedure to reopen it once both migrations and their checks have passed.
3. From the orchestrator directory run the following command and supply the fresh ID token at its prompt. Substitute the exact legacy owner. Any additional file-only namespaces must be declared on this first run.

   ```sh
   python -m scripts.account_cutover --legacy-owner first@example.invalid
   ```

4. Repeat the command with the corresponding verified token for any other legacy owner that should sign in. The schema migration and first binding commit together. A failed binding rolls the migration back. Subsequent runs bind just the specified account. Development bypass uses an independent development issuer.
5. Start the new backend and web builds. Sign in, open a known record, check pending worker and connector progress, and resume one upload. Open the upgraded Android app online to install its native binding before relying on headless work. Complete any connector consent flow that was interrupted during the shutdown.

To roll back after a committed cutover, stop all new writers and restore the matched database, volumes and old builds together. Restoring the pre-cutover backup discards writes accepted since that backup.

## Disposable verification

From the orchestrator directory, run `PYTHONPATH=.:scripts .venv/bin/python scripts/account_identity_rehearsal.py`. The rehearsal uses a new database on the verified local pgvector container, synthetic identities and temporary storage. The default container is `memdb`. Set `ACCOUNT_REHEARSAL_CONTAINER` to an isolated local container name to use a different published loopback port. The rehearsal verifies rollback, subject-based sign-in, email reassignment, graph scope and erasure continuity, pending work, archive replay, receipts and partial uploads.
