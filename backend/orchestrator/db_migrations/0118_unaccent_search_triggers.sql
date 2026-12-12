-- Existing installations may have unaccent in public or another schema,
-- or may have been created before it was added to the bootstrap schema.
CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA brain;

DO $$
DECLARE
  extension_schema name;
BEGIN
  SELECT n.nspname INTO STRICT extension_schema
  FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
  WHERE e.extname = 'unaccent';

  IF extension_schema <> 'brain' THEN
    -- Keep the extension in place for existing callers, while providing a
    -- stable name to code that runs with a restricted search path.
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO brain_personal', extension_schema);
    EXECUTE format(
      'CREATE OR REPLACE FUNCTION brain.unaccent(text) RETURNS text '
      'LANGUAGE sql STABLE STRICT PARALLEL SAFE SET search_path = pg_catalog '
      'AS %L',
      format('SELECT %I.unaccent($1)', extension_schema)
    );
  END IF;
END $$;

-- Trigger functions inherit their caller's search path, which can exclude the
-- extension schema when writes originate inside another database function.
ALTER FUNCTION brain.documents_tsv_update() SET search_path = pg_catalog, brain;
ALTER FUNCTION brain.events_tsv_update() SET search_path = pg_catalog, brain;
ALTER FUNCTION brain.user_facts_tsv_update() SET search_path = pg_catalog, brain;
ALTER FUNCTION brain.conversation_messages_tsv_update() SET search_path = pg_catalog, brain;
ALTER FUNCTION brain.conversation_threads_title_tsv_update() SET search_path = pg_catalog, brain;
