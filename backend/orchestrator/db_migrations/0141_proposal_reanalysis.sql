ALTER TABLE brain.intelligence_proposals
    ADD COLUMN reanalysis_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN reanalysis_after timestamptz;
