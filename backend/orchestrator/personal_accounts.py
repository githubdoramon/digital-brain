"""Resolve a verified identity before entering the account-scoped database role."""

from uuid import uuid4

from psycopg.errors import UniqueViolation

from db import get_conn

GOOGLE_ISSUER = "https://accounts.google.com"
DEV_ISSUER = "urn:brain:development"


class AccountConflict(ValueError):
    pass


def bind_legacy(cur, legacy_owner, issuer, subject, email, issued_at):
    """Offline only. The operator chooses exactly one existing owner."""
    cur.execute(
        """UPDATE brain.personal_accounts
        SET issuer=%s,subject=%s,profile_email=%s,profile_iat=%s
        WHERE storage_namespace=%s AND account_id<>storage_namespace
          AND issuer IS NULL
        RETURNING account_id""",
        (issuer, subject, email, issued_at, legacy_owner),
    )
    if cur.fetchone():
        return
    # Retrying the offline command must not revert a subsequent profile rename.
    cur.execute(
        """SELECT 1 FROM brain.personal_accounts
        WHERE storage_namespace=%s AND account_id<>storage_namespace AND (issuer,subject)=(%s,%s)""",
        (legacy_owner, issuer, subject),
    )
    if not cur.fetchone():
        raise AccountConflict("Legacy owner is absent, reserved or already bound")


def resolve(issuer, subject, email, issued_at):
    with get_conn() as conn:
        try:
            # Serializes first sign-in and profile changes for a single subject.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (issuer + "/" + subject,)
            )
            row = conn.execute(
                """SELECT account_id,storage_namespace,profile_email,profile_iat
                FROM brain.personal_accounts WHERE issuer=%s AND subject=%s FOR UPDATE""",
                (issuer, subject),
            ).fetchone()
            if row:
                if row["profile_email"] != email and issued_at <= row["profile_iat"]:
                    raise AccountConflict("Sign in again to refresh the account profile")
                if issued_at > row["profile_iat"]:
                    conn.execute(
                        """UPDATE brain.personal_accounts SET profile_email=%s,profile_iat=%s,
                        self_contact_id=CASE WHEN profile_email<>%s THEN brain.account_self_contact(account_id)
                                             ELSE self_contact_id END
                        WHERE account_id=%s""",
                        (email, issued_at, email, row["account_id"]),
                    )
            else:
                pending = conn.execute(
                    """SELECT 1 FROM brain.personal_accounts WHERE issuer IS NULL
                    AND lower(storage_namespace)=lower(%s)""",
                    (email,),
                ).fetchone()
                if pending:
                    raise AccountConflict("This legacy account needs an explicit identity binding")
                ident = str(uuid4())
                row = conn.execute(
                    """INSERT INTO brain.personal_accounts
                    (account_id,storage_namespace,issuer,subject,profile_email,profile_iat)
                    VALUES(%s,%s,%s,%s,%s,%s) RETURNING account_id,storage_namespace""",
                    (ident, ident, issuer, subject, email, issued_at),
                ).fetchone()
            conn.commit()
        except UniqueViolation as exc:
            raise AccountConflict("This profile is already assigned to another account") from exc
    return row["account_id"], row["storage_namespace"]


def account_profile(account_id):
    with get_conn() as conn:
        row = conn.execute(
            """SELECT profile_email,storage_namespace FROM brain.personal_accounts
            WHERE account_id=%s""",
            (account_id,),
        ).fetchone()
    if not row:
        raise LookupError("Unknown personal account")
    return row


def active_accounts(emails, issuer=GOOGLE_ISSUER):
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT account_id FROM brain.personal_accounts
            WHERE issuer=%s AND profile_email=ANY(%s)""",
            (issuer, list(emails)),
        ).fetchall()
    return {row["account_id"] for row in rows}


def service_account(key):
    with get_conn() as conn:
        row = conn.execute(
            """SELECT account_id FROM personal_accounts
            WHERE account_id=%s OR lower(profile_email)=lower(%s)""",
            (key, key),
        ).fetchone()
    if not row:
        raise AccountConflict("Unknown briefing account")
    return row["account_id"]
