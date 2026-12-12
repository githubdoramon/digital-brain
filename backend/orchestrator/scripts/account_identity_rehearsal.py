"""Rehearse the coordinated identity change in a disposable populated PostgreSQL database."""

import asyncio
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import crypt, jwt
from graph_clean_install import install
from graph_rehearsal_db import local_rehearsal

OLD = "first@example.invalid"
NEW = "renamed@example.invalid"
OTHER = "second@example.invalid"


def run():
    with (
        local_rehearsal(
            "graph_release_fixture_",
            (OLD, OTHER),
            empty=True,
            graph_schema="brain_graph",
            container=os.environ.get("ACCOUNT_REHEARSAL_CONTAINER", "memdb"),
        ) as (params, target),
        TemporaryDirectory() as files,
    ):
        from tryx.waproto import whatsapp_pb2 as wa

        import async_jobs
        import auth
        import db
        import glasses_media as media
        import messaging_archive as archive
        import personal_accounts as accounts
        from db_migrations import run_pending_migrations
        from graph_request_context import as_viewer
        from messaging_normalization import Origin, normalize_message
        from scripts.account_cutover import stored_owners

        os.environ["GLASSES_MEDIA_UPLOAD_DIR"] = files
        install(params, target, convert_now=False)
        run_pending_migrations(through="0116", graph_startup=lambda *_: None)
        with as_viewer(OLD), db.get_conn() as conn:
            conn.execute(
                "INSERT INTO contacts(contact_id,display_name,emails) VALUES('private-contact','Fixture contact',ARRAY[%s]::text[])",
                (OLD,),
            )
            conn.execute(
                "INSERT INTO contact_groups(group_id,owner_contact_id,name) VALUES('private-group','private-contact','Fixture group')"
            )
            group = conn.execute(
                """SELECT node_id FROM graph_node_origins
                   WHERE relation='contact_groups' AND row_key=jsonb_build_array('private-group'::text)"""
            ).fetchone()["node_id"]
            group_access = "SELECT graph_can_read_nodes(ARRAY[%s::bigint]) AS allowed"
            assert conn.execute(group_access, (group,)).fetchone()["allowed"]
            scope = conn.execute(
                "SELECT scope_id FROM graph_scopes WHERE owner_email=%s", (OLD,)
            ).fetchone()
            original_hash = conn.execute(
                "SELECT graph_source_snapshot('event','id',%s,'fingerprint') AS hash", (OLD,)
            ).fetchone()
            conn.commit()
        with as_viewer(OTHER), db.get_conn() as conn:
            conn.execute(
                "INSERT INTO contacts(contact_id,display_name) VALUES('second-contact','Other contact')"
            )
            conn.commit()
        archive_account = archive.set_connection(OLD, True)
        peer = "15555550101@s.whatsapp.net"

        def record(key):
            return normalize_message(
                proto=wa.Message(conversation="Fixture message"),
                chat=peer,
                sender=peer,
                message_id=key,
                sent_at=datetime.now(timezone.utc),
                outgoing=False,
                origin=Origin.LIVE,
            )

        existing, pending = record("first"), record("pending")
        connector = archive_account["account_id"]
        generation = archive_account["generation"]
        assert archive.stage_records(connector, generation, [existing]) == 1
        assert archive.drain_once(connector) == 1
        assert archive.stage_records(connector, generation, [pending]) == 1
        job = async_jobs.enqueue_job(
            job_type="fixture", user_email=OLD, dedupe_key="one", payload={"user_email": OLD}
        )
        metadata = dict(
            filename="demo.jpg",
            mime_type="image/jpeg",
            size=5,
            capture_key="a" * 64,
            sha256=hashlib.sha256(b"hello").hexdigest(),
        )
        session = media.create_session(OLD, metadata)["session_id"]
        media.store_chunk(OLD, session, 0, b"hel")
        from glasses_chat_receipts import claim

        os.environ["GLASSES_COMMAND_RECEIPT_DIR"] = files + "/receipts"
        voice_request = uuid4()
        assert claim(OLD, voice_request)
        with db.get_conn() as conn:
            conn.execute(
                """INSERT INTO glasses_media_receipts(user_email,capture_key,sha256,asset_id,album_id)
                VALUES(%s,'previous','checksum','asset','album')""",
                (OLD,),
            )
            first_message = conn.execute("SELECT message_id FROM messaging_messages").fetchone()
            conn.commit()
        iat = int(time.time()) - 10
        os.environ["PDF_STORAGE_DIR"] = files
        import generated_pdfs

        with patch.object(generated_pdfs, "PDF_STORAGE_DIR", Path(files)):

            def pdf_for(email):
                return generated_pdfs.create_generated_pdf(
                    title="Fixture", body_markdown="Synthetic content", user_email=email
                ).artifact_id

            owned_pdf = pdf_for(OLD)
            file_only = "file-only@example.invalid"
            separate_pdf = pdf_for(file_only)
            unowned_pdf = pdf_for(None)
            old_sidecar = Path(files) / (unowned_pdf.replace(":", "_") + ".json")
            metadata_json = json.loads(old_sidecar.read_text())
            del metadata_json["owner_email"]
            old_sidecar.write_text(json.dumps(metadata_json))

        assert stored_owners() == {OLD, "file-only@example.invalid"}
        binding = (OLD, accounts.GOOGLE_ISSUER, "subject-a", OLD, iat)
        try:
            run_pending_migrations(account_binding=("absent", *binding[1:]))
        except accounts.AccountConflict:
            pass
        else:
            raise AssertionError("Invalid binding accepted")
        with db.get_conn() as conn:
            assert (
                conn.execute("SELECT to_regclass('personal_accounts') AS r").fetchone()["r"] is None
            )
        assert run_pending_migrations(account_binding=binding, file_owners=stored_owners()) == [
            "0117_account_identity.sql"
        ]
        assert run_pending_migrations() == []
        with db.get_conn() as conn, conn.cursor() as cur:
            accounts.bind_legacy(
                cur, file_only, accounts.GOOGLE_ISSUER, "subject-file", file_only, iat
            )
            accounts.bind_legacy(cur, OTHER, accounts.GOOGLE_ISSUER, "subject-b", OTHER, iat)
            conn.commit()

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        signer = crypt.RSASigner.from_string(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            key_id="local",
        )
        public_key = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        certificates = SimpleNamespace(
            status=200, data=json.dumps({"local": public_key.decode()}).encode()
        )

        def token(email, subject, issued, **overrides):
            claims = {
                "iss": "accounts.google.com",
                "sub": subject,
                "aud": auth.GOOGLE_CLIENT_IDS[0],
                "email": email,
                "email_verified": True,
                "iat": issued,
                "exp": iat + 3600,
                **overrides,
            }
            return jwt.encode(signer, claims).decode()

        def login(email, subject, issued, **overrides):
            with patch.object(auth, "certificate_request", return_value=certificates):
                return asyncio.run(
                    auth._current_user("Bearer " + token(email, subject, issued, **overrides))
                )

        for invalid in (
            {"email_verified": False},
            {"iss": "https://issuer.example.invalid"},
            {"aud": "wrong"},
            {"sub": ""},
        ):
            claims = {"email": OLD, "subject": "subject-a", "issued": iat}
            try:
                login(**claims, **invalid)
            except auth.HTTPException as exc:
                assert exc.status_code == 401
            else:
                raise AssertionError("Invalid credentials accepted")
        before = login(OLD, "subject-a", iat)
        with patch.object(auth, "ALLOWED_USERS", {NEW, OTHER}):
            after = login(NEW, "subject-a", iat + 1)
            other = login(OTHER, "subject-b", iat + 1)
            assert before["account_id"] == after["account_id"] != other["account_id"]
            assert auth.allowed_account_ids() == {after["account_id"], other["account_id"]}
            try:
                login(NEW, "different-subject", iat + 2)
            except auth.HTTPException as exc:
                assert exc.status_code == 403
            else:
                raise AssertionError("Another subject claimed existing profile")
        with db.get_conn() as conn, conn.cursor() as cur:
            accounts.bind_legacy(cur, *binding)
            conn.commit()
        assert accounts.account_profile(after["account_id"])["profile_email"] == NEW
        owner, namespace = after["account_id"], after["storage_namespace"]
        file_id, _ = accounts.resolve(accounts.GOOGLE_ISSUER, "subject-file", file_only, iat)
        with patch.object(generated_pdfs, "PDF_STORAGE_DIR", Path(files)):
            for viewer, expected in (
                (owner, {owned_pdf, unowned_pdf}),
                (file_id, {separate_pdf}),
                (other["account_id"], set()),
            ):
                with as_viewer(viewer):
                    visible = {
                        artifact
                        for artifact in (owned_pdf, unowned_pdf, separate_pdf)
                        if generated_pdfs.get_generated_pdf_file(artifact, user_email=viewer)
                    }
                    assert visible == expected
        with as_viewer(owner), db.get_conn() as conn:
            assert conn.execute("SELECT contact_id FROM contacts").fetchall() == [
                {"contact_id": "private-contact"}
            ]
            assert (
                conn.execute(
                    "SELECT scope_id FROM graph_scopes WHERE owner_email=%s", (owner,)
                ).fetchone()
                == scope
            )
            assert (
                conn.execute(
                    "SELECT graph_source_snapshot('event','id',%s,'fingerprint') AS hash", (owner,)
                ).fetchone()
                == original_hash
            )
            assert (
                conn.execute("SELECT brain.account_self_contact(%s) AS id", (owner,)).fetchone()[
                    "id"
                ]
                == "private-contact"
            )
            assert conn.execute(group_access, (group,)).fetchone()["allowed"]
            assert media.receipt(owner, "previous")["asset_id"] == "asset"
            assert media.create_session(owner, metadata, namespace=namespace)["offset"] == 3
            assert media.store_chunk(owner, session, 3, b"lo", namespace=namespace)["offset"] == 5
            assert not claim(namespace, voice_request)
        with as_viewer(other["account_id"]), db.get_conn() as conn:
            assert conn.execute("SELECT contact_id FROM contacts").fetchall() == [
                {"contact_id": "second-contact"}
            ]
            assert not conn.execute(group_access, (group,)).fetchone()["allowed"]
            assert not media.receipt(other["account_id"], "previous")
            try:
                media.session(other["storage_namespace"], session)
            except ValueError:
                pass
            else:
                raise AssertionError("Opened another owner's upload")
        recycled = login(OLD, "new-owner-of-address", iat + 2)
        assert recycled["account_id"] not in (owner, other["account_id"])
        assert recycled["storage_namespace"] == recycled["account_id"]
        with as_viewer(recycled["account_id"]), db.get_conn() as conn:
            assert not conn.execute("SELECT 1 FROM contacts").fetchone()
            assert not conn.execute(
                "SELECT brain.single_personal_installation() AS single"
            ).fetchone()["single"]
            assert not media.receipt(recycled["account_id"], "previous")

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from graph_request_context import GraphRequestContext
        from routes.user import create_user_router

        app = FastAPI()
        app.add_middleware(GraphRequestContext)
        app.include_router(create_user_router())
        with (
            TestClient(app) as client,
            patch.object(auth, "ALLOWED_USERS", {NEW}),
            patch.object(auth, "certificate_request", return_value=certificates),
        ):
            response = client.get(
                "/mobile/account",
                headers={"Authorization": "Bearer " + token(NEW, "subject-a", iat + 3)},
            )
            assert response.status_code == 200 and response.json() == {
                "accountId": owner,
                "subject": "subject-a",
                "storageKey": hashlib.sha256(OLD.encode()).hexdigest(),
                "originalInstallationOwner": True,
            }
        claimed = async_jobs.claim_due_job(job_type="fixture")
        assert (
            claimed["job_id"] == job["job_id"]
            and claimed["user_email"] == claimed["payload"]["user_email"] == owner
        )
        assert async_jobs.mark_succeeded(claimed["job_id"], revision=claimed["revision"])
        assert archive.drain_once(connector) == 1
        reconnected = archive.set_connection(owner, True)
        assert reconnected["account_id"] == connector
        archive.stage_records(connector, reconnected["generation"], [existing, pending])
        archive.drain_once(connector)
        with db.get_conn() as conn:
            assert conn.execute("SELECT count(*) AS n FROM messaging_accounts").fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM messaging_messages").fetchone()["n"] == 2
            assert (
                conn.execute("SELECT count(*) AS n FROM messaging_revisions").fetchone()["n"] == 2
            )
            assert (
                conn.execute(
                    "SELECT message_id FROM messaging_messages WHERE external_id='first'"
                ).fetchone()
                == first_message
            )
            assert not conn.execute(
                "SELECT 1 FROM messaging_inbox WHERE processed_at IS NULL"
            ).fetchone()
    print(
        "Account migration rollback, rename, isolation, job completion, archive replay and upload resume passed."
    )


if __name__ == "__main__":
    run()
