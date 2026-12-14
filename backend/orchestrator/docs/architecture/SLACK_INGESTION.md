# Slack message sync

The Slack connector is a read-only custom app for a single authorized workspace. Each Digital Brain account connects its own Slack user. In System → Messengers → Slack, select joined public channels, private channels, DMs and group DMs. All sources start off. Slack Connect and organization-wide Enterprise Grid installs are outside this release.

## Deploy and install

1. Deploy the backend and web frontend together. The normal graph startup applies migration `0139_slack_messaging.sql`.
2. Set the following backend environment variables through the deployment’s secret configuration.

   | Variable | Value or source |
   | --- | --- |
   | `SLACK_APP_ID` | Slack app → Basic Information → App Credentials → App ID |
   | `SLACK_WORKSPACE_ID` | Workspace ID for the internal Slack app |
   | `SLACK_CLIENT_ID` | Slack app → Basic Information → App Credentials |
   | `SLACK_CLIENT_SECRET` | Slack app → Basic Information → App Credentials |
   | `SLACK_SIGNING_SECRET` | Slack app → Basic Information → App Credentials |
   | `SLACK_TOKEN_ENCRYPTION_KEY` | A new Fernet key. Keep it across deploys. |
   | `SLACK_REDIRECT_URI` | `https://brain.example.com/api/slack/callback`. Use the same origin as the frontend’s `NEXTAUTH_URL`. |

   To generate the encryption key in a trusted terminal, use `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`. Store the generated value directly in the deployment’s secret configuration.

3. In Slack OAuth & Permissions, verify the redirect URL and these **user token scopes**.

   - `channels:read`, `channels:history`
   - `groups:read`, `groups:history`
   - `im:read`, `im:history`
   - `mpim:read`, `mpim:history`
   - `users:read`

   Use workspace-level installation, HTTP delivery, and the app’s current OAuth settings with token rotation and PKCE off. The OAuth flow binds state to the signed-in Digital Brain account, verifies the Slack app, workspace, user and granted scopes, and encrypts the user token on the backend. The user token is issued by Slack during installation.

4. In Slack Event Subscriptions, enable Events and verify `https://brain.example.com/api/slack/events` after deployment. Under events on behalf of users, subscribe to `message.channels`, `message.groups`, `message.im`, and `message.mpim`. Subscribe to `tokens_revoked` and `app_uninstalled` if Slack lists them under workspace lifecycle events. Save before requesting installation.
5. Sign into Digital Brain and use **Connect Slack** from its Slack settings to start the workspace installation/authorization request. Completing it through Digital Brain lets the OAuth callback bind the grant to the owner. After any workspace approval step, return to **Connect Slack** to complete authorization. Select a test channel and DM and verify a historical message, a new thread reply, an edit and a deletion.

## Sync and coverage

Webhooks keep the original request body through the frontend proxy. The backend verifies the signed request and accepts messages only for explicitly authorized users and selected, available sources. Slack may include a single OAuth authorization when several installations can see an event. The connector uses the authorizations Slack includes and independently polls each owner's selected sources. Other authorized owners can recover messages and observable edits through polling. A missing message during polling is ambiguous, so deletion markers require explicit events.

The worker scans conversation history and thread replies separately. It stages each page before advancing its checkpoint, respects workspace/method throttle delays, and checks generation and selection again during archive projection. It imports the preceding six calendar months. An older parent can identify recent replies without importing its older text. Discovery of older thread roots is bounded to 20 extra history pages per source and the picker shows partial history when that limit is reached. Slack retention, access, unsupported message types and events missed during a prolonged outage can also limit coverage. The archive uses exact Slack timestamps and workspace-scoped sender identities. Attachments are filename, size and type references. Explicit archive erasure uses the existing graph source erasure path and blocks replay for the Slack message key.

Deselecting or disconnecting stops capture. Revoking a grant requires reconnecting the same Slack identity. Synced Slack messages are available to Brain chat and scheduled intelligence. Historical snapshots enter knowledge-only learning, and current evidence follows the standard intelligence workflow.

[Slack OAuth](https://docs.slack.dev/authentication/installing-with-oauth/) · [Slack Events API](https://docs.slack.dev/apis/events-api/) · [Slack app approval](https://slack.com/help/articles/222386767-Manage-app-approval-for-your-workspace)
