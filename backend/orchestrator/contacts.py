from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import graph_associations as graph_assoc
import graph_contacts
import graph_task_link_reads as task_links
from birthdays import birthday_parts, birthday_value
from db import get_conn
from embeddings import embed_text
from observability.logger import get_runtime_logger
from schemas import ContactIn, ContactRelationshipIn, ExternalPerson
from search_normalization import normalize_search_text
from tags_manager import _merge_tag_lists, _normalize_strings, _suggest_contact_tags

logger = get_runtime_logger(__name__)

__all__ = [
    "delete_contact",
    "delete_contact_relationship",
    "ensure_contact_for_email",
    "find_related_contacts",
    "find_related_types",
    "get_contact",
    "get_contact_by_email",
    "get_contact_by_external_id",
    "get_contact_relationships",
    # Relationship resolution functions
    "get_relationship_type_mappings",
    "get_self_contact_id",
    "ingest_contact",
    "list_contact_merge_candidates",
    "list_contacts",
    "merge_contacts",
    "normalize_email",
    "resolve_meeting_participants",
    # Smart contact lookup functions
    "search_contacts",
    "search_contacts_by_company",
    "search_contacts_by_email_domain",
    "search_contacts_by_group_hint",
    "sync_external_contact",
    "unlink_external_contact",
    "upsert_contact_relationship",
]

MAX_CONTACT_EMBED_CHARS = 4000
EXTERNAL_CONTACT_PREFIX = "external contact"
MIN_CONTACT_CONFIDENCE = 0.6
MIN_CONTACT_MATCH_SCORE = MIN_CONTACT_CONFIDENCE * 100.0
MIN_VECTOR_CONFIDENCE = MIN_CONTACT_CONFIDENCE


def is_external_placeholder(display_name: str | None) -> bool:
    if not display_name:
        return False
    return display_name.strip().lower().startswith(EXTERNAL_CONTACT_PREFIX)


def _avatar_url(contact_id: str, external_id: str | None) -> str | None:
    if not external_id:
        return None
    encoded = quote(contact_id, safe="")
    return f"/mobile/contacts/{encoded}/avatar"


def _upsert_contact_relationships(cur, contact_id: str, relationships: Sequence[Any], *, proof=()) -> None:
    if not relationships:
        return

    for rel in relationships:
        relationship_id = (
            getattr(rel, "relationship_id", None)
            or getattr(rel, "id", None)
            or f"rel_{contact_id}_{getattr(rel, 'to_contact_id', '')}"
        )
        from_id = getattr(rel, "from_contact_id", contact_id)
        to_id = getattr(rel, "to_contact_id", None)
        relationship_type = getattr(rel, "relationship_type", None) or getattr(rel, "type", None)
        reciprocal_type = getattr(rel, "reciprocal_type", None)

        if not to_id or not relationship_type:
            continue

        if graph_contacts.enabled():
            graph_contacts.write(cur,relationship_id,from_id,to_id,relationship_type,reciprocal_type,proof)
            continue
        cur.execute(
            """
            INSERT INTO contact_relationships (
              relationship_id,
              from_contact_id,
              to_contact_id,
              relationship_type,
              reciprocal_type
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (relationship_id) DO UPDATE
              SET from_contact_id = EXCLUDED.from_contact_id,
                  to_contact_id = EXCLUDED.to_contact_id,
                  relationship_type = EXCLUDED.relationship_type,
                  reciprocal_type = EXCLUDED.reciprocal_type,
                  updated_at = NOW()
            """,
            (
                relationship_id,
                from_id,
                to_id,
                relationship_type,
                reciprocal_type,
            ),
        )


def _generate_contact_embedding(contact: Any) -> list[float]:
    def _get(field: str) -> Any:
        if isinstance(contact, dict):
            return contact.get(field)
        return getattr(contact, field, None)

    segments: list[str] = []

    display_name = _get("display_name")
    if isinstance(display_name, str):
        cleaned = display_name.strip()
        if cleaned:
            segments.append(cleaned)

    aliases = _get("aliases")
    if isinstance(aliases, (list, tuple)):
        formatted = ", ".join(
            str(alias).strip() for alias in aliases if isinstance(alias, str) and alias.strip()
        )
        if formatted:
            segments.append(f"aliases: {formatted}")

    tags = _get("tags")
    if isinstance(tags, (list, tuple)):
        formatted = ", ".join(
            str(tag).strip() for tag in tags if isinstance(tag, str) and tag.strip()
        )
        if formatted:
            segments.append(f"tags: {formatted}")

    comments = _get("comments")
    if isinstance(comments, str):
        cleaned = comments.strip()
        if cleaned:
            segments.append(cleaned)

    if not segments:
        fallback = _get("contact_id") or display_name or "contact"
        segments.append(str(fallback))

    combined = " ".join(segments).strip()
    embed_source = (combined[:MAX_CONTACT_EMBED_CHARS] or "contact").strip()
    return embed_text(embed_source)


def ingest_contact(contact: ContactIn) -> None:
    normalized_tags = _normalize_strings(contact.tags)
    with get_conn() as conn, conn.cursor() as cur:
        # Serialize saves without blocking relationship foreign-key checks.
        existing = _fetch_contact_row(cur, contact.contact_id, for_update=True)
        effective_comments = contact.comments
        if effective_comments is None and existing:
            effective_comments = existing.get("comments")
        effective_external_id = contact.external_id
        if effective_external_id is None and existing:
            effective_external_id = existing.get("external_id")
        birthday, birthday_month, birthday_day = birthday_parts(contact.birthday)
        values = {
            "display_name": contact.display_name,
            "aliases": contact.aliases or [],
            "birthday": birthday,
            "birthday_month": birthday_month,
            "birthday_day": birthday_day,
            "emails": contact.emails or [],
            "phones": contact.phones or [],
            "links": contact.links or [],
            "tags": normalized_tags,
            "comments": effective_comments or "",
            "external_id": effective_external_id,
        }
        previous = dict(existing or {})
        for field in ("aliases", "emails", "phones", "links", "tags"):
            previous[field] = previous.get(field) or []
        # Contact reads expose NULL notes as an empty string.
        previous["comments"] = previous.get("comments") or ""
        changed_fields = {
            field for field, value in values.items() if not existing or value != previous.get(field)
        }
        if not changed_fields:
            _upsert_contact_relationships(cur, contact.contact_id, contact.relationships or [])
            conn.commit()
            return

        embedding = None
        if changed_fields & {"display_name", "aliases", "tags", "comments"}:
            embedding = _generate_contact_embedding({"contact_id": contact.contact_id, **values})
        cur.execute(
            """
            INSERT INTO contacts (
              contact_id,
              display_name,
              aliases,
              birthday,
              birthday_month,
              birthday_day,
              emails,
              phones,
              links,
              tags,
              comments,
              external_id,
              comments_embed
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (contact_id) DO UPDATE
              SET display_name = EXCLUDED.display_name,
                  aliases = EXCLUDED.aliases,
                  birthday = EXCLUDED.birthday,
                  birthday_month = EXCLUDED.birthday_month,
                  birthday_day = EXCLUDED.birthday_day,
                  emails = EXCLUDED.emails,
                  phones = EXCLUDED.phones,
                  links = EXCLUDED.links,
                  tags = EXCLUDED.tags,
                  comments = COALESCE(EXCLUDED.comments, contacts.comments),
                  external_id = COALESCE(EXCLUDED.external_id, contacts.external_id),
                  comments_embed = COALESCE(EXCLUDED.comments_embed, contacts.comments_embed)
            """,
            (
                contact.contact_id,
                contact.display_name,
                contact.aliases or [],
                birthday,
                birthday_month,
                birthday_day,
                contact.emails or [],
                contact.phones or [],
                contact.links or [],
                normalized_tags,
                contact.comments,
                getattr(contact, "external_id", None),
                embedding,
            ),
        )
        _upsert_contact_relationships(
            cur,
            contact.contact_id,
            getattr(contact, "relationships", []) or [],
        )
        conn.commit()
    if changed_fields & {
        "display_name",
        "aliases",
        "emails",
        "phones",
        "links",
        "tags",
        "comments",
    }:
        _enqueue_contact_tag_enrichment(contact.contact_id)


def _enqueue_contact_tag_enrichment(contact_id: str) -> None:
    try:
        import contact_tag_jobs

        contact_tag_jobs.enqueue_contact_tag_enrichment(contact_id)
    except Exception as exc:
        logger.warning(
            "[contacts] Failed to queue tag enrichment for %s: %s",
            contact_id,
            exc,
        )


def generate_and_persist_contact_tags(contact_id: str) -> dict[str, Any]:
    cleaned_contact_id = str(contact_id or "").strip()
    if not cleaned_contact_id:
        raise ValueError("contact_id is required")

    contact = get_contact(cleaned_contact_id)
    if not contact:
        return {
            "contact_id": cleaned_contact_id,
            "updated": False,
            "reason": "contact_not_found",
        }

    raw_tags = list(contact.get("tags") or [])
    existing_tags = _normalize_strings(raw_tags)
    suggested_tags = _suggest_contact_tags(contact, existing_tags)
    merged_tags = _merge_tag_lists(existing_tags, suggested_tags)
    if merged_tags == existing_tags and raw_tags == existing_tags:
        return {
            "contact_id": cleaned_contact_id,
            "updated": False,
            "reason": "no_new_tags",
            "tags": existing_tags,
        }

    embedding_payload = {**contact, "tags": merged_tags}
    embedding = _generate_contact_embedding(embedding_payload)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE contacts
            SET tags = %s,
                comments_embed = %s
            WHERE contact_id = %s
            """,
            (merged_tags, embedding, cleaned_contact_id),
        )
        updated = cur.rowcount > 0
        conn.commit()

    return {
        "contact_id": cleaned_contact_id,
        "updated": updated,
        "tags": merged_tags,
        "suggested_tags": suggested_tags,
    }


def list_contacts(*, include_voice_profile: bool = False, include_relationships: bool = True) -> list[dict[str, Any]]:
    return _load_contacts(
        include_voice_profile=include_voice_profile, include_relationships=include_relationships,
    )


def _load_contacts(
    contact_ids: Sequence[str] | None = None,
    *,
    include_voice_profile: bool = False,
    include_relationships: bool = True,
) -> list[dict[str, Any]]:
    filters = [
        """
        (display_name IS NULL OR LOWER(display_name) NOT LIKE %s)
        """
    ]
    params: list[Any] = [f"{EXTERNAL_CONTACT_PREFIX}%"]

    if contact_ids is not None:
        contact_id_list = list(contact_ids)
        if not contact_id_list:
            return []
        filters.append("contact_id = ANY(%s)")
        params.append(contact_id_list)

    where_clause = " AND ".join(filters)

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(  # type: ignore[arg-type]
            f"""
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE {where_clause}
            ORDER BY display_name
            """,
            tuple(params),
        )
        rows = [dict(row) for row in cur.fetchall()]
        selected_contact_ids = [row["contact_id"] for row in rows]
        relationships_map = (
            _collect_contact_relationships(selected_contact_ids) if include_relationships and selected_contact_ids else {}
        )
        voice_profiles_map = (
            _collect_contact_voice_profiles(selected_contact_ids)
            if include_voice_profile and selected_contact_ids
            else {}
        )
        contacts: list[dict[str, Any]] = []
        for row in rows:
            row = dict(row)
            contact_id = row["contact_id"]
            external_id = row["external_id"]
            contacts.append(
                {
                    "contact_id": contact_id,
                    "display_name": row["display_name"],
                    "aliases": row["aliases"] or [],
                    "birthday": birthday_value(row),
                    "emails": row["emails"] or [],
                    "phones": row["phones"] or [],
                    "links": row["links"] or [],
                    "tags": row["tags"] or [],
                    "comments": row["comments"] or "",
                    "external_id": external_id,
                    "avatar_url": _avatar_url(contact_id, external_id),
                    "relationships": relationships_map.get(contact_id, []),
                }
            )
            if include_voice_profile:
                contacts[-1]["voice_profile"] = voice_profiles_map.get(contact_id)
        return contacts


def get_contact(contact_id: str, *, include_voice_profile: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE contact_id = %s
            """,
            (contact_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        row = dict(row)
        relationships_map = _collect_contact_relationships([contact_id])
        external_id = row["external_id"]
        voice_profiles_map = (
            _collect_contact_voice_profiles([contact_id]) if include_voice_profile else {}
        )
        contact = {
            "contact_id": row["contact_id"],
            "display_name": row["display_name"],
            "aliases": row["aliases"] or [],
            "birthday": birthday_value(row),
            "emails": row["emails"] or [],
            "phones": row["phones"] or [],
            "links": row["links"] or [],
            "tags": row["tags"] or [],
            "comments": row["comments"] or "",
            "external_id": external_id,
            "avatar_url": _avatar_url(contact_id, external_id),
            "relationships": relationships_map.get(contact_id, []),
        }
        if include_voice_profile:
            contact["voice_profile"] = voice_profiles_map.get(contact_id)
        return contact


def get_contact_by_email(email: str) -> dict[str, Any] | None:
    normalized = normalize_email(email)
    if not normalized:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE %s = ANY(emails)
            LIMIT 1
            """,
            (normalized,),
        )
        row = cur.fetchone()
        if not row:
            return None
        row = dict(row)
        contact_id = row["contact_id"]
        relationships_map = _collect_contact_relationships([contact_id])
        external_id = row["external_id"]
        return {
            "contact_id": contact_id,
            "display_name": row["display_name"],
            "aliases": row["aliases"] or [],
            "birthday": birthday_value(row),
            "emails": row["emails"] or [],
            "phones": row["phones"] or [],
            "links": row["links"] or [],
            "tags": row["tags"] or [],
            "comments": row["comments"] or "",
            "external_id": external_id,
            "avatar_url": _avatar_url(contact_id, external_id),
            "relationships": relationships_map.get(contact_id, []),
        }


def get_contact_by_external_id(external_id: str) -> dict[str, Any] | None:
    if not external_id:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id
            FROM contacts
            WHERE external_id = %s
            LIMIT 1
            """,
            (external_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        row = dict(row)
        return get_contact(row["contact_id"])


def _contact_exists(cur, contact_id: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM contacts
        WHERE contact_id = %s
        """,
        (contact_id,),
    )
    return cur.fetchone() is not None


def _fetch_contact_row(cur, contact_id: str, *, for_update: bool = False):
    cur.execute(
        """
        SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
        FROM contacts
        WHERE contact_id = %s
        """
        + (" FOR NO KEY UPDATE" if for_update else ""),
        (contact_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return dict(row)


def _merge_lists(*lists: Iterable[Any] | None) -> list[str]:
    merged: list[str] = []
    for items in lists:
        if not items:
            continue
        for item in items:
            if item is None:
                continue
            text = str(item).strip()
            if not text:
                continue
            if text not in merged:
                merged.append(text)
    return merged


def _merge_emails(*lists: Iterable[str] | None) -> list[str]:
    merged: list[str] = []
    for items in lists:
        if not items:
            continue
        for email in items:
            normalized = normalize_email(email)
            if not normalized:
                continue
            if normalized not in merged:
                merged.append(normalized)
    return merged


def _merge_comments(primary: str | None, duplicate: str | None) -> str | None:
    primary_text = (primary or "").strip()
    duplicate_text = (duplicate or "").strip()
    if not primary_text and not duplicate_text:
        return None
    if not primary_text:
        return duplicate_text
    if not duplicate_text:
        return primary_text
    if primary_text == duplicate_text:
        return primary_text
    return f"{primary_text}\n\n{duplicate_text}"


def _generate_external_contact_id(external_id: str) -> str:
    safe = re.sub(r"[^a-z0-9]+", "-", external_id.lower())
    safe = safe.strip("-") or uuid4().hex[:8]
    return f"contact:external:{safe}"


def _is_default_external_display(name: str | None, external_id: str) -> bool:
    if not name:
        return True
    expected = f"external contact {external_id}".strip()
    return name.strip().lower() == expected


def sync_external_contact(
    record: ExternalPerson, previous: ExternalPerson | None = None
) -> dict[str, Any] | None:
    external_id = str(record.id).strip()
    if not external_id:
        raise ValueError("External contact id is required")

    preferred_name = record.name or (previous.name if previous else None)
    display_name = (preferred_name or f"External Contact {external_id}").strip()

    birthday = getattr(record, "birth_date", None) or getattr(previous, "birth_date", None)
    if isinstance(birthday, str):
        try:
            birthday = date.fromisoformat(birthday.split("T", 1)[0])
        except ValueError:
            birthday = None

    existing_row = None
    contact_id: str | None = None

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id
            FROM contacts
            WHERE external_id = %s
            LIMIT 1
            """,
            (external_id,),
        )
        row = cur.fetchone()
        if row:
            row = dict(row)
            contact_id = str(row["contact_id"])
            existing_row = _fetch_contact_row(cur, contact_id)
        else:
            normalized_display = normalize_search_text(display_name)
            cur.execute(
                """
                SELECT contact_id
                FROM contacts
                WHERE external_id IS NULL
                  AND unaccent(LOWER(display_name)) = %s
                LIMIT 1
                """,
                (normalized_display,),
            )
            match = cur.fetchone()
            if match:
                match = dict(match)
                contact_id = str(match["contact_id"])
                existing_row = _fetch_contact_row(cur, contact_id)

        if not contact_id:
            base_contact_id = _generate_external_contact_id(external_id)
            candidate = base_contact_id
            counter = 1
            while _contact_exists(cur, candidate):
                candidate = f"{base_contact_id}-{counter}"
                counter += 1
            contact_id = candidate

        existing_aliases = (existing_row["aliases"] if existing_row else []) or []
        existing_emails = (existing_row["emails"] if existing_row else []) or []
        existing_phones = (existing_row["phones"] if existing_row else []) or []
        existing_links = (existing_row["links"] if existing_row else []) or []
        existing_tags = (existing_row["tags"] if existing_row else []) or []
        existing_comments = existing_row["comments"] if existing_row else None
        existing_display = existing_row["display_name"] if existing_row else None
        existing_birthday = birthday_value(existing_row) if existing_row else None

    merged_aliases = _merge_lists(existing_aliases)
    merged_emails = _merge_emails(existing_emails)
    merged_phones = _merge_lists(existing_phones)
    merged_links = _merge_lists(existing_links)
    merged_tags = _merge_lists(existing_tags)

    new_display_name = display_name.strip() if display_name else None
    final_display_name = existing_display
    if final_display_name:
        if (
            _is_default_external_display(final_display_name, external_id)
            and new_display_name
            and not _is_default_external_display(new_display_name, external_id)
        ):
            final_display_name = new_display_name
    else:
        final_display_name = new_display_name or f"External Contact {external_id}"

    final_birthday = existing_birthday or birthday

    if not contact_id:
        raise RuntimeError("Failed to resolve contact_id for external sync")

    ingest_contact(
        ContactIn(
            contact_id=contact_id,
            display_name=final_display_name,
            aliases=merged_aliases,
            birthday=final_birthday,
            emails=merged_emails,
            phones=merged_phones,
            links=merged_links,
            tags=merged_tags,
            comments=existing_comments,
            external_id=external_id,
        )
    )

    return get_contact(contact_id)


def unlink_external_contact(external_id: str) -> bool:
    if not external_id:
        return False
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE contacts
            SET external_id = NULL,
                tags = (
                    SELECT array_agg(DISTINCT val)
                    FROM unnest(coalesce(tags, ARRAY[]::TEXT[]) || ARRAY['external-unlinked']) AS val
                )
            WHERE external_id = %s
            """,
            (external_id,),
        )
        updated = cur.rowcount > 0
        conn.commit()
        return updated


def merge_contacts(primary_contact_id: str, duplicate_contact_id: str) -> dict[str, Any] | None:
    if primary_contact_id == duplicate_contact_id:
        raise ValueError("Cannot merge a contact with itself")

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE contact_id = ANY(%s)
            """,
            ([primary_contact_id, duplicate_contact_id],),
        )
        rows = [dict(row) for row in cur.fetchall()]
        if len(rows) < 2:
            raise LookupError("One or both contacts were not found for merge")

        rows = [dict(row) for row in rows]
        row_map = {row["contact_id"]: row for row in rows}
        primary = row_map.get(primary_contact_id)
        duplicate = row_map.get(duplicate_contact_id)
        if not primary or not duplicate:
            raise LookupError("One or both contacts were not found for merge")

        merged_aliases = _merge_lists(primary["aliases"], duplicate["aliases"])
        merged_emails = _merge_emails(primary["emails"], duplicate["emails"])
        merged_phones = _merge_lists(primary["phones"], duplicate["phones"])
        merged_links = _merge_lists(primary["links"], duplicate["links"])
        merged_tags = _merge_lists(primary["tags"], duplicate["tags"])
        merged_comments = _merge_comments(primary.get("comments"), duplicate.get("comments"))

        final_display_name = primary["display_name"] or duplicate["display_name"]
        final_birthday = birthday_value(primary) or birthday_value(duplicate)
        final_external_id = primary["external_id"] or duplicate["external_id"]
        merged_embedding = _generate_contact_embedding(
            {
                "contact_id": primary_contact_id,
                "display_name": final_display_name,
                "aliases": merged_aliases,
                "tags": merged_tags,
                "comments": merged_comments,
            }
        )

        if final_external_id and duplicate["external_id"] == final_external_id:
            cur.execute(
                """
                UPDATE contacts
                SET external_id = NULL
                WHERE contact_id = %s
                """,
                (duplicate_contact_id,),
            )

        cur.execute(
            """
            UPDATE contacts
            SET display_name = %s,
                aliases = %s,
                birthday = %s,
                birthday_month = %s,
                birthday_day = %s,
                emails = %s,
                phones = %s,
                links = %s,
                tags = %s,
                comments = %s,
                external_id = %s,
                comments_embed = %s
            WHERE contact_id = %s
            """,
            (
                final_display_name,
                merged_aliases,
                *birthday_parts(final_birthday),
                merged_emails,
                merged_phones,
                merged_links,
                merged_tags,
                merged_comments,
                final_external_id,
                merged_embedding,
                primary_contact_id,
            ),
        )

        # Update relationships
        if graph_contacts.enabled():
            graph_contacts.merge_visible(cur,primary_contact_id,duplicate_contact_id)
        else:
            cur.execute(
                """
                UPDATE contact_relationships
                SET from_contact_id = %s
                WHERE from_contact_id = %s
                """,
                (primary_contact_id, duplicate_contact_id),
            )
            cur.execute(
                """
                UPDATE contact_relationships
                SET to_contact_id = %s
                WHERE to_contact_id = %s
                """,
                (primary_contact_id, duplicate_contact_id),
            )

        # Update todo linkages
        cur.execute(
            f"""
            SELECT todo_id
            FROM {task_links.CONTACTS}
            WHERE contact_id = %s
            """,
            (duplicate_contact_id,),
        )
        todo_rows = [dict(row) for row in cur.fetchall()]
        for todo_row in todo_rows:
            todo_id = todo_row["todo_id"]
            if task_links.GRAPH:
                import graph_tasks
                graph_tasks.change_link(cur,todo_id,"TASK_CONTACT",primary_contact_id,True)
                graph_tasks.change_link(cur,todo_id,"TASK_CONTACT",duplicate_contact_id,False)
                continue
            cur.execute(
                """
                INSERT INTO todo_contacts (todo_id, contact_id)
                VALUES (%s, %s)
                ON CONFLICT DO NOTHING
                """,
                (todo_id, primary_contact_id),
            )
        if todo_rows and not task_links.GRAPH:
            cur.execute(
                """
                DELETE FROM todo_contacts
                WHERE contact_id = %s
                """,
                (duplicate_contact_id,),
            )

        # Update event linkages
        cur.execute(
            f"""
            SELECT event_id
            FROM {graph_assoc.EVENT_CONTACTS}
            WHERE contact_id = %s
            """,
            (duplicate_contact_id,),
        )
        event_rows = [dict(row) for row in cur.fetchall()]
        for event_row in event_rows:
            event_id = event_row["event_id"]
            if graph_assoc.ENABLED:
                graph_assoc.change(cur,"EVENT_CONTACT",event_id,primary_contact_id)
                graph_assoc.change(cur,"EVENT_CONTACT",event_id,duplicate_contact_id,False)
                continue
            cur.execute(
                """
                INSERT INTO event_contacts (event_id, contact_id)
                VALUES (%s, %s)
                ON CONFLICT DO NOTHING
                """,
                (event_id, primary_contact_id),
            )
        if event_rows and not graph_assoc.ENABLED:
            cur.execute(
                """
                DELETE FROM event_contacts
                WHERE contact_id = %s
                """,
                (duplicate_contact_id,),
            )

        import knowledge

        knowledge.relink_contacts(cur, primary_contact_id, duplicate_contact_id)

        if graph_contacts.enabled():
            cur.execute("SELECT graph_record_contact_merge(%s,%s)", (duplicate_contact_id,primary_contact_id))
        cur.execute(
            """
            DELETE FROM contacts
            WHERE contact_id = %s
            """,
            (duplicate_contact_id,),
        )

        conn.commit()

    return get_contact(primary_contact_id)


def list_contact_merge_candidates() -> dict[str, Any]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id, display_name, aliases, emails, phones, links, tags, external_id
            FROM contacts
            ORDER BY display_name
            """
        )
        rows = [dict(row) for row in cur.fetchall()]
        rows = [row for row in rows if not is_external_placeholder(row.get("display_name"))]

    def _serialize(row) -> dict[str, Any]:
        return {
            "contact_id": row["contact_id"],
            "display_name": row["display_name"],
            "aliases": row["aliases"] or [],
            "emails": row["emails"] or [],
            "phones": row["phones"] or [],
            "links": row["links"] or [],
            "tags": row["tags"] or [],
            "external_id": row["external_id"],
        }

    external_contacts: list[dict[str, Any]] = []
    unlinked_contacts: list[dict[str, Any]] = []
    for row in rows:
        serialized = _serialize(row)
        if row["external_id"]:
            external_contacts.append(serialized)
        else:
            unlinked_contacts.append(serialized)

    from rapidfuzz import fuzz

    suggestions: list[dict[str, Any]] = []
    all_contacts = [*unlinked_contacts, *external_contacts]
    seen_pairs: set[tuple[str, str]] = set()
    for idx, contact in enumerate(all_contacts):
        source_candidates = [contact.get("display_name") or "", *contact.get("aliases", [])]
        source_candidates = [name for name in source_candidates if name]
        if not source_candidates:
            continue

        for target in all_contacts[idx + 1 :]:
            pair_key = tuple(sorted([contact["contact_id"], target["contact_id"]]))
            if pair_key in seen_pairs:
                continue

            target_names = [target.get("display_name") or "", *target.get("aliases", [])]
            best_score = -1
            best_match_name: str | None = None
            for candidate_name in source_candidates:
                for target_name in target_names:
                    if not target_name:
                        continue
                    score = fuzz.token_sort_ratio(
                        normalize_search_text(candidate_name),
                        normalize_search_text(target_name),
                    )
                    if score > best_score:
                        best_score = score
                        best_match_name = target_name

            if best_score >= 85:
                seen_pairs.add(pair_key)
                suggestions.append(
                    {
                        "contact_a_id": contact["contact_id"],
                        "contact_a_display_name": contact.get("display_name"),
                        "contact_b_id": target["contact_id"],
                        "contact_b_display_name": target.get("display_name"),
                        "score": best_score,
                        "matched_on": best_match_name,
                    }
                )

    suggestions.sort(key=lambda suggestion: suggestion["score"], reverse=True)
    suggestions = suggestions[:20]

    return {
        "external_contacts": external_contacts,
        "unlinked_contacts": unlinked_contacts,
        "suggestions": suggestions,
    }


def normalize_email(email: str) -> str | None:
    if not email:
        return None
    cleaned = email.strip().lower()
    return cleaned or None


def _display_name_from_email(email: str) -> str:
    local_part = email.split("@", 1)[0] if "@" in email else email
    pieces = [piece for piece in re.split(r"[._+]+", local_part) if piece]
    if not pieces:
        return email
    return " ".join(piece.capitalize() for piece in pieces)


def _generate_contact_id(email: str) -> str:
    safe = re.sub(r"[^a-z0-9]+", "-", email)
    safe = safe.strip("-") or uuid4().hex[:8]
    return f"contact:{safe}"


def _clean_participant_display_name(display_name: str | None) -> str | None:
    cleaned = " ".join(str(display_name or "").split()).strip()
    if not cleaned:
        return None
    if normalize_search_text(cleaned) in {"me", "myself", "you"}:
        return None
    return cleaned


def _find_unique_contact_by_name(display_name: str | None) -> dict[str, Any] | None:
    cleaned = _clean_participant_display_name(display_name)
    normalized_lower_name = normalize_search_text(cleaned or "")
    if not normalized_lower_name:
        return None

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE unaccent(LOWER(COALESCE(display_name, ''))) = %s
               OR EXISTS (
                    SELECT 1
                    FROM unnest(COALESCE(aliases, ARRAY[]::TEXT[])) AS alias
                    WHERE unaccent(LOWER(alias)) = %s
               )
            ORDER BY contact_id
            LIMIT 2
            """,
            (normalized_lower_name, normalized_lower_name),
        )
        rows = [dict(row) for row in cur.fetchall()]
    if len(rows) != 1:
        return None
    return rows[0]


def _merge_participant_email_into_contact(
    contact: dict[str, Any],
    *,
    email: str,
    display_name: str | None,
) -> None:
    normalized = normalize_email(email)
    if not normalized:
        return

    existing_display = str(contact.get("display_name") or "").strip()
    cleaned_display = _clean_participant_display_name(display_name)
    default_display = _display_name_from_email(normalized)
    final_display = existing_display or cleaned_display or default_display
    if cleaned_display and (not existing_display or existing_display == default_display):
        final_display = cleaned_display

    ingest_contact(
        ContactIn(
            contact_id=contact["contact_id"],
            display_name=final_display,
            aliases=contact.get("aliases") or [],
            birthday=contact.get("birthday"),
            emails=_merge_emails(contact.get("emails") or [], [normalized]),
            phones=contact.get("phones") or [],
            links=contact.get("links") or [],
            tags=_merge_lists(contact.get("tags") or [], ["meeting-attendee"]),
            comments=contact.get("comments"),
            external_id=contact.get("external_id"),
        )
    )


def ensure_contact_for_email(
    email: str,
    *,
    display_name: str | None = None,
) -> tuple[str | None, bool]:
    normalized = normalize_email(email)
    if not normalized:
        return None, False
    existing = get_contact_by_email(normalized)
    if existing:
        _merge_participant_email_into_contact(
            existing,
            email=normalized,
            display_name=display_name,
        )
        return existing["contact_id"], False

    name_match = _find_unique_contact_by_name(display_name)
    if name_match:
        _merge_participant_email_into_contact(
            name_match,
            email=normalized,
            display_name=display_name,
        )
        return name_match["contact_id"], False

    base_contact_id = _generate_contact_id(normalized)
    contact_id = base_contact_id
    counter = 1
    with get_conn() as conn, conn.cursor() as cur:
        while _contact_exists(cur, contact_id):
            contact_id = f"{base_contact_id}-{counter}"
            counter += 1

    contact = ContactIn(
        contact_id=contact_id,
        display_name=_clean_participant_display_name(display_name)
        or _display_name_from_email(normalized),
        emails=[normalized],
        aliases=[],
        tags=["autocreated", "meeting-attendee"],
    )
    ingest_contact(contact)
    return contact_id, True


def _string_list(values: Iterable[Any] | None) -> list[str]:
    cleaned: list[str] = []
    for value in values or []:
        if value is None:
            continue
        text = str(value).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _participant_candidate_email(candidate: Any) -> str | None:
    if isinstance(candidate, dict):
        return normalize_email(str(candidate.get("email") or ""))
    return normalize_email(str(getattr(candidate, "email", "") or ""))


def _participant_candidate_name(candidate: Any) -> str | None:
    value = (
        candidate.get("name") if isinstance(candidate, dict) else getattr(candidate, "name", None)
    )
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _participant_result_from_contact(
    contact: dict[str, Any],
    *,
    fallback_email: str,
    fallback_name: str | None,
    is_current_user: bool,
) -> dict[str, Any]:
    emails = _merge_emails(contact.get("emails") or [], [fallback_email])
    aliases = _string_list(contact.get("aliases") or [])
    display_name = str(contact.get("display_name") or "").strip()
    return {
        "contact_id": str(contact.get("contact_id") or "").strip() or None,
        "name": (display_name or fallback_name or _display_name_from_email(fallback_email)),
        "aliases": aliases,
        "emails": emails or [fallback_email],
        "is_current_user": is_current_user,
    }


def resolve_meeting_participants(
    participants: Sequence[Any],
    *,
    current_user_email: str | None = None,
    authenticated_user_email: str | None = None,
) -> list[dict[str, Any]]:
    current_user_emails = _merge_emails([current_user_email], [authenticated_user_email])
    for email in list(current_user_emails):
        contact = get_contact_by_email(email)
        if contact:
            current_user_emails = _merge_emails(current_user_emails, contact.get("emails") or [])

    results: list[dict[str, Any]] = []
    result_index_by_key: dict[str, int] = {}

    for candidate in participants:
        email = _participant_candidate_email(candidate)
        if not email:
            continue
        name = _participant_candidate_name(candidate)
        contact = get_contact_by_email(email)

        if contact:
            contact_id = str(contact.get("contact_id") or "").strip()
            key = f"contact:{contact_id}" if contact_id else f"email:{email}"
            is_current_user = bool(
                set(_merge_emails(contact.get("emails") or [], [email])) & set(current_user_emails)
            )
            item = _participant_result_from_contact(
                contact,
                fallback_email=email,
                fallback_name=name,
                is_current_user=is_current_user,
            )
        else:
            key = f"email:{email}"
            item = {
                "contact_id": None,
                "name": name or _display_name_from_email(email),
                "aliases": [],
                "emails": [email],
                "is_current_user": email in current_user_emails,
            }

        existing_index = result_index_by_key.get(key)
        if existing_index is None:
            result_index_by_key[key] = len(results)
            results.append(item)
            continue

        existing = results[existing_index]
        existing["emails"] = _merge_emails(existing.get("emails") or [], item.get("emails") or [])
        existing["aliases"] = _string_list(
            [*(existing.get("aliases") or []), *(item.get("aliases") or [])]
        )
        existing["is_current_user"] = bool(
            existing.get("is_current_user") or item.get("is_current_user")
        )
        if not existing.get("name") and item.get("name"):
            existing["name"] = item["name"]

    return results


def delete_contact(contact_id: str) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM contacts
            WHERE contact_id = %s
            """,
            (contact_id,),
        )
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted


def upsert_contact_relationship(rel: ContactRelationshipIn) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        if graph_contacts.enabled():
            graph_contacts.write(cur,rel.relationship_id,rel.from_contact_id,rel.to_contact_id,rel.relationship_type,rel.reciprocal_type)
            conn.commit()
            return
        cur.execute(
            """
            INSERT INTO contact_relationships (
              relationship_id,
              from_contact_id,
              to_contact_id,
              relationship_type,
              reciprocal_type
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (relationship_id) DO UPDATE
              SET from_contact_id = EXCLUDED.from_contact_id,
                  to_contact_id = EXCLUDED.to_contact_id,
                  relationship_type = EXCLUDED.relationship_type,
                  reciprocal_type = EXCLUDED.reciprocal_type,
                  updated_at = NOW()
            """,
            (
                rel.relationship_id,
                rel.from_contact_id,
                rel.to_contact_id,
                rel.relationship_type,
                rel.reciprocal_type,
            ),
        )
        conn.commit()


def delete_contact_relationship(relationship_id: str, contact_id: str) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        if graph_contacts.enabled():
            result=graph_contacts.remove(cur,relationship_id,contact_id)
            conn.commit()
            return result
        cur.execute(
            """
            DELETE FROM contact_relationships
            WHERE relationship_id = %s
              AND (from_contact_id = %s OR to_contact_id = %s)
            """,
            (relationship_id, contact_id, contact_id),
        )
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted


def find_self_contact(email: str) -> dict[str, Any] | None:
    """
    Find the user's own contact record by email.

    Used by the LLM prompt builder to get context about the user.

    Args:
        email: The user's email address

    Returns:
        Contact dict if found, None otherwise
    """
    return get_contact_by_email(email)


def get_self_contact_id(email: str) -> str | None:
    """Return the current user's self-contact ID resolved by email."""
    contact = find_self_contact(email)
    if not contact:
        return None
    contact_id = str(contact.get("contact_id") or "").strip()
    if not contact_id:
        return None
    return contact_id


def resolve_query(query: str) -> dict[str, Any]:
    """
    Extract structured entities from a natural-language query.

    Attempts to find contacts, places, and time ranges mentioned in the query.

    Args:
        query: The natural-language query to parse

    Returns:
        Dict with 'contacts', 'places', and 'time_range' keys
    """
    # Simple implementation: search for contacts by name matching
    contacts_found: list[dict[str, Any]] = []
    places_found: list[dict[str, Any]] = []

    # Get all contacts and do fuzzy matching
    all_contacts = list_contacts()
    query_norm = normalize_search_text(query)

    for contact in all_contacts:
        display_name = normalize_search_text(contact.get("display_name") or "")
        aliases = [normalize_search_text(a) for a in (contact.get("aliases") or [])]
        comments = normalize_search_text(contact.get("comments") or "")

        # Check if any name appears in the query
        if (
            (display_name and display_name in query_norm)
            or any(alias in query_norm for alias in aliases)
            or (comments and query_norm in comments)
        ):
            contacts_found.append(contact)

    return {
        "contacts": contacts_found,
        "places": places_found,
        "time_range": None,
    }


def search_contacts(
    query: str,
    *,
    search_by: str = "any",
    fuzzy_threshold: int = 75,
    limit: int | None = 10,
    user_email: str | None = None,
) -> list[dict[str, Any]]:
    """
    Smart contact search with fuzzy matching and multiple search modes.

    Handles:
    - Partial names, nicknames, aliases
    - Case-insensitive matching
    - Fuzzy matching for typos and variations
    - Email and phone lookups

    Args:
        query: Search string (name, email, phone, or any)
        search_by: "name", "email", "phone", or "any" (default)
        fuzzy_threshold: Minimum fuzzy match score (0-100, default 75)
        limit: Maximum results to return. Use None to return all matches.

    Returns:
        List of matching contacts with match_score and match_reason
    """
    from rapidfuzz import fuzz

    query_lower = normalize_search_text(query)
    if not query_lower:
        return []

    search_mode = search_by if search_by in {"name", "email", "phone", "any"} else "any"
    email_intent = _is_email_intent_query(query_lower)
    parsed_limit: int | None
    if limit is None:
        parsed_limit = None
    else:
        try:
            parsed_limit = max(1, int(limit))
        except (TypeError, ValueError):
            parsed_limit = 10

    candidate_multiplier = 20
    candidate_limit = (
        500 if parsed_limit is None else min(max(parsed_limit * candidate_multiplier, 100), 500)
    )
    query_digits = "".join(c for c in query_lower if c.isdigit())

    candidate_ids: list[str] = []
    seen_ids: set[str] = set()

    def _append_candidates(ids: Iterable[str]) -> None:
        for contact_id in ids:
            if contact_id in seen_ids:
                continue
            seen_ids.add(contact_id)
            candidate_ids.append(contact_id)

    _append_candidates(
        _lexical_candidate_contact_ids(
            query_lower,
            search_by=search_mode,
            query_digits=query_digits,
            email_intent=email_intent,
            limit=candidate_limit,
        )
    )
    vector_scores: dict[str, float] = {}
    if search_mode in {"name", "any"}:
        vector_scores = _vector_candidate_contact_scores(query_lower, limit=candidate_limit)
        _append_candidates(vector_scores.keys())

    used_prefilter = bool(candidate_ids)
    if parsed_limit is None:
        used_prefilter = False
        all_contacts = list_contacts()
    else:
        all_contacts = _load_contacts(candidate_ids) if candidate_ids else list_contacts()
    minimum_match_score = max(float(fuzzy_threshold), MIN_CONTACT_MATCH_SCORE)

    matches = _score_contacts(
        all_contacts,
        query_lower=query_lower,
        query_digits=query_digits,
        search_mode=search_mode,
        email_intent=email_intent,
        vector_scores=vector_scores,
        fuzzy_threshold=int(minimum_match_score),
        token_sort_ratio=fuzz.token_sort_ratio,
    )

    # Fallback to full fuzzy scan only when candidate pre-filtering missed everything.
    if not matches and used_prefilter:
        matches = _score_contacts(
            list_contacts(),
            query_lower=query_lower,
            query_digits=query_digits,
            search_mode=search_mode,
            email_intent=email_intent,
            vector_scores=vector_scores,
            fuzzy_threshold=int(minimum_match_score),
            token_sort_ratio=fuzz.token_sort_ratio,
        )

    # Sort by score descending, then by display_name
    matches.sort(key=lambda x: (-x[1], x[0].get("display_name", "")))

    # Return top matches with score and reason
    results = []
    selected_matches = matches if parsed_limit is None else matches[:parsed_limit]
    for contact, score, reason in selected_matches:
        result = dict(contact)
        result["match_score"] = score
        result["match_reason"] = reason
        results.append(result)

    if user_email and search_mode == "any":
        import knowledge

        matches_by_id = {r["contact_id"]: r for r in results}
        for ident in knowledge.contact_matches(user_email, query):
            if ident not in matches_by_id:
                contact = get_contact(ident)
                if contact:
                    matches_by_id[ident] = {
                        **contact,
                        "match_score": 85,
                        "match_reason": "Relevant linked knowledge",
                    }
        results = list(matches_by_id.values())
        results.sort(key=lambda r: -r["match_score"])
        results = results if parsed_limit is None else results[:parsed_limit]
    return results


def _score_contacts(
    contacts: Sequence[dict[str, Any]],
    *,
    query_lower: str,
    query_digits: str,
    search_mode: str,
    email_intent: bool,
    vector_scores: dict[str, float],
    fuzzy_threshold: int,
    token_sort_ratio,
) -> list[tuple[dict[str, Any], float, str]]:
    matches: list[tuple[dict[str, Any], float, str]] = []

    for contact in contacts:
        contact_id = str(contact.get("contact_id") or "")
        best_score = 0.0
        match_reason = ""

        allow_email_match = search_mode == "email" or (search_mode == "any" and email_intent)
        if allow_email_match:
            emails = contact.get("emails") or []
            for email in emails:
                email_lower = email.lower()
                if query_lower in email_lower:
                    score = 100 if query_lower == email_lower else 90
                    if score > best_score:
                        best_score = score
                        match_reason = f"email match: {email}"

        if search_mode in {"phone", "any"} and query_digits:
            phones = contact.get("phones") or []
            for phone in phones:
                phone_digits = "".join(c for c in phone if c.isdigit())
                if query_digits in phone_digits:
                    score = 100 if query_digits == phone_digits else 85
                    if score > best_score:
                        best_score = score
                        match_reason = f"phone match: {phone}"

        if search_mode in {"name", "any"}:
            display_name = normalize_search_text(contact.get("display_name") or "")
            aliases = [normalize_search_text(a) for a in (contact.get("aliases") or [])]
            all_names = [display_name, *aliases]

            for name in all_names:
                if not name:
                    continue

                if query_lower == name:
                    if best_score < 100:
                        best_score = 100
                        match_reason = f"exact name match: {name}"
                    continue

                if query_lower in name:
                    score = 95
                    if score > best_score:
                        best_score = score
                        match_reason = f"name contains: {name}"
                    continue

                if name in query_lower and " " in query_lower:
                    name_len = len(name)
                    name_pos = query_lower.find(name)

                    at_start = name_pos == 0
                    at_end = name_pos + name_len == len(query_lower)
                    preceded_by_space = name_pos > 0 and query_lower[name_pos - 1] == " "
                    followed_by_space = (
                        name_pos + name_len < len(query_lower)
                        and query_lower[name_pos + name_len] == " "
                    )
                    is_complete_word = (
                        (at_start and followed_by_space)
                        or (at_end and preceded_by_space)
                        or (preceded_by_space and followed_by_space)
                    )
                    if is_complete_word:
                        score = 90
                        if score > best_score:
                            best_score = score
                            match_reason = f"query contains name: {name}"
                        continue

                query_parts = [part for part in query_lower.split() if part]
                name_parts = [part for part in name.split() if part]
                if len(query_parts) >= 2 and all(part in name_parts for part in query_parts):
                    score = 94
                    if score > best_score:
                        best_score = score
                        match_reason = f"all query name parts match: {name}"
                    continue

                if aliases and len(query_parts) >= 2:
                    for alias in aliases:
                        alias_tokens = [part for part in alias.split() if part]
                        if not alias_tokens:
                            continue
                        if all(part in query_parts for part in alias_tokens):
                            remaining_parts = [
                                part for part in query_parts if part not in alias_tokens
                            ]
                            if remaining_parts and all(
                                part in name_parts for part in remaining_parts
                            ):
                                score = 97
                                if score > best_score:
                                    best_score = score
                                    match_reason = (
                                        f"alias+name parts match: {alias} + {display_name}"
                                    )
                                break

                for qpart in query_lower.split():
                    for npart in name.split():
                        if qpart == npart:
                            score = 88
                            if score > best_score:
                                best_score = score
                                match_reason = f"name part match: {npart}"

                fuzzy_score = token_sort_ratio(query_lower, name)
                if fuzzy_score >= fuzzy_threshold and fuzzy_score > best_score:
                    best_score = float(fuzzy_score)
                    match_reason = f"fuzzy match ({fuzzy_score}%): {name}"

        if search_mode in {"name", "any"} and contact_id:
            similarity = vector_scores.get(contact_id)
            if similarity is not None and similarity >= MIN_VECTOR_CONFIDENCE:
                # Keep vector confidence semantics direct: similarity 0.0-1.0 -> score 0-100.
                vector_score = similarity * 100.0
                if vector_score > best_score:
                    best_score = vector_score
                    match_reason = f"vector match ({similarity:.3f})"

        if search_mode == "any":
            comments = normalize_search_text(contact.get("comments") or "")
            if comments and query_lower in comments:
                # Prioritize contextual role/company metadata in comments.
                score = 92
                if score > best_score:
                    best_score = score
                    match_reason = "comment match"

        if best_score >= fuzzy_threshold:
            matches.append((contact, best_score, match_reason))

    return matches


def _vector_candidate_contact_ids(query: str, *, limit: int) -> list[str]:
    return list(_vector_candidate_contact_scores(query, limit=limit).keys())


def _vector_candidate_contact_scores(query: str, *, limit: int) -> dict[str, float]:
    if not query:
        return {}

    try:
        query_vector = embed_text(query)
    except Exception:
        return {}

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT contact_id, 1 - (comments_embed <=> %s::vector) AS vscore
            FROM contacts
            WHERE comments_embed IS NOT NULL
              AND (display_name IS NULL OR LOWER(display_name) NOT LIKE %s)
            ORDER BY comments_embed <=> %s::vector
            LIMIT %s
            """,
            (
                query_vector,
                f"{EXTERNAL_CONTACT_PREFIX}%",
                query_vector,
                limit,
            ),
        )
        scores: dict[str, float] = {}
        for raw_row in cur.fetchall():
            row_dict: dict[str, Any] = dict(raw_row)
            raw_score = float(row_dict.get("vscore") or 0.0)
            similarity = max(0.0, min(1.0, raw_score))
            if similarity < MIN_VECTOR_CONFIDENCE:
                continue
            contact_id = str(row_dict.get("contact_id") or "").strip()
            if not contact_id:
                continue
            scores[contact_id] = similarity
        return scores


def _is_email_intent_query(query_lower: str) -> bool:
    if "@" in query_lower:
        return True
    return bool(re.search(r"\bemail\b", query_lower))


def search_contacts_by_email_domain(
    domain: str, *, limit: int | None = 200
) -> list[dict[str, Any]]:
    """Find contacts with at least one email at the provided domain."""
    cleaned = normalize_search_text(domain)
    if not cleaned:
        return []

    if cleaned.startswith("@"):
        cleaned = cleaned[1:]

    if "." not in cleaned:
        return []

    query_value = f"%@{cleaned}"
    with get_conn() as conn, conn.cursor() as cur:
        base_query = """
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE (display_name IS NULL OR LOWER(display_name) NOT LIKE %s)
              AND EXISTS (
                SELECT 1
                FROM unnest(emails) AS email
                WHERE LOWER(email) LIKE %s
              )
            ORDER BY display_name ASC
            """
        params: tuple[Any, ...]
        if limit is None:
            params = (f"{EXTERNAL_CONTACT_PREFIX}%", query_value)
            cur.execute(base_query, params)
        else:
            params = (f"{EXTERNAL_CONTACT_PREFIX}%", query_value, limit)
            cur.execute(base_query + "\n            LIMIT %s", params)
        rows_dict: list[dict[str, Any]] = [dict(row) for row in cur.fetchall()]

    return [
        {
            "contact_id": row["contact_id"],
            "display_name": row["display_name"],
            "aliases": row["aliases"] or [],
            "birthday": birthday_value(row),
            "emails": row["emails"] or [],
            "phones": row["phones"] or [],
            "links": row["links"] or [],
            "tags": row["tags"] or [],
            "comments": row["comments"],
            "external_id": row["external_id"],
        }
        for row in rows_dict
    ]


def search_contacts_by_company(company: str, *, limit: int | None = 200) -> list[dict[str, Any]]:
    """
    Find contacts likely associated with a company using comments/tags/email heuristics.

    This is intentionally lexical and deterministic to avoid over-selecting contacts.
    """
    company_query = normalize_search_text(company)
    if not company_query:
        return []

    domain_matches = search_contacts_by_email_domain(company_query, limit=limit)
    if domain_matches:
        return domain_matches

    query_like = f"%{company_query}%"
    with get_conn() as conn, conn.cursor() as cur:
        base_query = """
            SELECT contact_id, display_name, aliases, birthday, birthday_month, birthday_day, emails, phones, links, tags, comments, external_id
            FROM contacts
            WHERE (display_name IS NULL OR LOWER(display_name) NOT LIKE %s)
              AND (
                unaccent(LOWER(COALESCE(comments, ''))) LIKE %s
                OR EXISTS (
                  SELECT 1
                  FROM unnest(tags) AS tag
                  WHERE unaccent(LOWER(tag)) LIKE %s
                )
                OR EXISTS (
                  SELECT 1
                  FROM unnest(emails) AS email
                  WHERE LOWER(email) LIKE %s
                )
              )
            ORDER BY display_name ASC
            """
        if limit is None:
            cur.execute(
                base_query,
                (
                    f"{EXTERNAL_CONTACT_PREFIX}%",
                    query_like,
                    query_like,
                    f"%@{company_query}%",
                ),
            )
        else:
            cur.execute(
                base_query + "\n            LIMIT %s",
                (
                    f"{EXTERNAL_CONTACT_PREFIX}%",
                    query_like,
                    query_like,
                    f"%@{company_query}%",
                    limit,
                ),
            )
        rows_dict: list[dict[str, Any]] = [dict(row) for row in cur.fetchall()]

    return [
        {
            "contact_id": row["contact_id"],
            "display_name": row["display_name"],
            "aliases": row["aliases"] or [],
            "birthday": birthday_value(row),
            "emails": row["emails"] or [],
            "phones": row["phones"] or [],
            "links": row["links"] or [],
            "tags": row["tags"] or [],
            "comments": row["comments"],
            "external_id": row["external_id"],
        }
        for row in rows_dict
    ]


def search_contacts_by_group_hint(
    group_hint: str, *, limit: int | None = 120
) -> list[dict[str, Any]]:
    """
    Find contacts associated with a free-form group hint.

    Combines contact profile lexical matches (name/aliases/tags/comments)
    with event co-occurrence evidence where event title/summary/tags mention the hint.
    """
    hint = normalize_search_text(group_hint)
    if not hint:
        return []

    query_like = f"%{hint}%"
    with get_conn() as conn, conn.cursor() as cur:
        base_query = f"""
            WITH event_scores AS (
              SELECT ec.contact_id, COUNT(*)::int AS event_hits
              FROM {graph_assoc.EVENT_CONTACTS} ec
              JOIN events e ON e.id = ec.event_id
              WHERE (
                unaccent(LOWER(COALESCE(e.title, ''))) LIKE %s
                OR unaccent(LOWER(COALESCE(e.summary, ''))) LIKE %s
                OR EXISTS (
                  SELECT 1
                  FROM unnest(e.tags) AS tag
                  WHERE unaccent(LOWER(tag)) LIKE %s
                )
              )
              GROUP BY ec.contact_id
            )
            SELECT
              c.contact_id,
              c.display_name,
              c.aliases,
              c.birthday, c.birthday_month, c.birthday_day,
              c.emails,
              c.phones,
              c.links,
              c.tags,
              c.comments,
              c.external_id,
              (
                CASE WHEN unaccent(LOWER(COALESCE(c.display_name, ''))) LIKE %s THEN 3 ELSE 0 END
                + CASE WHEN EXISTS (
                    SELECT 1 FROM unnest(c.aliases) AS alias
                    WHERE unaccent(LOWER(alias)) LIKE %s
                  ) THEN 2 ELSE 0 END
                + CASE WHEN EXISTS (
                    SELECT 1 FROM unnest(c.tags) AS tag
                    WHERE unaccent(LOWER(tag)) LIKE %s
                  ) THEN 2 ELSE 0 END
                + CASE WHEN unaccent(LOWER(COALESCE(c.comments, ''))) LIKE %s THEN 1 ELSE 0 END
                + COALESCE(es.event_hits, 0)
              ) AS score
            FROM contacts c
            LEFT JOIN event_scores es ON es.contact_id = c.contact_id
            WHERE (c.display_name IS NULL OR LOWER(c.display_name) NOT LIKE %s)
              AND (
                unaccent(LOWER(COALESCE(c.display_name, ''))) LIKE %s
                OR EXISTS (
                  SELECT 1 FROM unnest(c.aliases) AS alias
                  WHERE unaccent(LOWER(alias)) LIKE %s
                )
                OR EXISTS (
                  SELECT 1 FROM unnest(c.tags) AS tag
                  WHERE unaccent(LOWER(tag)) LIKE %s
                )
                OR unaccent(LOWER(COALESCE(c.comments, ''))) LIKE %s
                OR COALESCE(es.event_hits, 0) > 0
              )
            ORDER BY score DESC, c.display_name ASC
            """
        params = (
            query_like,
            query_like,
            query_like,
            query_like,
            query_like,
            query_like,
            query_like,
            f"{EXTERNAL_CONTACT_PREFIX}%",
            query_like,
            query_like,
            query_like,
            query_like,
        )
        if limit is None:
            cur.execute(base_query, params)
        else:
            cur.execute(base_query + "\n            LIMIT %s", (*params, limit))
        rows_dict: list[dict[str, Any]] = [dict(row) for row in cur.fetchall()]

    return [
        {
            "contact_id": row["contact_id"],
            "display_name": row["display_name"],
            "aliases": row["aliases"] or [],
            "birthday": birthday_value(row),
            "emails": row["emails"] or [],
            "phones": row["phones"] or [],
            "links": row["links"] or [],
            "tags": row["tags"] or [],
            "comments": row["comments"],
            "external_id": row["external_id"],
            "match_score": row.get("score", 0),
            "match_reason": "group_hint",
        }
        for row in rows_dict
    ]


def _lexical_candidate_contact_ids(
    query_lower: str,
    *,
    search_by: str,
    query_digits: str,
    email_intent: bool,
    limit: int,
) -> list[str]:
    if not query_lower:
        return []

    conditions: list[str] = []
    params: list[Any] = [f"{EXTERNAL_CONTACT_PREFIX}%"]
    query_like = f"%{query_lower}%"

    if search_by in {"name", "any"}:
        conditions.append(
            """
            (
              unaccent(LOWER(display_name)) LIKE %s
              OR EXISTS (
                SELECT 1
                FROM unnest(aliases) AS alias
                WHERE unaccent(LOWER(alias)) LIKE %s
              )
            )
            """
        )
        params.extend([query_like, query_like])

    if search_by == "email" or (search_by == "any" and email_intent):
        conditions.append(
            """
            EXISTS (
              SELECT 1
              FROM unnest(emails) AS email
              WHERE LOWER(email) LIKE %s
            )
            """
        )
        params.append(query_like)

    if search_by in {"phone", "any"} and query_digits:
        conditions.append(
            """
            EXISTS (
              SELECT 1
              FROM unnest(phones) AS phone
              WHERE regexp_replace(phone, '[^0-9]', '', 'g') LIKE %s
            )
            """
        )
        params.append(f"%{query_digits}%")

    if search_by == "any":
        conditions.append("unaccent(LOWER(COALESCE(comments, ''))) LIKE %s")
        params.append(query_like)

    if not conditions:
        return []

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(  # type: ignore[arg-type]
            f"""
            SELECT contact_id
            FROM contacts
            WHERE (display_name IS NULL OR LOWER(display_name) NOT LIKE %s)
              AND ({" OR ".join(conditions)})
            ORDER BY display_name
            LIMIT %s
            """,
            (*params, limit),
        )
        return [
            str(dict(row).get("contact_id") or "")
            for row in cur.fetchall()
            if dict(row).get("contact_id")
        ]


def get_contact_relationships(
    contact_id: str,
    *,
    relationship_types: list[str] | None = None,
    include_contact_details: bool = True,
) -> dict[str, Any]:
    """
    Get a contact's relationships with optional filtering.

    Args:
        contact_id: The contact to get relationships for
        relationship_types: Filter by specific relationship types (optional - LLM decides what's relevant)
        include_contact_details: Include full contact info for related contacts

    Returns:
        Dict with contact info and all relationships (LLM filters based on context)
    """
    contact = get_contact(contact_id)
    if not contact:
        return {"error": f"Contact not found: {contact_id}", "found": False}

    relationships = contact.get("relationships") or []

    # Build filter set if specific types requested
    allowed_types: set[str] | None = None
    if relationship_types:
        allowed_types = {t.lower() for t in relationship_types}

    # Process relationships
    result_relationships = []
    for rel in relationships:
        rel_type = (rel.get("type") or "").lower()
        other_type = (rel.get("other_type") or "").lower()

        # Check if any type matches the filter (if filter provided)
        if allowed_types is not None:
            if rel_type not in allowed_types and other_type not in allowed_types:
                continue

        filtered_rel = dict(rel)

        # Include related contact details if requested
        if include_contact_details:
            related_contact_id = rel.get("contact_id")
            if related_contact_id:
                related_contact = get_contact(related_contact_id)
                if related_contact:
                    filtered_rel["related_contact"] = {
                        "display_name": related_contact.get("display_name"),
                        "emails": related_contact.get("emails"),
                        "phones": related_contact.get("phones"),
                        "tags": related_contact.get("tags"),
                    }

        result_relationships.append(filtered_rel)

    return {
        "found": True,
        "contact": {
            "contact_id": contact["contact_id"],
            "display_name": contact["display_name"],
            "aliases": contact.get("aliases", []),
            "emails": contact.get("emails", []),
            "phones": contact.get("phones", []),
            "tags": contact.get("tags", []),
            "comments": contact.get("comments", ""),
        },
        "relationships": result_relationships,
        "relationship_count": len(result_relationships),
        "filter_applied": relationship_types if relationship_types else None,
    }


def find_related_contacts(
    query: str,
    *,
    relationship_types: list[str] | None = None,
    fuzzy_threshold: int = 75,
) -> dict[str, Any]:
    """
    Find a contact by query and return their related contacts.

    This is a high-level function that:
    1. Searches for the contact using fuzzy matching
    2. Finds all related contacts
    3. Optionally filters by relationship types (LLM decides based on user query)

    Args:
        query: Search string to find the primary contact
        relationship_types: Specific relationship types to filter (optional)
        fuzzy_threshold: Minimum match score for contact search

    Returns:
        Dict with primary contact and their related contacts
    """
    # First, find the primary contact
    matches = search_contacts(query, fuzzy_threshold=fuzzy_threshold, limit=1)

    if not matches:
        return {
            "found": False,
            "error": f"No contact found matching '{query}'",
            "suggestions": _get_search_suggestions(query),
        }

    primary_contact = matches[0]
    contact_id = primary_contact["contact_id"]

    # Get relationships with optional filtering
    relationships_result = get_contact_relationships(
        contact_id,
        relationship_types=relationship_types,
        include_contact_details=True,
    )

    return {
        "found": True,
        "primary_contact": {
            "contact_id": primary_contact["contact_id"],
            "display_name": primary_contact["display_name"],
            "match_score": primary_contact.get("match_score"),
            "match_reason": primary_contact.get("match_reason"),
        },
        "related_contacts": relationships_result.get("relationships", []),
        "relationship_count": relationships_result.get("relationship_count", 0),
        "filter_applied": relationships_result.get("filter_applied"),
    }


def _get_search_suggestions(query: str) -> list[str]:
    """Generate suggestions when no contacts match."""
    query_norm = normalize_search_text(query)
    all_contacts = list_contacts()

    # Get contacts that partially match
    partial_matches = []
    for contact in all_contacts:
        display_name = normalize_search_text(contact.get("display_name") or "")
        if any(part in display_name for part in query_norm.split()):
            partial_matches.append(contact["display_name"])

    if partial_matches:
        return [f"Did you mean: {', '.join(partial_matches[:3])}?"]

    return ["Try searching with a different name or check the spelling."]


def _collect_contact_relationships(
    contact_ids: Iterable[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    contact_list = list(contact_ids) if contact_ids is not None else None
    if contact_list == []:
        return {}
    source = f"{graph_contacts.RELATIONSHIPS} r"
    where_clause = ""
    params: list[Any] = [f"{EXTERNAL_CONTACT_PREFIX}%"] * 2
    if contact_list is not None:
        if graph_contacts.enabled():
            source = f"""
                (
                    SELECT edge.id FROM unnest(%s::text[]) requested(id)
                    JOIN graph_node_origins o ON o.relation='contacts' AND o.row_key=jsonb_build_array(requested.id)
                    CROSS JOIN LATERAL (
                        SELECT e.assertion_id AS id FROM graph_binary_heads e
                        WHERE e.subject_id=o.node_id AND e.qualifiers ? 'relationship_id'
                        UNION ALL
                        SELECT e.assertion_id FROM graph_binary_heads e
                        WHERE e.object_id=o.node_id AND e.qualifiers ? 'relationship_id'
                    ) edge
                    GROUP BY edge.id
                ) picked CROSS JOIN LATERAL (
                    SELECT * FROM {graph_contacts.RELATIONSHIPS} WHERE basis_id=picked.id OFFSET 0
                ) r
            """
            params.append(contact_list)
        else:
            where_clause = "WHERE r.from_contact_id=ANY(%s) OR r.to_contact_id=ANY(%s)"
            params.extend([contact_list,contact_list])

    query = f"""
        SELECT
          r.relationship_id,r.from_contact_id,r.to_contact_id,r.relationship_type,r.reciprocal_type,
          r.created_at,r.updated_at,
          CASE WHEN lower(a.display_name) NOT LIKE %s THEN a.display_name END AS from_name,
          CASE WHEN lower(b.display_name) NOT LIKE %s THEN b.display_name END AS to_name
        FROM {source}
        LEFT JOIN contacts a ON a.contact_id=r.from_contact_id
        LEFT JOIN contacts b ON b.contact_id=r.to_contact_id
        {where_clause}
        ORDER BY r.created_at ASC,r.relationship_id
    """

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(query, tuple(params))
        rows = [dict(row) for row in cur.fetchall()]

    relationships_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        created_at = row["created_at"].isoformat() if row["created_at"] else None
        updated_at = row["updated_at"].isoformat() if row["updated_at"] else None

        relationships_map[row["from_contact_id"]].append(
            {
                "relationship_id": row["relationship_id"],
                "contact_id": row["to_contact_id"],
                "contact_name": row["to_name"],
                "type": row["relationship_type"],
                "other_type": row["reciprocal_type"],
                "direction": "outgoing",
                "created_at": created_at,
                "updated_at": updated_at,
            }
        )

        inverse_type = row["reciprocal_type"] or row["relationship_type"]
        relationships_map[row["to_contact_id"]].append(
            {
                "relationship_id": row["relationship_id"],
                "contact_id": row["from_contact_id"],
                "contact_name": row["from_name"],
                "type": inverse_type,
                "other_type": row["relationship_type"],
                "direction": "incoming",
                "created_at": created_at,
                "updated_at": updated_at,
            }
        )

    return dict(relationships_map)


def _isoformat_timestamp(value: Any) -> str | None:
    return value.isoformat() if value else None


def _collect_contact_voice_profiles(
    contact_ids: Iterable[str],
) -> dict[str, dict[str, Any]]:
    contact_list = [str(contact_id) for contact_id in contact_ids if str(contact_id).strip()]
    if not contact_list:
        return {}

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
              vp.contact_id,
              vp.embedding_model,
              vp.observation_count,
              vp.confirmed_observation_count,
              vp.last_observed_at,
              vp.created_at,
              vp.updated_at,
              COALESCE(cluster_counts.cluster_count, 0) AS cluster_count,
              COALESCE(cluster_counts.cluster_observation_count, 0) AS cluster_observation_count
            FROM voice_profiles vp
            LEFT JOIN (
              SELECT
                contact_id,
                COUNT(*) AS cluster_count,
                SUM(confirmed_observation_count) AS cluster_observation_count
              FROM voice_profile_clusters
              WHERE contact_id = ANY(%s)
              GROUP BY contact_id
            ) cluster_counts ON cluster_counts.contact_id = vp.contact_id
            WHERE vp.contact_id = ANY(%s)
            """,
            (contact_list, contact_list),
        )
        profile_rows = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT
              cluster_id,
              contact_id,
              embedding_model,
              observation_count,
              confirmed_observation_count,
              last_observed_at,
              created_at,
              updated_at
            FROM voice_profile_clusters
            WHERE contact_id = ANY(%s)
            ORDER BY contact_id, confirmed_observation_count DESC, updated_at DESC
            """,
            (contact_list,),
        )
        cluster_rows = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT
              observation_id,
              contact_id,
              cluster_id,
              session_id,
              speaker_id,
              embedding_model,
              source,
              confirmed_at,
              created_at,
              ROW_NUMBER() OVER (
                PARTITION BY contact_id
                ORDER BY COALESCE(confirmed_at, created_at) DESC
              ) AS row_number
            FROM voice_observations
            WHERE contact_id = ANY(%s)
            ORDER BY contact_id, COALESCE(confirmed_at, created_at) DESC
            """,
            (contact_list,),
        )
        observation_rows = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            WITH contact_events AS (
              SELECT suggested_contact_id AS contact_id, speaker_match_events.*
              FROM speaker_match_events
              WHERE suggested_contact_id = ANY(%s)
              UNION ALL
              SELECT corrected_contact_id AS contact_id, speaker_match_events.*
              FROM speaker_match_events
              WHERE corrected_contact_id = ANY(%s)
            )
            SELECT
              match_event_id,
              contact_id,
              session_id,
              speaker_id,
              suggested_contact_id,
              corrected_contact_id,
              score,
              margin,
              status,
              created_at,
              ROW_NUMBER() OVER (
                PARTITION BY contact_id
                ORDER BY created_at DESC
              ) AS row_number
            FROM contact_events
            ORDER BY contact_id, created_at DESC
            """,
            (contact_list, contact_list),
        )
        match_event_rows = [dict(row) for row in cur.fetchall()]

    voice_profiles: dict[str, dict[str, Any]] = {}
    for row in profile_rows:
        contact_id = str(row["contact_id"])
        voice_profiles[contact_id] = {
            "embedding_model": row["embedding_model"],
            "observation_count": int(row["observation_count"] or 0),
            "confirmed_observation_count": int(row["confirmed_observation_count"] or 0),
            "cluster_count": int(row["cluster_count"] or 0),
            "cluster_observation_count": int(row["cluster_observation_count"] or 0),
            "last_observed_at": _isoformat_timestamp(row["last_observed_at"]),
            "created_at": _isoformat_timestamp(row["created_at"]),
            "updated_at": _isoformat_timestamp(row["updated_at"]),
            "clusters": [],
            "recent_observations": [],
            "recent_match_events": [],
        }

    for row in cluster_rows:
        contact_id = str(row["contact_id"])
        profile = voice_profiles.setdefault(
            contact_id,
            {
                "embedding_model": row["embedding_model"],
                "observation_count": 0,
                "confirmed_observation_count": 0,
                "cluster_count": 0,
                "cluster_observation_count": 0,
                "last_observed_at": None,
                "created_at": None,
                "updated_at": None,
                "clusters": [],
                "recent_observations": [],
                "recent_match_events": [],
            },
        )
        profile["clusters"].append(
            {
                "cluster_id": row["cluster_id"],
                "embedding_model": row["embedding_model"],
                "observation_count": int(row["observation_count"] or 0),
                "confirmed_observation_count": int(row["confirmed_observation_count"] or 0),
                "last_observed_at": _isoformat_timestamp(row["last_observed_at"]),
                "created_at": _isoformat_timestamp(row["created_at"]),
                "updated_at": _isoformat_timestamp(row["updated_at"]),
            }
        )

    for row in observation_rows:
        if int(row["row_number"] or 0) > 5:
            continue
        contact_id = str(row["contact_id"])
        profile = voice_profiles.get(contact_id)
        if profile is None:
            continue
        profile["recent_observations"].append(
            {
                "observation_id": row["observation_id"],
                "cluster_id": row["cluster_id"],
                "session_id": row["session_id"],
                "speaker_id": row["speaker_id"],
                "embedding_model": row["embedding_model"],
                "source": row["source"],
                "confirmed_at": _isoformat_timestamp(row["confirmed_at"]),
                "created_at": _isoformat_timestamp(row["created_at"]),
            }
        )

    for row in match_event_rows:
        if int(row["row_number"] or 0) > 5:
            continue
        contact_id = str(row["contact_id"])
        profile = voice_profiles.get(contact_id)
        if profile is None:
            continue
        profile["recent_match_events"].append(
            {
                "match_event_id": row["match_event_id"],
                "session_id": row["session_id"],
                "speaker_id": row["speaker_id"],
                "suggested_contact_id": row["suggested_contact_id"],
                "corrected_contact_id": row["corrected_contact_id"],
                "score": float(row["score"]) if row["score"] is not None else None,
                "margin": float(row["margin"]) if row["margin"] is not None else None,
                "status": row["status"],
                "created_at": _isoformat_timestamp(row["created_at"]),
            }
        )

    return voice_profiles


# ---------------------------------------------------------------------------
# Relationship Type Mappings
# ---------------------------------------------------------------------------


def get_relationship_type_mappings() -> dict[str, list[str]]:
    """
    Get a mapping of relationship types to their related/equivalent types.

    This is useful for resolving generic terms like "my daughter" to actual
    relationship types in the database, which might be stored as "child".

    Returns:
        Dict mapping relationship terms to lists of related database types

    Examples:
        >>> mappings = get_relationship_type_mappings()
        >>> mappings["daughter"]
        ["child", "daughter"]
        >>> mappings["wife"]
        ["spouse", "partner", "wife"]
    """
    return {
        # Family - children
        "daughter": ["child", "daughter"],
        "son": ["child", "son"],
        "child": ["child", "daughter", "son"],
        # Family - spouse/partner
        "wife": ["spouse", "partner", "wife"],
        "husband": ["spouse", "partner", "husband"],
        "spouse": ["spouse", "partner", "wife", "husband"],
        "partner": ["partner", "spouse"],
        # Family - parents
        "mother": ["parent", "mother"],
        "father": ["parent", "father"],
        "parent": ["parent", "mother", "father"],
        "mom": ["parent", "mother"],
        "dad": ["parent", "father"],
        # Family - siblings
        "brother": ["sibling", "brother"],
        "sister": ["sibling", "sister"],
        "sibling": ["sibling", "brother", "sister"],
        # Family - extended
        "grandmother": ["grandparent", "grandmother"],
        "grandfather": ["grandparent", "grandfather"],
        "grandparent": ["grandparent", "grandmother", "grandfather"],
        "grandma": ["grandparent", "grandmother"],
        "grandpa": ["grandparent", "grandfather"],
        "granddaughter": ["grandchild", "granddaughter"],
        "grandson": ["grandchild", "grandson"],
        "grandchild": ["grandchild", "granddaughter", "grandson"],
        "uncle": ["uncle", "aunt"],  # Sometimes people say uncle generically
        "aunt": ["aunt", "uncle"],
        "nephew": ["nephew", "niece"],
        "niece": ["niece", "nephew"],
        "cousin": ["cousin"],
        # Family - step relationships
        "stepfather": ["stepfather", "stepparent"],
        "stepmother": ["stepmother", "stepparent"],
        "stepparent": ["stepfather", "stepmother", "stepparent"],
        "stepson": ["stepson", "stepchild"],
        "stepdaughter": ["stepdaughter", "stepchild"],
        "stepchild": ["stepson", "stepdaughter", "stepchild"],
        "stepbrother": ["stepbrother", "stepsibling"],
        "stepsister": ["stepsister", "stepsibling"],
        "stepsibling": ["stepbrother", "stepsister", "stepsibling"],
        # Family - in-laws
        "father-in-law": ["father-in-law", "parent-in-law"],
        "mother-in-law": ["mother-in-law", "parent-in-law"],
        "parent-in-law": ["father-in-law", "mother-in-law", "parent-in-law"],
        "son-in-law": ["son-in-law", "child-in-law"],
        "daughter-in-law": ["daughter-in-law", "child-in-law"],
        "child-in-law": ["son-in-law", "daughter-in-law", "child-in-law"],
        "brother-in-law": ["brother-in-law", "sibling-in-law"],
        "sister-in-law": ["sister-in-law", "sibling-in-law"],
        "sibling-in-law": ["brother-in-law", "sister-in-law", "sibling-in-law"],
        # Professional - medical
        "doctor": ["doctor", "physician", "dr", "dr."],
        "physician": ["doctor", "physician"],
        "dentist": ["dentist"],
        "orthodontist": ["orthodontist", "dentist"],
        "nurse": ["nurse"],
        "pharmacist": ["pharmacist"],
        "optometrist": ["optometrist"],
        "psychiatrist": ["psychiatrist", "therapist"],
        "therapist": ["therapist", "psychiatrist"],
        # Professional - legal/financial
        "lawyer": ["lawyer", "attorney"],
        "attorney": ["lawyer", "attorney"],
        "accountant": ["accountant"],
        # Professional - work
        "colleague": ["colleague", "co-worker", "coworker"],
        "coworker": ["colleague", "co-worker", "coworker"],
        "co-worker": ["colleague", "co-worker", "coworker"],
        "manager": ["manager", "boss", "supervisor"],
        "boss": ["manager", "boss", "supervisor"],
        "supervisor": ["manager", "boss", "supervisor"],
        "employee": ["employee"],
        "client": ["client", "customer"],
        "customer": ["client", "customer"],
        "vendor": ["vendor", "supplier"],
        "supplier": ["vendor", "supplier"],
        # Professional - education
        "teacher": ["teacher", "instructor"],
        "professor": ["professor", "instructor"],
        "instructor": ["teacher", "professor", "instructor"],
        "tutor": ["tutor"],
        "mentor": ["mentor"],
        "student": ["student"],
        "classmate": ["classmate"],
        # Professional - service providers
        "mechanic": ["mechanic"],
        "plumber": ["plumber"],
        "electrician": ["electrician"],
        "contractor": ["contractor"],
        "hairdresser": ["hairdresser", "barber", "stylist"],
        "barber": ["barber", "hairdresser"],
        "stylist": ["stylist", "hairdresser"],
        # Caregivers
        "babysitter": ["babysitter", "nanny"],
        "nanny": ["nanny", "babysitter"],
        "caregiver": ["caregiver", "aide"],
        "aide": ["aide", "caregiver"],
        # Social
        "friend": ["friend"],
        "neighbor": ["neighbor"],
        "acquaintance": ["acquaintance"],
        "roommate": ["roommate"],
    }


def find_related_types(relationship_type: str) -> list[str]:
    """
    Find all related relationship types for a given type.

    This helps resolve generic relationship terms to their database equivalents.
    For example, "daughter" might be stored as "child" in the database.

    Args:
        relationship_type: The relationship type to look up (e.g., "daughter", "wife")

    Returns:
        List of related types to try, with the original type included as fallback

    Examples:
        >>> find_related_types("daughter")
        ["child", "daughter"]
        >>> find_related_types("wife")
        ["spouse", "partner", "wife"]
        >>> find_related_types("unknown_type")
        ["unknown_type"]
    """
    mappings = get_relationship_type_mappings()
    cleaned = relationship_type.lower().strip()
    return mappings.get(cleaned, [cleaned])
