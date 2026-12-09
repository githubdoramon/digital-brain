"""Identity for the verified Teams account, independent of message capture."""

from messaging_normalization import stable_id


def retain_self(cur, account_id: str, tenant: str, user_id: str, email: str, display_name: str = "") -> None:
    external_id = stable_id(tenant, user_id) + "@teams.user"
    # The email is a useful fallback until Graph supplies a display name.
    # Do not overwrite an established name or any contact association.
    name = str(display_name or email or "")[:512]
    cur.execute(
        """INSERT INTO messaging_identities(identity_id, account_id, external_id, display_name, is_self)
        VALUES (%s, %s, %s, %s, TRUE)
        ON CONFLICT (account_id, external_id) DO UPDATE SET
            is_self=TRUE,
            display_name=CASE
                WHEN messaging_identities.display_name = '' THEN EXCLUDED.display_name
                WHEN %s <> '' AND messaging_identities.display_name = %s THEN EXCLUDED.display_name
                ELSE messaging_identities.display_name END
        WHERE NOT messaging_identities.is_self OR messaging_identities.display_name = ''
           OR (%s <> '' AND messaging_identities.display_name = %s
               AND messaging_identities.display_name <> EXCLUDED.display_name)""",
        (stable_id(account_id, external_id), account_id, external_id, name, display_name, email,
         display_name, email),
    )


def ensure_existing(owner: str, *, connection_factory=None) -> None:
    """Backfill an already-connected account without requiring new Graph access."""
    from db import get_conn

    with (connection_factory or get_conn)() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT a.account_id, t.tenant_id, t.microsoft_user_id, t.connected_email
            FROM messaging_accounts a JOIN teams_connections t USING(account_id)
            WHERE a.user_email=%s AND a.provider='teams' AND a.enabled
              AND t.refresh_token_encrypted IS NOT NULL FOR UPDATE OF a""",
            (owner,),
        )
        account = cur.fetchone()
        if account:
            retain_self(cur, account["account_id"], account["tenant_id"],
                        account["microsoft_user_id"], account["connected_email"])
        conn.commit()
