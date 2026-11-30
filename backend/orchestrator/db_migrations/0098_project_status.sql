-- Existing projects were treated as ongoing work. Archiving remains independent.
ALTER TABLE intelligence_projects ADD COLUMN status TEXT NOT NULL DEFAULT 'ongoing'
    CHECK (status IN ('planned', 'ongoing', 'done', 'cancelled'));
ALTER TABLE intelligence_projects ALTER COLUMN status SET DEFAULT 'planned';
