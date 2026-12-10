-- Run at the end of the coordinated migration, in its transaction. The release
-- runner supplies the validated application schema as a psql identifier variable.
DROP VIEW :"graph_schema".events_with_places RESTRICT;
DROP VIEW :"graph_schema".project_members RESTRICT;
DROP VIEW :"graph_schema".project_record_catalog RESTRICT;
