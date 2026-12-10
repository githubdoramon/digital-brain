from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb

import contacts as contacts_service
import graph_associations as graph_assoc
import immich_client
from db import get_conn
from observability.logger import get_runtime_logger


class EventPhotoError(RuntimeError):
    """Raised when an event photo operation fails."""


IMMICH_EVENT_PHOTO_DEVICE_ID = (
    os.getenv("IMMICH_EVENT_PHOTO_DEVICE_ID") or "digital-brain-events"
).strip()
logger = get_runtime_logger(__name__)


def attach_event_photo(
    event_id: str,
    *,
    image_bytes: bytes,
    filename: str,
    mime_type: str | None,
    captured_at: datetime | None,
    local_asset_id: str | None = None,
    source: str | None = None,
    client_debug: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_event_id = _normalize_required_string(event_id, "event_id")
    if not image_bytes:
        raise EventPhotoError("Image payload is empty")

    if not _event_exists(normalized_event_id):
        raise EventPhotoError("Event not found")

    checksum = hashlib.sha256(image_bytes).hexdigest()
    upload_debug = _build_upload_debug(
        filename=filename,
        mime_type=mime_type,
        captured_at=captured_at,
        local_asset_id=local_asset_id,
        source=source,
        checksum=checksum,
        image_bytes=image_bytes,
        client_debug=client_debug,
        device_asset_id=_build_device_asset_id(normalized_event_id, local_asset_id),
    )
    logger.info("[event_photos] Upload debug pre-Immich: %s", upload_debug)
    upload_result = immich_client.upload_asset(
        image_bytes,
        filename=filename,
        mime_type=mime_type,
        taken_at=captured_at,
        device_asset_id=upload_debug["device_asset_id"],
        device_id=IMMICH_EVENT_PHOTO_DEVICE_ID,
    )
    asset_id = immich_client.extract_asset_id(upload_result)
    if not asset_id:
        raise EventPhotoError("Immich upload succeeded but no asset ID was returned")

    asset_payload, detected_people = _fetch_immich_asset_context(asset_id)
    tagged_contacts = _resolve_tagged_contacts_from_detected_people(detected_people)
    metadata = {
        "immich_upload": upload_result,
        "immich_asset": asset_payload,
        "detected_people": detected_people,
        "debug": _build_photo_debug(
            upload_debug=upload_debug,
            upload_result=upload_result,
            asset_payload=asset_payload,
            detected_people=detected_people,
        ),
    }
    photo_row = _upsert_event_photo(
        normalized_event_id,
        asset_id=asset_id,
        checksum=checksum,
        filename=filename,
        mime_type=mime_type,
        captured_at=captured_at,
        local_asset_id=local_asset_id,
        source=source,
        metadata=metadata,
        tagged_contacts=tagged_contacts,
    )
    _merge_event_contacts(normalized_event_id, tagged_contacts)
    logger.info("[event_photos] Upload debug post-Immich: %s", metadata.get("debug"))
    return photo_row


def link_existing_event_asset(
    event_id: str,
    asset_id: str,
    *,
    source: str = "immich_suggestion",
) -> dict[str, Any]:
    """Link an existing Immich asset to an event without uploading it again."""
    normalized_event_id = _normalize_required_string(event_id, "event_id")
    normalized_asset_id = _normalize_required_string(asset_id, "asset_id")
    if not _event_exists(normalized_event_id):
        raise EventPhotoError("Event not found")

    asset_payload, detected_people = _fetch_immich_asset_context(normalized_asset_id)
    tagged_contacts = _resolve_tagged_contacts_from_detected_people(detected_people)
    exif = asset_payload.get("exifInfo") if isinstance(asset_payload.get("exifInfo"), dict) else {}
    metadata = {
        "immich_asset": asset_payload,
        "detected_people": detected_people,
        "match_source": source,
    }
    photo_row = _upsert_event_photo(
        normalized_event_id,
        asset_id=normalized_asset_id,
        checksum=str(asset_payload.get("checksum") or "").strip(),
        filename=str(asset_payload.get("originalFileName") or "").strip()
        or f"{normalized_asset_id}.media",
        mime_type=str(asset_payload.get("originalMimeType") or "").strip() or None,
        captured_at=_parse_iso_datetime(asset_payload.get("fileCreatedAt")),
        local_asset_id=None,
        source=source,
        metadata=metadata,
        tagged_contacts=tagged_contacts,
    )
    photo_row["media_type"] = str(asset_payload.get("type") or "").strip().lower() or None
    photo_row["duration_seconds"] = _coerce_duration(asset_payload.get("duration"))
    photo_row["width"] = photo_row.get("width") or _coerce_int(exif.get("exifImageWidth"))
    photo_row["height"] = photo_row.get("height") or _coerce_int(exif.get("exifImageHeight"))
    _merge_event_contacts(normalized_event_id, tagged_contacts)
    return photo_row


def list_event_photos(event_id: str) -> list[dict[str, Any]]:
    return list_event_photos_for_events([event_id]).get(event_id, [])


def list_event_photos_for_events(event_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    normalized_event_ids = [str(event_id or "").strip() for event_id in event_ids if str(event_id or "").strip()]
    if not normalized_event_ids:
        return {}

    if graph_assoc.ENABLED:
        # Find this event's attachments before authorizing and loading photo metadata.
        photos = f"""(
            SELECT photo.* FROM (SELECT DISTINCT unnest(%s::text[]) AS event_id) requested
            JOIN graph_node_origins o ON o.relation='events' AND o.row_key=jsonb_build_array(requested.event_id)
            CROSS JOIN LATERAL (
                SELECT assertion_id FROM graph_binary_heads
                WHERE subject_id=o.node_id AND predicate='ATTACHED_ASSET' OFFSET 0
            ) attachment
            CROSS JOIN LATERAL (
                SELECT * FROM {graph_assoc.PHOTOS} WHERE basis_id=attachment.assertion_id OFFSET 0
            ) photo
        ) ep"""
        photo_contacts = """LEFT JOIN LATERAL (
            SELECT o.row_key->>0 AS contact_id FROM graph_readable_binary tag
            JOIN graph_node_origins o ON o.node_id=tag.object_id AND o.relation='contacts'
            WHERE tag.subject_id=ep.basis_id AND tag.predicate='PICTURES' OFFSET 0
        ) epc ON true"""
        event_filter = ""
    else:
        photos = f"{graph_assoc.PHOTOS} ep"
        photo_contacts = f"""LEFT JOIN {graph_assoc.PHOTO_CONTACTS} epc
            ON epc.event_id=ep.event_id AND epc.immich_asset_id=ep.immich_asset_id"""
        event_filter = "WHERE ep.event_id=ANY(%s)"

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT ep.event_id,
                   ep.immich_asset_id,
                   ep.checksum,
                   ep.original_file_name,
                   ep.mime_type,
                   ep.captured_at,
                   ep.local_asset_id,
                   ep.source,
                   ep.width,
                   ep.height,
                   ep.created_at,
                   ep.updated_at,
                   ep.metadata,
                   epc.contact_id,
                   c.display_name
            FROM {photos}
            {photo_contacts}
            LEFT JOIN contacts c
              ON c.contact_id = epc.contact_id
            {event_filter}
            ORDER BY ep.captured_at DESC NULLS LAST,
                     ep.created_at DESC,
                     ep.immich_asset_id,
                     c.display_name NULLS LAST,
                     epc.contact_id NULLS LAST
            """,
            (normalized_event_ids,),
        )
        rows = [dict(row) for row in cur.fetchall()]

    photos_by_event: dict[str, list[dict[str, Any]]] = {event_id: [] for event_id in normalized_event_ids}
    photos_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        event_id = str(row.get("event_id") or "").strip()
        asset_id = str(row.get("immich_asset_id") or "").strip()
        if not event_id or not asset_id:
            continue
        key = (event_id, asset_id)
        photo = photos_by_key.get(key)
        if photo is None:
            photo = _serialize_photo_row(row)
            photos_by_key[key] = photo
            photos_by_event.setdefault(event_id, []).append(photo)
        contact_id = str(row.get("contact_id") or "").strip()
        if contact_id and not any(
            existing.get("contact_id") == contact_id for existing in photo["tagged_contacts"]
        ):
            photo["tagged_contacts"].append(
                {
                    "contact_id": contact_id,
                    "display_name": str(row.get("display_name") or contact_id).strip() or contact_id,
                }
            )
    return photos_by_event


def unlink_event_photo(event_id: str, asset_id: str) -> bool:
    normalized_event_id = _normalize_required_string(event_id, "event_id")
    normalized_asset_id = _normalize_required_string(asset_id, "asset_id")
    with get_conn() as conn, conn.cursor() as cur:
        if graph_assoc.ENABLED:
            cur.execute("SELECT graph_event_photo(%s,%s,'{}','{}',false) AS removed",(normalized_event_id,normalized_asset_id))
            removed=cur.fetchone()["removed"]
            conn.commit()
            return removed
        cur.execute(
            "DELETE FROM event_photos WHERE event_id = %s AND immich_asset_id = %s",
            (normalized_event_id, normalized_asset_id),
        )
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted


def fetch_event_photo_thumbnail(event_id: str, asset_id: str) -> tuple[bytes, str]:
    normalized_event_id = _normalize_required_string(event_id, "event_id")
    normalized_asset_id = _normalize_required_string(asset_id, "asset_id")
    if not _event_photo_exists(normalized_event_id, normalized_asset_id):
        raise EventPhotoError("Event photo not found")
    return immich_client.fetch_asset_thumbnail(normalized_asset_id)


def fetch_event_media_thumbnail(asset_id: str) -> tuple[bytes, str]:
    """Fetch a thumbnail for a persisted suggestion before it is linked."""
    return immich_client.fetch_asset_thumbnail(_normalize_required_string(asset_id, "asset_id"))


def _upsert_event_photo(
    event_id: str,
    *,
    asset_id: str,
    checksum: str,
    filename: str,
    mime_type: str | None,
    captured_at: datetime | None,
    local_asset_id: str | None,
    source: str | None,
    metadata: dict[str, Any],
    tagged_contacts: list[dict[str, str]],
) -> dict[str, Any]:
    normalized_local_asset_id = str(local_asset_id or "").strip() or None
    normalized_source = str(source or "").strip() or None
    normalized_filename = filename.strip() or f"{asset_id}.jpg"
    asset_width = _coerce_int(metadata.get("immich_asset", {}).get("exifInfo", {}).get("exifImageWidth"))
    asset_height = _coerce_int(metadata.get("immich_asset", {}).get("exifInfo", {}).get("exifImageHeight"))
    asset_mime_type = (
        str(metadata.get("immich_asset", {}).get("originalMimeType") or "").strip() or mime_type or None
    )
    captured_at_value = captured_at or _parse_iso_datetime(
        metadata.get("immich_asset", {}).get("fileCreatedAt")
    )

    with get_conn() as conn, conn.cursor() as cur:
        if graph_assoc.ENABLED:
            attributes={"checksum":checksum,"original_file_name":normalized_filename,"mime_type":asset_mime_type,
                "captured_at":captured_at_value.isoformat() if captured_at_value else None,"local_asset_id":normalized_local_asset_id,
                "source":normalized_source,"width":asset_width,"height":asset_height,"metadata":metadata}
            cur.execute("SELECT graph_event_photo(%s,%s,%s,%s,true)",(event_id,asset_id,Jsonb(attributes),[c["contact_id"] for c in tagged_contacts]))
            cur.execute("SELECT * FROM graph_event_photos WHERE event_id=%s AND immich_asset_id=%s",(event_id,asset_id))
            photo_row=dict(cur.fetchone())
        else:
            cur.execute(
                """
                INSERT INTO event_photos (
                  event_id,
                  immich_asset_id,
                  checksum,
                  original_file_name,
                  mime_type,
                  captured_at,
                  local_asset_id,
                  source,
                  width,
                  height,
                  metadata
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (event_id, immich_asset_id) DO UPDATE
                  SET checksum = EXCLUDED.checksum,
                      original_file_name = EXCLUDED.original_file_name,
                      mime_type = EXCLUDED.mime_type,
                      captured_at = EXCLUDED.captured_at,
                      local_asset_id = EXCLUDED.local_asset_id,
                      source = EXCLUDED.source,
                      width = EXCLUDED.width,
                      height = EXCLUDED.height,
                      metadata = EXCLUDED.metadata,
                      updated_at = NOW()
                RETURNING event_id,
                          immich_asset_id,
                          checksum,
                          original_file_name,
                          mime_type,
                          captured_at,
                          local_asset_id,
                          source,
                          width,
                          height,
                          created_at,
                          updated_at,
                          metadata
                """,
                (
                    event_id,
                    asset_id,
                    checksum,
                    normalized_filename,
                    asset_mime_type,
                    captured_at_value,
                    normalized_local_asset_id,
                    normalized_source,
                    asset_width,
                    asset_height,
                    Jsonb(metadata),
                ),
            )
            photo_row = dict(cur.fetchone() or {})
            cur.execute(
                "DELETE FROM event_photo_contacts WHERE event_id = %s AND immich_asset_id = %s",
                (event_id, asset_id),
            )
            if tagged_contacts:
                cur.executemany(
                    """
                    INSERT INTO event_photo_contacts (event_id, immich_asset_id, contact_id, source)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (event_id, immich_asset_id, contact_id) DO UPDATE
                      SET source = EXCLUDED.source,
                          updated_at = NOW()
                    """,
                    [
                        (event_id, asset_id, contact["contact_id"], "immich_tag")
                        for contact in tagged_contacts
                    ],
                )
        conn.commit()

    photo = _serialize_photo_row(photo_row)
    photo["tagged_contacts"] = tagged_contacts
    return photo


def _resolve_tagged_contacts(asset_payload: dict[str, Any]) -> list[dict[str, str]]:
    return _resolve_tagged_contacts_from_detected_people(_resolve_detected_people(asset_payload))


def _resolve_tagged_contacts_from_detected_people(
    detected_people: Sequence[dict[str, Any]],
) -> list[dict[str, str]]:
    tagged_contacts: list[dict[str, str]] = []
    seen_contact_ids: set[str] = set()
    for person in detected_people:
        contact_id = str(person.get("contact_id") or "").strip()
        if not contact_id or contact_id in seen_contact_ids:
            continue
        seen_contact_ids.add(contact_id)
        tagged_contacts.append(
            {
                "contact_id": contact_id,
                "display_name": str(person.get("display_name") or contact_id).strip() or contact_id,
            }
        )
    return tagged_contacts


def _resolve_detected_people(asset_payload: dict[str, Any]) -> list[dict[str, Any]]:
    detected_people: list[dict[str, Any]] = []
    seen_person_ids: set[str] = set()
    for person in immich_client.extract_tagged_people(asset_payload):
        person_id = str(person.get("person_id") or "").strip()
        if not person_id or person_id in seen_person_ids:
            continue
        seen_person_ids.add(person_id)
        matched_contact = contacts_service.get_contact_by_external_id(person_id)
        contact_id = str(matched_contact.get("contact_id") or "").strip() if matched_contact else None
        display_name = (
            str(matched_contact.get("display_name") or "").strip() if matched_contact else ""
        ) or str(person.get("name") or "").strip()
        detected_people.append(
            {
                "person_id": person_id,
                "name": str(person.get("name") or "").strip() or None,
                "contact_id": contact_id or None,
                "display_name": display_name or None,
                "has_contact_match": bool(contact_id),
            }
        )
    return detected_people


def _merge_event_contacts(event_id: str, tagged_contacts: Sequence[dict[str, str]]) -> None:
    contact_ids = [
        str(contact.get("contact_id") or "").strip()
        for contact in tagged_contacts
        if str(contact.get("contact_id") or "").strip()
    ]
    if not contact_ids:
        return
    with get_conn() as conn, conn.cursor() as cur:
        if graph_assoc.ENABLED:
            for contact in contact_ids:
                graph_assoc.change(cur,"EVENT_CONTACT",event_id,contact)
            conn.commit()
            return
        cur.executemany(
            """
            INSERT INTO event_contacts (event_id, contact_id)
            VALUES (%s, %s)
            ON CONFLICT (event_id, contact_id) DO NOTHING
            """,
            [(event_id, contact_id) for contact_id in contact_ids],
        )
        conn.commit()


def _build_device_asset_id(event_id: str, local_asset_id: str | None) -> str:
    local_part = _normalize_required_string(local_asset_id, "local_asset_id") if local_asset_id else None
    if local_part:
        return f"event-photo:{local_part}"
    return f"event-photo:{event_id}:{uuid4().hex}"


def _event_exists(event_id: str) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM events WHERE id = %s LIMIT 1", (event_id,))
        return cur.fetchone() is not None


def _event_photo_exists(event_id: str, asset_id: str) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT 1 FROM {graph_assoc.PHOTOS} WHERE event_id = %s AND immich_asset_id = %s LIMIT 1",
            (event_id, asset_id),
        )
        return cur.fetchone() is not None


def _serialize_photo_row(row: dict[str, Any]) -> dict[str, Any]:
    event_id = str(row.get("event_id") or "").strip()
    asset_id = str(row.get("immich_asset_id") or "").strip()
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    immich_asset = metadata.get("immich_asset") if isinstance(metadata.get("immich_asset"), dict) else {}
    detected_people = metadata.get("detected_people") if isinstance(metadata, dict) else None
    return {
        "asset_id": asset_id,
        "checksum": row.get("checksum"),
        "file_name": row.get("original_file_name"),
        "mime_type": row.get("mime_type"),
        "media_type": row.get("media_type")
        or str(immich_asset.get("type") or "").strip().lower()
        or _media_type_from_mime(row.get("mime_type")),
        "duration_seconds": row.get("duration_seconds") or _coerce_duration(immich_asset.get("duration")),
        "captured_at": _datetime_to_iso(row.get("captured_at")),
        "local_asset_id": row.get("local_asset_id"),
        "source": row.get("source"),
        "width": row.get("width"),
        "height": row.get("height"),
        "created_at": _datetime_to_iso(row.get("created_at")),
        "updated_at": _datetime_to_iso(row.get("updated_at")),
        "thumbnail_path": f"/mobile/events/{event_id}/photos/{asset_id}/thumbnail" if event_id and asset_id else None,
        "tagged_contacts": [],
        "detected_people": detected_people if isinstance(detected_people, list) else [],
        "debug": metadata.get("debug") if isinstance(metadata.get("debug"), dict) else None,
    }


def _fetch_immich_asset_context(asset_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    asset_payload = immich_client.fetch_asset(asset_id)
    combined_payload: dict[str, Any] = dict(asset_payload)
    try:
        faces = immich_client.fetch_asset_faces(asset_id)
    except Exception:
        faces = []
    if faces:
        combined_payload["faces"] = faces
    return asset_payload, _resolve_detected_people(combined_payload)


def _refresh_photo_people_metadata(event_id: str, photo: dict[str, Any]) -> dict[str, Any]:
    asset_id = str(photo.get("asset_id") or "").strip()
    if not event_id or not asset_id:
        return photo

    try:
        asset_payload, detected_people = _fetch_immich_asset_context(asset_id)
    except Exception:
        return photo

    tagged_contacts = _resolve_tagged_contacts_from_detected_people(detected_people)
    if tagged_contacts == (photo.get("tagged_contacts") or []) and detected_people == (photo.get("detected_people") or []):
        return photo

    metadata = {
        "immich_asset": asset_payload,
        "detected_people": detected_people,
    }
    updated_photo = _upsert_event_photo(
        event_id,
        asset_id=asset_id,
        checksum=str(photo.get("checksum") or "").strip(),
        filename=str(photo.get("file_name") or asset_id).strip() or asset_id,
        mime_type=str(photo.get("mime_type") or "").strip() or None,
        captured_at=_parse_iso_datetime(photo.get("captured_at")),
        local_asset_id=str(photo.get("local_asset_id") or "").strip() or None,
        source=str(photo.get("source") or "").strip() or None,
        metadata=metadata,
        tagged_contacts=tagged_contacts,
    )
    _merge_event_contacts(event_id, tagged_contacts)
    return updated_photo


def _normalize_required_string(value: str, field_name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise EventPhotoError(f"{field_name} is required")
    return normalized


def _parse_iso_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _datetime_to_iso(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_duration(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _media_type_from_mime(value: Any) -> str | None:
    mime_type = str(value or "").strip().lower()
    if mime_type.startswith("video/"):
        return "video"
    if mime_type.startswith("image/"):
        return "image"
    return None


def _build_upload_debug(
    *,
    filename: str,
    mime_type: str | None,
    captured_at: datetime | None,
    local_asset_id: str | None,
    source: str | None,
    checksum: str,
    image_bytes: bytes,
    client_debug: dict[str, Any] | None,
    device_asset_id: str,
) -> dict[str, Any]:
    return {
        "client": client_debug or {},
        "filename": filename,
        "mime_type": mime_type,
        "captured_at": _datetime_to_iso(captured_at),
        "local_asset_id": local_asset_id,
        "source": source,
        "sha256": checksum,
        "size_bytes": len(image_bytes),
        "device_asset_id": device_asset_id,
    }


def _build_photo_debug(
    *,
    upload_debug: dict[str, Any],
    upload_result: dict[str, Any],
    asset_payload: dict[str, Any],
    detected_people: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    client = upload_debug.get("client") if isinstance(upload_debug.get("client"), dict) else {}
    exif_info = asset_payload.get("exifInfo") if isinstance(asset_payload.get("exifInfo"), dict) else {}
    client_file_name = str(client.get("resolvedFileName") or upload_debug.get("filename") or "").strip() or None
    immich_file_name = str(asset_payload.get("originalFileName") or "").strip() or None
    client_has_gps = bool(client.get("resolvedHasGps"))
    immich_has_gps = _immich_has_gps(exif_info)
    mismatch = bool(
        (client_file_name and immich_file_name and client_file_name != immich_file_name)
        or client_has_gps != immich_has_gps
    )
    summary = (
        "Photo debug: "
        f"source={client.get('resolutionMethod') or 'unknown'} | "
        f"clientName={client_file_name or 'n/a'} | "
        f"immichName={immich_file_name or 'n/a'} | "
        f"clientGps={'yes' if client_has_gps else 'no'} | "
        f"immichGps={'yes' if immich_has_gps else 'no'} | "
        f"assetStatus={upload_result.get('status') or 'unknown'}"
    )
    return {
        "summary": summary,
        "resolution_method": client.get("resolutionMethod"),
        "client_file_name": client_file_name,
        "immich_original_file_name": immich_file_name,
        "client_has_gps": client_has_gps,
        "immich_has_gps": immich_has_gps,
        "client_exif_keys": client.get("resolvedExifKeys") if isinstance(client.get("resolvedExifKeys"), list) else [],
        "immich_exif_keys": sorted(exif_info.keys()),
        "immich_exif_location": {
            "city": exif_info.get("city"),
            "state": exif_info.get("state"),
            "country": exif_info.get("country"),
            "latitude": exif_info.get("latitude"),
            "longitude": exif_info.get("longitude"),
        },
        "detected_people_count": len(detected_people),
        "upload_result": upload_result,
        "mismatch": mismatch,
    }


def _immich_has_gps(exif_info: dict[str, Any]) -> bool:
    return any(
        value is not None and str(value).strip() != ""
        for value in (
            exif_info.get("latitude"),
            exif_info.get("longitude"),
            exif_info.get("city"),
            exif_info.get("state"),
            exif_info.get("country"),
        )
    )
