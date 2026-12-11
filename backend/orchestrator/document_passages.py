"""PostgreSQL projections for agent document passages and recap excerpts."""

from collections.abc import Sequence
from typing import Any

import graph_associations as graph_assoc
from db import get_conn

# Whitespace recognized by Python str.strip()/split(), including Unicode spaces.
_TEXT_SPACE = (
    " \t\n\v\f\r\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
NO_TEXT_WARNINGS = ("pdf_layout_parser_no_text", "pdfminer_no_text", "low_text_density_pdf_and_ocr_unavailable")

# Used inside queries already filtered by document ID. Some older metadata is a
# JSON object encoded as a string. Only text-valued fields are readable passages.
_DOCUMENT_TEXT = """
    CROSS JOIN LATERAL (SELECT CASE
        WHEN jsonb_typeof(d.raw_metadata) = 'string' AND pg_input_is_valid(d.raw_metadata #>> '{}','jsonb')
        THEN (d.raw_metadata #>> '{}')::jsonb ELSE d.raw_metadata END AS meta
    ) decoded
    CROSS JOIN LATERAL (SELECT
        CASE WHEN jsonb_typeof(meta->'original_content') = 'string' THEN nullif(meta->>'original_content','') END AS original,
        CASE WHEN jsonb_typeof(meta->'raw_extracted_text') = 'string' THEN nullif(meta->>'raw_extracted_text','') END AS extracted,
        CASE WHEN jsonb_typeof(meta->'content') = 'string' THEN nullif(meta->>'content','') END AS legacy,
        CASE WHEN jsonb_typeof(meta->'content_english_for_embedding') = 'string' THEN nullif(meta->>'content_english_for_embedding','') END AS english,
        coalesce(meta->'content_translated_for_storage' NOT IN ('false','null','0','""','{}','[]'), false) AS translated
    ) fields
    CROSS JOIN LATERAL (SELECT CASE
        WHEN meta->'text_extracted' = 'false'::jsonb OR
            (extracted IS NULL AND (meta->'parser_warnings') ?| %(warnings)s::text[])
        THEN NULL ELSE nullif(btrim(d.content, %(space)s), '') END AS stored
    ) readable
"""


def get_document_passage(
    document_id: str, *, offset: int = 0, find_text: str | None = None,
) -> dict[str, Any] | None:
    """Read one original-text window and the small metadata projection used by chat."""
    # PostgreSQL text cannot contain NUL. Such a literal can never match.
    impossible_match = find_text is not None and "\x00" in find_text
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            WITH source AS MATERIALIZED (
                SELECT d.document_id, coalesce(original, extracted, stored, legacy, english, '') AS body,
                    CASE WHEN original IS NOT NULL OR extracted IS NOT NULL THEN 'original'
                         WHEN stored IS NOT NULL THEN CASE WHEN translated THEN 'translated' ELSE 'stored' END
                         WHEN legacy IS NULL AND english IS NOT NULL THEN 'translated' ELSE 'stored' END AS text_source
                FROM documents d {_DOCUMENT_TEXT} WHERE d.document_id=%(id)s
            ), located AS MATERIALIZED (
                SELECT document_id, text_source, char_length(body) AS total_chars,
                    CASE WHEN %(needle)s::text IS NOT NULL AND NOT %(impossible)s THEN
                        regexp_instr(body COLLATE pg_catalog."und-x-icu", %(needle)s, %(start)s + 1, 1, 0, 'iq') - 1
                    END AS match_offset
                FROM source
            ), window_start AS (
                SELECT *, greatest(least(%(start)s, total_chars), coalesce(match_offset - 600, 0)) AS page_offset
                FROM located
            )
            SELECT d.document_id, d.created_at, d.updated_at, d.document_date, d.file_size,
                left(btrim(d.title, %(space)s), 401) AS title,
                left(btrim(d.description, %(space)s), 801) AS description,
                left(btrim(d.file_name, %(space)s), 301) AS file_name,
                left(btrim(d.file_mime, %(space)s), 121) AS file_mime,
                CASE WHEN length(prefix.normalized) > 160 OR length(preview.head) < 512
                    THEN left(prefix.normalized, 161)
                    ELSE left(btrim(regexp_replace(preview_text.value, %(spaces)s, ' ', 'g')), 161)
                END AS snippet,
                ARRAY(SELECT tag FROM unnest(d.tags[1:16]) tag WHERE length(tag) <= 600) AS tags,
                coalesce(cardinality(d.tags), 0) AS tags_total,
                links.items AS linked_contacts, links.total AS linked_contacts_total,
                w.text_source, w.total_chars, w.match_offset, w.page_offset AS "offset",
                CASE WHEN %(needle)s::text IS NULL OR w.match_offset >= 0
                     THEN substr(s.body, w.page_offset + 1, 4000) ELSE '' END AS content
            FROM window_start w JOIN source s USING(document_id) JOIN documents d USING(document_id)
            CROSS JOIN LATERAL (SELECT coalesce(nullif(d.description,''), d.content, '') AS value) preview_text
            CROSS JOIN LATERAL (SELECT left(preview_text.value, 512) AS head) preview
            CROSS JOIN LATERAL (SELECT btrim(regexp_replace(preview.head, %(spaces)s, ' ', 'g')) AS normalized) prefix
            CROSS JOIN LATERAL (
                SELECT coalesce(max(total), 0) AS total,
                    coalesce(jsonb_agg(item ORDER BY display_name NULLS LAST, contact_id) FILTER (WHERE length(item::text) <= 1500), '[]'::jsonb) AS items
                FROM (
                    SELECT count(*) OVER () AS total, c.display_name, dc.contact_id,
                        jsonb_build_object('contact_id',dc.contact_id,'display_name',coalesce(nullif(c.display_name,''),dc.contact_id),
                            'role',dc.role,'source',dc.source,'confidence',dc.confidence) AS item
                    FROM {graph_assoc.DOCUMENT_CONTACTS} dc LEFT JOIN contacts c USING(contact_id)
                    WHERE dc.document_id=d.document_id
                    ORDER BY c.display_name NULLS LAST, dc.contact_id LIMIT 16
                ) first_contacts
            ) links
            """,
            {
                "id": document_id,
                # The largest PostgreSQL text value is under one GiB.
                "start": min(offset, 2**30),
                "needle": "" if impossible_match else find_text,
                "impossible": impossible_match,
                "space": _TEXT_SPACE,
                "spaces": "[" + _TEXT_SPACE + "]+",
                "warnings": list(NO_TEXT_WARNINGS),
            },
        )
        row = cur.fetchone()
    if row is None:
        return None
    document = dict(row)
    snippet = document["snippet"]
    document["snippet"] = snippet[:159] + "…" if len(snippet) > 160 else snippet
    document["download_url"] = f"/documents/{document_id}/download"
    match = document.pop("match_offset")
    if find_text is not None:
        document["match_found"] = match is not None and match >= 0
        if document["match_found"]:
            document["match_offset"] = match
    return document


def get_document_recap_excerpts(ids: Sequence[str]) -> list[dict[str, Any]]:
    """Read the stored-language excerpts used for recap synthesis, in search rank order."""
    if not ids:
        return []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT d.document_id, left(d.title, 400) AS title, d.document_date, d.created_at,
                ARRAY(SELECT tag FROM unnest(d.tags[1:16]) tag WHERE length(tag) <= 600) AS tags,
                left(btrim(coalesce(stored, english, legacy, original, d.description, ''), %(space)s), 8001) AS content
            FROM unnest(%(ids)s::text[]) WITH ORDINALITY AS hit(id, rank)
            JOIN documents d ON d.document_id=hit.id {_DOCUMENT_TEXT}
            ORDER BY hit.rank
            """,
            {"ids": list(ids), "space": _TEXT_SPACE, "warnings": list(NO_TEXT_WARNINGS)},
        )
        return [dict(row) for row in cur.fetchall()]
