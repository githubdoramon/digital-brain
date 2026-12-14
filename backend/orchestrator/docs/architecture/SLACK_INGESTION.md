# Slack message sync

Each Digital Brain account can connect several Slack workspaces. Create one read-only internal Slack app in each workspace. In System → Messengers → Slack, choose a workspace and select joined public channels, private channels, DMs and group DMs. All sources start off. Slack Connect and organization-wide Enterprise Grid installs are outside this release.

## Backend configuration

Deploy the backend and web frontend together. Graph startup applies migration `0140_slack_workspace_connections.sql` and preserves the existing Slack account ID, messages, source selections and sync checkpoints.

Store the app list as one backend secret. Use `SLACK_APPS_FILE` for the path to a mounted JSON secret, or `SLACK_APPS_JSON` for the same JSON as an environment variable. Choose one delivery method and restart the backend after changing the list. The frontend needs no Slack secrets.

```json
[
  {
    "workspace_id": "TEXAMPLE1",
    "app_id": "AEXAMPLE1",
    "name": "First workspace",
    "client_id": "123.456",
    "client_secret": "<first app client secret>",
    "signing_secret": "<first app signing secret>"
  },
  {
    "workspace_id": "TEXAMPLE2",
    "app_id": "AEXAMPLE2",
    "name": "Second workspace",
    "client_id": "123.789",
    "client_secret": "<second app client secret>",
    "signing_secret": "<second app signing secret>"
  }
]
```

The optional `name` appears in the workspace picker. Get the IDs and secrets from each app’s Slack settings. Workspace IDs, app IDs and signing secrets must be unique within the list. Both apps use the same backend settings for the redirect and token storage.

| Variable | Value |
| --- | --- |
| `SLACK_REDIRECT_URI` | `https://brain.example.com/api/slack/callback`. Use the same origin as the frontend’s `NEXTAUTH_URL`. |
| `SLACK_TOKEN_ENCRYPTION_KEY` | A Fernet key. Keep the existing key when upgrading or adding workspaces. |

To generate a key for a new deployment, use `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` in a trusted terminal. Store the result in the deployment’s secret configuration.

The original `SLACK_WORKSPACE_ID`, `SLACK_APP_ID`, `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET`, and `SLACK_SIGNING_SECRET` still configure one app when both app-list settings are unset. When switching to a list, include the existing workspace’s original app entry. The first multi-workspace startup associates the existing grant with that registration and reuses its encrypted token. If you replace an already registered app, reconnect that workspace to authorize the new app with the same Slack user. Removing an entry pauses that workspace’s sync while keeping its archive available.

## Install each app

1. In Slack OAuth & Permissions, add the shared redirect URL to every app and request these **user token scopes**.

   - `channels:read`, `channels:history`
   - `groups:read`, `groups:history`
   - `im:read`, `im:history`
   - `mpim:read`, `mpim:history`
   - `users:read`

   Use workspace-level installation and HTTP delivery with token rotation and PKCE off. The OAuth flow binds state to the signed-in Digital Brain account and the chosen workspace. The backend verifies the app, workspace, user and granted scopes and encrypts the user token.

2. In Slack Event Subscriptions, enable Events and verify the same `https://brain.example.com/api/slack/events` URL for each app. Under events on behalf of users, subscribe to `message.channels`, `message.groups`, `message.im`, and `message.mpim`. Subscribe to `tokens_revoked` and `app_uninstalled` if Slack lists them under workspace lifecycle events. Save before requesting installation.
3. Sign into Digital Brain, open **System → Messengers → Slack**, choose the workspace and click **Connect Slack**. After any workspace approval step, return to **Connect Slack** to complete authorization. Select a test channel and DM and verify a historical message, a new thread reply, an edit and a deletion.

## Sync and coverage

Webhooks keep the original request body through the frontend proxy. The backend identifies the app by its signing secret, then checks the signed app ID, workspace and user authorization before accepting messages for selected, available sources. Slack may include a single OAuth authorization when several installations can see an event. The connector uses the authorizations Slack includes and independently polls each owner's selected sources. Other authorized owners can recover messages and observable edits through polling. A missing message during polling is ambiguous, so deletion markers require explicit events.

The worker scans conversation history and thread replies separately. It stages each page before advancing its checkpoint, respects workspace/method throttle delays, and checks generation and selection again during archive projection. It imports the preceding six calendar months. An older parent can identify recent replies without importing its older text. Discovery of older thread roots is bounded to 20 extra history pages per source and the picker shows partial history when that limit is reached. Slack retention, access, unsupported message types and events missed during a prolonged outage can also limit coverage. The archive uses exact Slack timestamps and workspace-scoped sender identities. Attachments are filename, size and type references. Explicit archive erasure uses the existing graph source erasure path and blocks replay for the Slack message key.

Deselecting a conversation or disconnecting its workspace stops capture for that source. Other workspaces continue syncing independently. Revoking a grant requires reconnecting the same Slack identity. Synced Slack messages are available to Brain chat and scheduled intelligence. Historical snapshots enter knowledge-only learning, and current evidence follows the standard intelligence workflow.

[Slack OAuth](https://docs.slack.dev/authentication/installing-with-oauth/) · [Slack Events API](https://docs.slack.dev/apis/events-api/) · [Slack app approval](https://slack.com/help/articles/222386767-Manage-app-approval-for-your-workspace)
