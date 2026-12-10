CREATE TABLE IF NOT EXISTS graph_contact_aliases(alias text PRIMARY KEY,canonical text NOT NULL);
-- @aliases
CREATE TABLE IF NOT EXISTS graph_contact_roles(label text PRIMARY KEY,category text NOT NULL);
INSERT INTO graph_contact_roles SELECT unnest(labels),category FROM (VALUES
 ('parent',ARRAY['mother','father','parent']),('child',ARRAY['daughter','son','child']),
 ('spouse',ARRAY['wife','husband','spouse']),('sibling',ARRAY['sister','brother','sibling']),
 ('grandparent',ARRAY['grandmother','grandfather','grandparent']),('grandchild',ARRAY['granddaughter','grandson','grandchild']),
 ('aunt_uncle',ARRAY['aunt','uncle']),('niece_nephew',ARRAY['niece','nephew']),
 ('step_parent',ARRAY['stepmother','stepfather','stepparent']),('step_child',ARRAY['stepdaughter','stepson','stepchild']),
 ('parent_in_law',ARRAY['mother-in-law','father-in-law','parent-in-law']),('child_in_law',ARRAY['daughter-in-law','son-in-law','child-in-law']),
 ('sibling_in_law',ARRAY['brother-in-law','sister-in-law','sibling-in-law']),('partner',ARRAY['partner']),
 ('cousin',ARRAY['cousin']),('coworker',ARRAY['coworker','colleague'])) g(category,labels) ON CONFLICT(label) DO UPDATE SET category=EXCLUDED.category;
CREATE OR REPLACE FUNCTION graph_contact_orientation(left_id bigint,right_id bigint,left_label text,right_label text)
RETURNS TABLE(predicate text,subject_id bigint,object_id bigint,subject_role text,object_role text)
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
WITH roles AS (
 SELECT coalesce(x.canonical,lower(btrim(left_label))) AS left_role,
        coalesce(y.canonical,lower(btrim(right_label))) AS right_role
 FROM (VALUES(1)) seed(i) LEFT JOIN graph_contact_aliases x ON x.alias=lower(btrim(left_label))
 LEFT JOIN graph_contact_aliases y ON y.alias=lower(btrim(right_label))
), oriented AS (
 SELECT c.*,left_id AS l,right_id AS r,
 CASE WHEN (a.category,b.category) IN (('parent','child'),('child','parent')) THEN 'PARENT_OF'
 WHEN (a.category,b.category) IN (('grandparent','grandchild'),('grandchild','grandparent')) THEN 'GRANDPARENT_OF'
 WHEN (a.category,b.category) IN (('aunt_uncle','niece_nephew'),('niece_nephew','aunt_uncle')) THEN 'AUNT_OR_UNCLE_OF'
 WHEN (a.category,b.category) IN (('parent_in_law','child_in_law'),('child_in_law','parent_in_law')) THEN 'PARENT_IN_LAW_OF'
 WHEN (a.category,b.category) IN (('step_parent','step_child'),('step_child','step_parent')) THEN 'STEPPARENT_OF'
 WHEN a.category=b.category THEN CASE a.category WHEN 'partner' THEN 'PARTNER_OF' WHEN 'sibling_in_law' THEN 'SIBLING_IN_LAW_OF'
 WHEN 'spouse' THEN 'SPOUSE_OF' WHEN 'sibling' THEN 'SIBLING_OF'
 WHEN 'cousin' THEN 'COUSIN_OF' WHEN 'coworker' THEN 'COWORKER_OF' ELSE 'CONTACT_RELATION' END ELSE 'CONTACT_RELATION' END pred,
 a.category AS first_category FROM roles c LEFT JOIN graph_contact_roles a ON a.label=c.left_role LEFT JOIN graph_contact_roles b ON b.label=c.right_role
), pairs AS (
 SELECT o.*,CASE WHEN pred IN ('PARENT_OF','GRANDPARENT_OF','AUNT_OR_UNCLE_OF','PARENT_IN_LAW_OF','STEPPARENT_OF') THEN first_category IN ('child','grandchild','niece_nephew','child_in_law','step_child')
 WHEN pred IN ('SPOUSE_OF','SIBLING_OF','COUSIN_OF','COWORKER_OF','SIBLING_IN_LAW_OF','PARTNER_OF') THEN l>r ELSE false END flip FROM oriented o
)
SELECT pred,CASE WHEN flip THEN r ELSE l END,CASE WHEN flip THEN l ELSE r END,
    CASE WHEN flip THEN right_role ELSE left_role END,CASE WHEN flip THEN left_role ELSE right_role END FROM pairs
$$;
