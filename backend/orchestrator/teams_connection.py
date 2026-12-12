"""Independent delegated Teams authorization using the calendar app registration."""

from __future__ import annotations

import base64
import binascii
import json

import requests

from db import get_conn
from messaging_normalization import stable_id
from microsoft_calendar import _fernet, _oauth_config, _token_url

SCOPES = "openid profile email offline_access User.Read Chat.Read Team.ReadBasic.All Channel.ReadBasic.All ChannelMessage.Read.All"
FILE_SCOPES = SCOPES + " Files.Read.All"


def store(owner: str, tenant: str, user_id: str, email: str, refresh_token: str) -> None:
    owner = owner.strip().lower()
    if not all((owner, tenant, user_id, email, refresh_token)):
        raise ValueError("missing_connection_data")
    # Verify the credential itself before binding any claimed account identity.
    client_id, secret = _oauth_config()
    try:
        result = requests.post(_token_url(), data={"client_id": client_id, "client_secret": secret,
            "grant_type": "refresh_token", "refresh_token": refresh_token, "scope": SCOPES}, timeout=30)
        result.raise_for_status()
        tokens = result.json()
        id_parts = tokens["id_token"].split(".")
        claims = json.loads(base64.urlsafe_b64decode(id_parts[1] + "=" * (-len(id_parts[1]) % 4)))
        profile = requests.get("https://graph.microsoft.com/v1.0/me?$select=id,mail,userPrincipalName,displayName",
            headers={"Authorization": f"Bearer {tokens['access_token']}"}, timeout=30)
        profile.raise_for_status()
        actual = profile.json()
        actual_email = actual.get("mail") or actual.get("userPrincipalName")
        if claims.get("tid") != tenant or actual.get("id") != user_id or not actual_email:
            raise ValueError("account_mismatch")
        email = actual_email
        refresh_token = tokens.get("refresh_token") or refresh_token
    except (requests.RequestException, KeyError, TypeError, IndexError, binascii.Error, json.JSONDecodeError) as exc:
        raise ValueError("authorization_invalid") from exc
    account_id = stable_id(owner, "teams")
    encrypted = _fernet().encrypt(refresh_token.encode()).decode()
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO messaging_accounts(account_id, user_email, provider, enabled, state, context)
            VALUES (%s, %s, 'teams', TRUE, 'connecting', 'work')
            ON CONFLICT (user_email, provider) DO NOTHING""", (account_id, owner))
        cur.execute("SELECT account_id FROM messaging_accounts WHERE provider='teams' AND user_email=%s FOR UPDATE", (owner,))
        if not (selected := cur.fetchone()):
            raise ValueError("account_mismatch")
        account_id = selected["account_id"]
        cur.execute("SELECT tenant_id, microsoft_user_id FROM teams_connections WHERE account_id=%s", (account_id,))
        old = cur.fetchone()
        if old and (old["tenant_id"] != tenant or old["microsoft_user_id"] != user_id):
            raise ValueError("account_mismatch")
        cur.execute("""INSERT INTO teams_connections(account_id, tenant_id, microsoft_user_id, connected_email, refresh_token_encrypted)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT (account_id) DO UPDATE SET
            connected_email=EXCLUDED.connected_email, refresh_token_encrypted=EXCLUDED.refresh_token_encrypted,
            updated_at=NOW(), last_error=NULL""", (account_id, tenant, user_id, email, encrypted))
        from teams_identity import retain_self

        retain_self(cur, account_id, tenant, user_id, email, str(actual.get("displayName") or ""))
        cur.execute("UPDATE messaging_accounts SET enabled=TRUE, state='connected', generation=generation+1 WHERE account_id=%s", (account_id,))
        cur.execute("""UPDATE messaging_media_jobs SET status='pending',attempts=0,next_attempt_at=NOW(),
            lease_token=NULL,lease_until=NULL,error_code=NULL WHERE account_id=%s
            AND status IN ('failed','pending') AND error_code='permission_denied'""", (account_id,))
        conn.commit()


def access_token(account_id: str, *, files: bool = False) -> str:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT refresh_token_encrypted FROM teams_connections WHERE account_id=%s", (account_id,))
        row = cur.fetchone()
    if not row or not row["refresh_token_encrypted"]:
        raise ValueError("not_connected")
    old = row["refresh_token_encrypted"]
    refresh = _fernet().decrypt(old.encode()).decode()
    client_id, secret = _oauth_config()
    try:
        response = requests.post(_token_url(), data={"client_id": client_id, "client_secret": secret,
            "grant_type": "refresh_token", "refresh_token": refresh, "scope": FILE_SCOPES if files else SCOPES}, timeout=30)
    except requests.RequestException as exc:
        raise ValueError("authorization_unreachable") from exc
    if not response.ok:
        raise ValueError("authorization_expired")
    data = response.json()
    token = data.get("access_token")
    if not token:
        raise ValueError("invalid_token_response")
    if data.get("refresh_token"):
        encrypted = _fernet().encrypt(data["refresh_token"].encode()).decode()
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE teams_connections SET refresh_token_encrypted=%s, updated_at=NOW()
                WHERE account_id=%s AND refresh_token_encrypted=%s""", (encrypted, account_id, old))
            conn.commit()
    return token
