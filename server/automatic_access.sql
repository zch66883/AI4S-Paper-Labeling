-- Apply after schema.sql, or once to an existing 2.2 database, in one transaction.
-- Existing workspace boundaries stay intact. Future formal imports opt in by default.
SET LOCAL lock_timeout = '2s';
ALTER TABLE workspaces ADD COLUMN IF NOT EXISTS share_with_devices boolean NOT NULL DEFAULT false;
ALTER TABLE workspaces ALTER COLUMN share_with_devices SET DEFAULT true;
ALTER TABLE credentials ADD COLUMN IF NOT EXISTS follow_new boolean NOT NULL DEFAULT true;

-- Live joins keep revocation effective without copying any credential. Prefer the
-- original per-workspace token whenever the device already has a direct grant.
CREATE OR REPLACE VIEW automatic_access AS
SELECT c.fingerprint, c.device, w.name AS ws
FROM credentials c
JOIN workspaces source ON source.name = c.ws AND NOT source.synthetic
JOIN workspaces w ON w.share_with_devices AND w.enabled AND NOT w.synthetic
WHERE c.follow_new AND NOT EXISTS (
    SELECT 1 FROM credentials direct WHERE direct.ws = w.name AND direct.device = c.device
);
GRANT SELECT ON automatic_access TO ai4s_worker;
