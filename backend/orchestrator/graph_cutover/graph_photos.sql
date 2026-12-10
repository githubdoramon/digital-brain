-- An asset identity is shared across attachments. A tag belongs to one
-- attachment episode, including when two events use the same asset.
INSERT INTO graph_node_origins(relation,row_key,node_id)
SELECT 'immich_asset',t.address->3,n.node_id FROM graph_nodes n JOIN graph_identity_rehearsal.targets t ON t.id=n.node_id
WHERE n.kind='asset' AND t.address->2='["installation_immich"]'::jsonb ON CONFLICT DO NOTHING;
CREATE OR REPLACE VIEW graph_event_photos WITH (security_barrier=true) AS
SELECT src.row_key->>0 AS event_id,dest.row_key->>0 AS immich_asset_id,
    a.qualifiers->>'checksum' AS checksum,a.qualifiers->>'original_file_name' AS original_file_name,
    a.qualifiers->>'mime_type' AS mime_type,(a.qualifiers->>'captured_at')::timestamptz AS captured_at,
    a.qualifiers->>'local_asset_id' AS local_asset_id,a.qualifiers->>'source' AS source,
    (a.qualifiers->>'width')::integer AS width,(a.qualifiers->>'height')::integer AS height,
    a.qualifiers->'metadata' AS metadata,(a.qualifiers->>'created_at')::timestamptz AS created_at,
    (a.qualifiers->>'updated_at')::timestamptz AS updated_at,a.basis_id,a.basis_version
FROM graph_readable_binary a JOIN graph_node_origins src ON src.node_id=a.subject_id AND src.relation='events'
JOIN graph_node_origins dest ON dest.node_id=a.object_id AND dest.relation='immich_asset' WHERE a.predicate='ATTACHED_ASSET';
CREATE OR REPLACE VIEW graph_event_photo_contacts WITH (security_barrier=true) AS
SELECT a.event_id,a.immich_asset_id,c.row_key->>0 AS contact_id,v.qualifiers->>'source' AS source,
 (v.qualifiers->>'created_at')::timestamptz AS created_at,(v.qualifiers->>'updated_at')::timestamptz AS updated_at
 FROM graph_event_photos a JOIN graph_readable_binary v ON v.subject_id=a.basis_id AND v.predicate='PICTURES'
 JOIN graph_node_origins c ON c.node_id=v.object_id AND c.relation='contacts';

CREATE OR REPLACE FUNCTION graph_event_photo(eid text,asset_key text,attributes jsonb,contacts_to_tag text[],adding boolean)
RETURNS boolean LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE actor bigint:=graph_task_actor(); ev bigint; asset bigint; authority bigint; attachment bigint; version_no integer;
    stamp timestamptz; tag record; contact_key text; contact_node bigint;
BEGIN
    SELECT n.node_id,n.scope_id INTO ev,authority FROM events e JOIN graph_node_origins o ON o.relation='events' AND o.row_key=jsonb_build_array(e.id)
      JOIN graph_nodes n USING(node_id) WHERE e.id=eid FOR UPDATE OF e,n;
    IF ev IS NULL OR NOT graph_can_read_nodes(ARRAY[ev]) OR NOT EXISTS(SELECT FROM graph_scopes WHERE scope_id=authority AND owner_email IS NULL)
        OR asset_key IS NULL OR btrim(asset_key)='' THEN RAISE EXCEPTION 'Unavailable attachment' USING ERRCODE='42501'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('asset:'||asset_key,0));
    stamp:=clock_timestamp();
    SELECT node_id INTO asset FROM graph_node_origins WHERE relation='immich_asset' AND row_key=jsonb_build_array(asset_key);
    IF asset IS NULL AND adding THEN
        asset:=graph_new_node('asset',authority);
        INSERT INTO graph_node_origins VALUES('immich_asset',jsonb_build_array(asset_key),asset);
    END IF;
    IF asset IS NULL THEN RETURN false; END IF;
    IF NOT graph_can_read_nodes(ARRAY[asset]) THEN RAISE EXCEPTION 'Unavailable asset' USING ERRCODE='42501'; END IF;
    IF adding THEN
        attachment:=graph_store_pair('ATTACHED_ASSET',ev,asset,attributes||jsonb_build_object('event_id',eid,'immich_asset_id',asset_key),authority,actor,stamp);
    ELSE
        SELECT basis_id,basis_version INTO attachment,version_no FROM graph_event_photos WHERE event_id=eid AND immich_asset_id=asset_key;
        IF attachment IS NULL THEN RETURN false; END IF;
    END IF;
    FOR tag IN SELECT v.assertion_id,v.version,o.row_key->>0 AS key FROM graph_assertion_versions v
      JOIN graph_node_origins o ON o.node_id=v.object_id AND o.relation='contacts'
      WHERE v.predicate='PICTURES' AND v.subject_id=attachment AND v.replaced_at IS NULL AND v.status='accepted' AND v.valid_during @> stamp
      AND NOT v.archived_snapshot AND (NOT adding OR NOT (o.row_key->>0=ANY(contacts_to_tag))) FOR UPDATE OF v
    LOOP
        IF NOT graph_can_read_nodes(ARRAY[tag.assertion_id]) THEN RAISE EXCEPTION 'Unavailable tag' USING ERRCODE='42501'; END IF;
        PERFORM graph_close_pair(tag.assertion_id,tag.version,stamp,actor);
    END LOOP;
    IF NOT adding THEN PERFORM graph_close_pair(attachment,version_no,stamp,actor); RETURN true; END IF;
    FOREACH contact_key IN ARRAY contacts_to_tag LOOP
        SELECT n.node_id INTO contact_node FROM graph_node_origins o JOIN graph_nodes n USING(node_id) WHERE o.relation='contacts'
          AND o.row_key=jsonb_build_array(contact_key) AND n.scope_id=authority FOR SHARE OF n;
        IF contact_node IS NULL OR NOT graph_can_read_nodes(ARRAY[contact_node]) THEN RAISE EXCEPTION 'Unavailable tag' USING ERRCODE='42501'; END IF;
        PERFORM graph_store_pair('PICTURES',attachment,contact_node,jsonb_build_object('event_id',eid,'immich_asset_id',asset_key,'contact_id',contact_key,'source','immich_tag'),authority,actor,stamp);
    END LOOP;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION graph_store_pair(text,bigint,bigint,jsonb,bigint,bigint,timestamptz),graph_event_photo(text,text,jsonb,text[],boolean) FROM PUBLIC;
