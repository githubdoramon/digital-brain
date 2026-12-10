-- Exercise the production resolver on synthetic identities. All fixture writes roll back.
SAVEPOINT synthetic_identity_cases;
INSERT INTO keys(relation,loc,row_key,owner_email,instance,address,policy) VALUES
 ('fixture','(0,1)','[1]','alpha','[]','[]','fixture'),
 ('fixture','(0,2)','[2]','beta','[]','[]','fixture'),
 ('fixture','(0,3)','[3]',NULL,'[]','[]','fixture');
INSERT INTO lookup_groups(kind,lookup,owner_email,n,id,policy) VALUES
 ('fixture_contact','["contact:x:y"]',NULL,1,-1,'exact'),
 ('fixture_subject','["self"]','alpha',1,-2,'exact'),
 ('fixture_subject','["self"]','beta',1,-3,'exact'),
 ('fixture_subject','["catalog:x"]','alpha',1,-4,'archival'),
 ('fixture_reply','["account","chat","x"]','alpha',2,-5,'exact'),
 ('fixture_root','["message","x"]','alpha',1,-6,'exact'),
 ('fixture_root','["message","x"]',NULL,1,-7,'exact');
CREATE TEMP TABLE examples (
 slot integer PRIMARY KEY, loc tid, kind text, lookup jsonb, handling text, outcome text, target_id bigint
);
INSERT INTO examples VALUES
 (1,'(0,1)','fixture_contact','["contact:x:y"]','lookup','exact',-1),
 (2,'(0,1)','fixture_contact','["y"]','lookup','missing',NULL),
 (3,'(0,1)','fixture_subject','["self"]','lookup','exact',-2),
 (4,'(0,2)','fixture_subject','["self"]','lookup','exact',-3),
 (5,'(0,3)','fixture_subject','["self"]','lookup','missing',NULL),
 (6,'(0,1)','fixture_subject','["catalog:x"]','lookup','archival',-4),
 (7,'(0,2)','fixture_subject','["catalog:x"]','lookup','missing',NULL),
 (8,'(0,1)','fixture_reply','["account","chat","x"]','same_scope','ambiguous',NULL),
 (9,'(0,1)','fixture_reply','["account","other","x"]','same_scope','missing',NULL),
 (10,'(0,1)','fixture_root','["message","x"]','same_scope','exact',-6),
 (11,'(0,3)','fixture_root','["message","x"]','same_scope','exact',-7),
 (12,'(0,2)','fixture_root','["message","x"]','same_scope','missing',NULL);
INSERT INTO requests SELECT 'fixture',loc,'test',to_jsonb(slot),kind,lookup,handling FROM examples;
DO $fixtures$
BEGIN
 IF EXISTS (SELECT slot,outcome,target_id FROM examples EXCEPT
            SELECT occurrence::int,outcome,target_id FROM resolved_requests WHERE relation='fixture') THEN
   RAISE EXCEPTION 'Synthetic identity case failed';
 END IF;
END $fixtures$;
ROLLBACK TO synthetic_identity_cases;
RELEASE synthetic_identity_cases;
