# ruff: noqa: F811
"""Read-path integration against disposable PostgreSQL and synthetic evidence."""

from psycopg.types.json import Jsonb

import retrieval
from tests.test_intelligence import database  # noqa: F401
from tools.handlers.memory import handle_get_events, handle_search_memories

OWNER = "reader@example.com"
OTHER = "other@example.com"


def test_knowledge_search_retains_owner_subject_revision_and_evidence(database):
    evidence = [
        {
            "source_ref": "event:review",
            "quote": "Alex owns the Beacon review.",
            "source_at": "2026-06-01T10:00:00Z",
        }
    ]
    with database() as conn:
        conn.execute(
            "INSERT INTO contacts(contact_id,display_name) VALUES('participant-alpha','Alex Carter')"
        )
        for ident, owner, deleted in [
            ("visible", OWNER, False),
            ("private", OTHER, False),
            ("deleted", OWNER, True),
        ]:
            conn.execute(
                """INSERT INTO intelligence_knowledge(knowledge_id,user_email,subject_ref,predicate,statement,status,evidence,inferred,valid_until,deleted_at)
                VALUES(%s,%s,'contact:participant-alpha',%s,'Alex owns the Beacon review.','uncertain',%s,true,'2026-12-31',CASE WHEN %s THEN NOW() END)""",
                (ident, owner, ident, Jsonb(evidence), deleted),
            )
    result = handle_search_memories(
        {"query": "Beacon", "sources": ["knowledge"], "contact_ids": ["participant-alpha"]},
        user_email=OWNER,
    )
    assert result["count"] == 1
    fact = result["results"][0]
    assert fact["id"] == "visible" and fact["kind"] == "knowledge"
    assert fact["statement"] == "Alex owns the Beacon review."
    assert {"title", "snippet", "user_email"}.isdisjoint(fact)
    assert fact["evidence"] == evidence and fact["inferred"]
    assert fact["status"] == "uncertain" and fact["subjects"] == ["contact:participant-alpha"]
    assert fact["revision"] == 1 and fact["valid_until"].year == 2026
    assert not handle_search_memories(
        {"query": "Beacon", "sources": ["knowledge"], "contact_ids": ["unrelated"]},
        user_email=OWNER,
    )["results"]
    assert not handle_search_memories({"query": "Beacon", "sources": ["knowledge"]})["results"]


def test_literal_title_recall_ignores_missing_generic_terms(database, monkeypatch):
    with database() as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public")
        conn.execute(
            "ALTER TABLE events ADD COLUMN what_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(title,'') || ' ' || coalesce(summary,''))) STORED"
        )
        conn.execute(
            "INSERT INTO events(id,title,summary) VALUES('beacon','Beacon planning','Budget review'),('standup','Weekly standup','Team meeting participants')"
        )
    monkeypatch.setattr(retrieval, "get_conn", database)
    assert not retrieval.bm25_search("Beacon meeting participants")
    hits = retrieval.title_token_search("Beacon meeting participants")
    assert set(hits) == {"beacon"} and hits["beacon"] > 0


def test_event_attendees_use_junction_links_and_stored_emails(database, monkeypatch):
    from datetime import datetime, timezone

    import db

    with database() as conn:
        conn.execute(
            "ALTER TABLE events ADD COLUMN end_date timestamptz, ADD COLUMN tags text[], ADD COLUMN types text[], ADD COLUMN external_id text, ADD COLUMN place_id text"
        )
        conn.execute(
            "ALTER TABLE places ADD COLUMN city text, ADD COLUMN country text, ADD COLUMN lat float8, ADD COLUMN lon float8"
        )
        conn.execute(
            "INSERT INTO contacts(contact_id,display_name,emails) VALUES('self','Morgan Brooks',ARRAY[%s]),('participant-alpha','Alex Carter',ARRAY['alex@example.com'])",
            (OWNER,),
        )
        conn.execute(
            "INSERT INTO events(id,title,start_date) VALUES('beacon','Beacon planning',%s)",
            (datetime(2026, 6, 1, 10, tzinfo=timezone.utc),),
        )
        conn.execute(
            "INSERT INTO event_contacts VALUES('beacon','participant-alpha'),('beacon','self')"
        )
    monkeypatch.setattr("contacts.get_self_contact_id", lambda account_id: "self" if account_id == OWNER else None)
    monkeypatch.setattr(db, "get_conn", database)
    monkeypatch.setattr("tools.handlers.memory._queue_retrieved_knowledge", lambda *a: None)
    result = handle_get_events(
        {
            "action": "by_time_span",
            "time_start": "2026-06-01T00:00:00Z",
            "time_end": "2026-06-01T23:59:59Z",
        },
        user_email=OWNER,
    )
    people = {person["contact_id"]: person for person in result["events"][0]["people"]}
    assert (
        people["participant-alpha"]["emails"] == ["alex@example.com"]
        and not people["participant-alpha"]["is_self"]
    )
    assert people["self"]["is_self"]


def test_contact_fact_pages_need_no_topic_and_exclude_citations(database):
    with database() as conn:
        for index, (owner, subject) in enumerate([
            (OWNER, "contact:alex"), (OWNER, "contact:alex"), (OWNER, "contact:alex"),
            (OTHER, "contact:alex"), (OWNER, "contact:someone-else"),
        ]):
            conn.execute(
                """INSERT INTO intelligence_knowledge
                    (knowledge_id,user_email,subject_ref,predicate,statement,status,evidence,updated_at)
                    VALUES(%s,%s,%s,%s,'A learned statement','current',%s,%s)""",
                (f"fact-{index}", owner, subject, f"fact-{index}", Jsonb([{"quote": "A long source"}]),
                 f"2026-01-0{index + 1}"),
            )
    args = {"sources": ["knowledge"], "contact_ids": ["alex"], "limit": 2, "sort_order": "newest"}
    first = handle_search_memories(args, user_email=OWNER, question="list all facts about Alex")
    assert [row["id"] for row in first["results"]] == ["fact-2", "fact-1"]
    assert all("evidence" not in row for row in first["results"])
    assert first["has_more"] and first["next_offset"] == 2
    second = handle_search_memories({**args, "offset": first["next_offset"]}, user_email=OWNER)
    assert [row["id"] for row in second["results"]] == ["fact-0"]
    assert not second["has_more"] and "next_offset" not in second


def test_directory_and_relationship_reads_fetch_only_requested_sections(database, monkeypatch):
    import contacts
    import knowledge
    from tools.handlers.resolution import handle_lookup_contact

    with database() as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public")
        conn.execute("ALTER TABLE events ADD COLUMN tags text[]")
        conn.execute("UPDATE contacts SET emails=ARRAY['alex@example.com'], comments='Beach club' WHERE contact_id='alex'")
        conn.execute("INSERT INTO contacts(contact_id,display_name,phones) VALUES('sam','Sam',ARRAY['555-0101'])")
        conn.execute("""INSERT INTO contact_relationships(relationship_id,from_contact_id,to_contact_id,
                        relationship_type,reciprocal_type) VALUES('relation','alex','sam','friend','friend')""")
    monkeypatch.setattr(contacts, "get_conn", database)
    monkeypatch.setattr(contacts, "_vector_candidate_contact_scores", lambda *a, **k: {})
    with monkeypatch.context() as guards:
        def unexpected(*args, **kwargs):
            raise AssertionError("directory lookup expanded facts or relationships")

        guards.setattr(knowledge, "list_items", unexpected)
        guards.setattr(knowledge, "contact_matches", unexpected)
        guards.setattr(contacts, "_collect_contact_relationships", unexpected)
        result = handle_lookup_contact({"action": "search", "query": "Alex"}, user_email=OWNER)
        alex, = result["contacts"]
        assert alex["contact_id"] == "alex" and alex["emails"] == ["alex@example.com"]
        assert "knowledge" not in alex and "relationships" not in alex
    args = {"action": "get_relationships", "contact_id": "alex"}
    friend, = handle_lookup_contact(args, user_email=OWNER)["relationships"]
    assert friend["contact_name"] == "Sam" and "related_contact" not in friend
    friend, = handle_lookup_contact({**args, "include_contact_details": True}, user_email=OWNER)["relationships"]
    assert friend["related_contact"]["phones"] == ["555-0101"]
    member, = contacts.search_contacts_by_group_hint("beach")
    assert set(member) == {"contact_id", "display_name", "match_score", "match_reason"}


def test_document_passage_and_recap_read_bounded_text_from_postgres(database, monkeypatch):
    import json
    from contextlib import contextmanager

    from psycopg import Cursor

    import document_passages
    from tools.handlers.memory import handle_get_document

    # Check what actually crosses the driver boundary, before any Python projection.
    class PassageCursor(Cursor):
        def fetchone(self):
            row = super().fetchone()
            if row:
                assert "raw_metadata" not in row
                assert len(row["content"]) <= 4000
                assert len(json.dumps(row, ensure_ascii=False, default=str).encode()) < 16_000
            return row

    @contextmanager
    def passage_connection():
        with database() as conn:
            conn.cursor_factory = PassageCursor
            yield conn

    monkeypatch.setattr(document_passages, "get_conn", passage_connection)
    original = "Text å🚀\n" * 2500 + "GARANTÍA. [*] Final clause."
    translated = "Translation " * 5000
    with database() as conn:
        conn.execute("""ALTER TABLE documents ADD COLUMN IF NOT EXISTS file_size bigint,
            ADD COLUMN IF NOT EXISTS file_name text, ADD COLUMN IF NOT EXISTS file_mime text, ADD COLUMN IF NOT EXISTS tags text[],
            ADD COLUMN IF NOT EXISTS updated_at timestamptz DEFAULT NOW()""")
        conn.execute("""INSERT INTO documents(document_id,title,content,raw_metadata,tags)
                     VALUES ('doc','Notes',%s,%s,%s)""", (translated, Jsonb({"original_content": original,
                     "content_translated_for_storage": True, "extra": "irrelevant" * 40000}), ["x" * 5000, "work"]))
        conn.execute("INSERT INTO document_contacts VALUES('doc','alex','author','manual',1.0)")

    def read(**args):
        return handle_get_document({"document_id": "doc", **args})["document"]

    parts = []
    offset = 0
    while offset is not None:
        page = read(offset=offset)
        assert page["offset"] == offset and len(page["content"]) <= 4000
        assert page["total_chars"] == len(original) and page["text_source"] == "original"
        assert page["linked_contacts"][0]["contact_id"] == "alex"
        assert page["tags"] == ["work"] and page["tags_total"] == 2
        parts.append(page["content"])
        offset = page["next_offset"]
    assert "".join(parts) == original
    found = read(find_text="garantía. [*]")
    assert found["match_offset"] == original.index("GARANTÍA")
    assert found["offset"] == found["match_offset"] - 600
    assert found["content"] == original[found["offset"]:]
    assert read(find_text="GARANTÍA", offset=found["match_offset"] + 1)["match_found"] is False
    assert read(find_text=".*")["match_found"] is False
    assert read(find_text="GARANTÍA", offset=10**30)["match_found"] is False
    assert read(offset=10**30)["offset"] == len(original)
    assert read(find_text="\x00")["next_offset"] is None
    assert document_passages.get_document_passage("unknown") is None
    excerpts = document_passages.get_document_recap_excerpts(["missing", "doc"])
    assert [row["content"] for row in excerpts] == [translated[:8001]]
    assert "raw_metadata" not in excerpts[0]

    for metadata, stored, expected, label in [
        ({"raw_extracted_text": " OCR "}, "stored", " OCR ", "original"),
        ({"original_content": ["invalid"], "content_translated_for_storage": True}, "\n translated \t", "translated", "translated"),
        ({"parser_warnings": ["pdfminer_no_text"]}, "File placeholder", "", "stored"),
        ({"text_extracted": False, "content": "legacy"}, "File placeholder", "legacy", "stored"),
        (json.dumps({"content_english_for_embedding": "English"}), None, "English", "translated"),
        ({}, " \n🚀e\u0301\xa0", "🚀e\u0301", "stored"),
    ]:
        with database() as conn:
            conn.execute("UPDATE documents SET raw_metadata=%s, content=%s WHERE document_id='doc'",
                         (Jsonb(metadata), stored))
        page = read()
        assert (page["content"], page["text_source"], page["next_offset"]) == (expected, label, None)
