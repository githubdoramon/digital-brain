-- Existing connections were required to use the Digital Brain sign-in email.
ALTER TABLE google_calendar_connections ADD COLUMN connected_email TEXT;
UPDATE google_calendar_connections SET connected_email = user_email;
ALTER TABLE google_calendar_connections ALTER COLUMN connected_email SET NOT NULL;
ALTER TABLE google_calendar_connections DROP CONSTRAINT google_calendar_connections_pkey;
ALTER TABLE google_calendar_connections ADD PRIMARY KEY (user_email, connected_email);
