SET LOCAL search_path=brain,brain_graph,public;

-- Compare the reader-visible meeting, independently of provider watermarks, sync
-- bookkeeping, enrichment tags and the order in which a provider lists attendees.
CREATE OR REPLACE FUNCTION intelligence_event_payload(e events) RETURNS JSONB
LANGUAGE SQL STABLE SET TimeZone='UTC' AS $$
    SELECT jsonb_build_object(
        'title', title, 'text', title || E'\n' || agenda,
        'sent_at', e.start_date, 'deleted', e.is_cancelled,
        'meeting', jsonb_strip_nulls(jsonb_build_object(
            'end_at', e.end_date,
            'location', nullif(btrim(coalesce(e.raw->>'calendarLocation', e.raw->>'googleCalendarLocation')), ''),
            'all_day', coalesce(e.raw->'all_day' = 'true'::jsonb, false),
            'start_day', e.raw->>'calendarStartDay', 'end_day', e.raw->>'calendarEndDay',
            'status', CASE WHEN e.is_cancelled THEN 'cancelled'
                           ELSE coalesce(nullif(e.raw->>'calendarStatus',''), 'confirmed') END,
            'attendees', ARRAY(
                SELECT DISTINCT lower(btrim(value)) AS email
                FROM jsonb_array_elements(CASE WHEN jsonb_typeof(e.raw->'attendees')='array'
                     THEN e.raw->'attendees' ELSE '[]'::jsonb END) a(attendee)
                CROSS JOIN LATERAL (SELECT CASE jsonb_typeof(attendee)
                    WHEN 'string' THEN attendee #>> '{}' WHEN 'object' THEN attendee->>'email' END) v(value)
                WHERE nullif(btrim(value),'') IS NOT NULL ORDER BY email
            )
        ))
    ) FROM (SELECT btrim(coalesce(e.title,''), E' \t\r\n') AS title,
                   btrim(replace(coalesce(e.summary,''), E'\r\n', E'\n'), E' \t\r\n') AS agenda) content;
$$;

-- Comparing OLD/NEW also avoids introducing a revision just because a legacy
-- event's last snapshot used the earlier payload format. A reversion is a change.
DROP TRIGGER intelligence_event_change ON events;
CREATE TRIGGER intelligence_event_insert AFTER INSERT ON events
    FOR EACH ROW EXECUTE FUNCTION intelligence_capture_shared();
CREATE TRIGGER intelligence_event_change AFTER UPDATE OF title, summary, start_date, end_date, is_cancelled, raw ON events
    FOR EACH ROW WHEN (intelligence_event_payload(OLD) IS DISTINCT FROM intelligence_event_payload(NEW))
    EXECUTE FUNCTION intelligence_capture_shared();
