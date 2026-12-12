"""Offline account cutover. Read a fresh Google ID token without echoing or logging it."""

import argparse
import getpass
import json
import os
import time
from pathlib import Path

from auth import DEV_BYPASS_AUTH, DEV_USER_EMAIL, verified_identity, verify_google_token
from db import get_conn
from db_migrations import run_pending_migrations
from personal_accounts import DEV_ISSUER, bind_legacy


def stored_owners():
    owners = set()
    for root, pattern, field in (
        (
            Path(os.getenv("PDF_STORAGE_DIR", "/app/storage/generated-pdfs")),
            "pdf_*.json",
            "owner_email",
        ),
        (
            Path(os.getenv("GLASSES_MEDIA_UPLOAD_DIR", "storage/glasses-media")),
            "*/manifest.json",
            "user",
        ),
    ):
        for path in root.glob(pattern):
            if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 1024 * 1024:
                raise ValueError(f"Review unexpected account metadata in {root}")
            metadata = json.loads(path.read_text())
            # Older generated PDFs can predate the optional owner field.
            owner = metadata.get(field) if field == "owner_email" else metadata[field]
            if owner is not None:
                if not isinstance(owner, str) or not owner.strip():
                    raise ValueError(f"Review unexpected account metadata in {root}")
                owners.add(owner)
    return owners


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-owner", required=True, help="Exact existing owner to bind")
    parser.add_argument(
        "--file-owner",
        action="append",
        default=[],
        help="Additional exact legacy owner with only hashed receipts or offline device data",
    )
    args = parser.parse_args()
    if DEV_BYPASS_AUTH:
        identity = DEV_ISSUER, "local", DEV_USER_EMAIL, int(time.time())
    else:
        identity = verified_identity(
            verify_google_token(getpass.getpass("Fresh Google ID token: "))
        )
    binding = (args.legacy_owner, *identity)
    with get_conn() as conn:
        converted = conn.execute(
            "SELECT to_regclass('brain.personal_accounts') AS table_name"
        ).fetchone()["table_name"]
    files = set() if converted else stored_owners() | set(args.file_owner)
    applied = run_pending_migrations(through="0117", account_binding=binding, file_owners=files)
    if "0117_account_identity.sql" not in applied:
        with get_conn() as conn, conn.cursor() as cur:
            bind_legacy(cur, *binding)
            conn.commit()
    print("Account binding complete.")


if __name__ == "__main__":
    main()
