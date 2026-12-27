-- Run as the database administrator, in one transaction, after automatic_access.sql.
-- Only metadata is shared with the labeling role. No existing row is rewritten.
SET LOCAL lock_timeout='2s';
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='ai4s_ingest') THEN
    CREATE ROLE ai4s_ingest NOLOGIN;
  END IF;
END $$;
GRANT CONNECT ON DATABASE ai4s TO ai4s_ingest;
GRANT USAGE ON SCHEMA public TO ai4s_ingest;
ALTER ROLE ai4s_ingest SET lock_timeout='4s';
ALTER ROLE ai4s_ingest SET statement_timeout='10s';

CREATE TABLE IF NOT EXISTS ingest_uploaders (
  sender text PRIMARY KEY CHECK (sender ~ '^[A-Za-z0-9_-]{1,32}$'),
  fingerprint text UNIQUE NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
  workspaces text[] NOT NULL,
  all_years boolean NOT NULL DEFAULT false,
  CHECK (all_years OR cardinality(workspaces)>0)
);

-- A live grant, not a second copy of the device secret. Revoking a credential
-- removes both direct and inherited upload access, including receipt replay.
-- This optional opt-out affects uploads only and never changes a labeling grant.
CREATE TABLE IF NOT EXISTS ingest_paused (
  fingerprint text PRIMARY KEY REFERENCES credentials(fingerprint) ON DELETE CASCADE
);

CREATE OR REPLACE VIEW ingest_device_access AS
WITH active AS (
  SELECT c.fingerprint,c.device,c.ws,c.follow_new
  FROM credentials c
  JOIN workspaces source ON source.name=c.ws AND NOT source.synthetic
  WHERE NOT EXISTS (SELECT FROM ingest_paused p WHERE p.fingerprint=c.fingerprint)
)
SELECT fingerprint,device,ws,follow_new AS can_create FROM active
UNION ALL
SELECT a.fingerprint,a.device,a.ws,false
FROM automatic_access a JOIN active c ON c.fingerprint=a.fingerprint;
GRANT SELECT ON ingest_device_access TO ai4s_ingest;

-- The immutable base manifest still describes the original import. For a new
-- workspace the first upload is itself that import. Later blocks extend it.
CREATE TABLE IF NOT EXISTS ingest_blocks (
  ws text NOT NULL, batch text NOT NULL,
  sender text NOT NULL, upload_id text NOT NULL,
  dig text NOT NULL CHECK (dig ~ '^[0-9a-f]{64}$'),
  first_row bigint NOT NULL CHECK (first_row>0),
  nrows integer NOT NULL CHECK (nrows BETWEEN 1 AND 300),
  nbytes integer NOT NULL CHECK (nbytes BETWEEN 1 AND 4194304),
  created_workspace boolean NOT NULL,
  accepted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(ws,batch),
  UNIQUE(ws,sender,upload_id),
  UNIQUE(ws,dig),
  FOREIGN KEY(ws,batch) REFERENCES batches(ws,batch) ON DELETE CASCADE
);
GRANT SELECT ON ingest_uploaders,ingest_blocks TO ai4s_ingest;
GRANT SELECT(name,manifest,identity,enabled,synthetic) ON workspaces TO ai4s_ingest;
GRANT SELECT(ws,batch,dig) ON batches TO ai4s_ingest;
-- A Mac may restart with no local history, or a second Mac may have the same
-- crawl. Look up only the positions of the proposed IDs. This also covers
-- every pre-existing import, without duplicating or rewriting any papers.
CREATE INDEX IF NOT EXISTS ingest_batch_ids ON batches USING gin(ids jsonb_path_ops);
CREATE OR REPLACE FUNCTION public.ingest_matches(target text, candidates jsonb)
RETURNS SETOF bigint LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT c.ord FROM jsonb_array_elements(candidates) WITH ORDINALITY AS c(id,ord)
  WHERE EXISTS (
    SELECT FROM public.batches b
    WHERE b.ws = target AND b.ids @> jsonb_build_array(c.id)
  )
  ORDER BY c.ord
$$;
REVOKE ALL ON FUNCTION public.ingest_matches(text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.ingest_matches(text,jsonb) TO ai4s_ingest;
GRANT INSERT ON workspaces,batches,tasks,ingest_blocks TO ai4s_ingest;
GRANT SELECT(ws,batch,first_row,nrows,nbytes,dig,created_workspace) ON ingest_blocks TO ai4s_worker;
