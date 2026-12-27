-- Empty databases only. Then apply automatic_access.sql and ingest.sql, each in a transaction.
REVOKE ALL ON DATABASE ai4s FROM PUBLIC;
GRANT CONNECT ON DATABASE ai4s TO ai4s_worker, ai4s_viewer;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ai4s_worker, ai4s_viewer;
ALTER ROLE ai4s_viewer SET default_transaction_read_only=on;
ALTER ROLE ai4s_worker SET lock_timeout='4s';
ALTER ROLE ai4s_worker SET statement_timeout='10s';
ALTER ROLE ai4s_viewer SET statement_timeout='4s';
CREATE TABLE workspaces (
  name text PRIMARY KEY, manifest bytea NOT NULL, identity text NOT NULL,
  revision text NOT NULL, ledger bytea NOT NULL, enabled boolean NOT NULL DEFAULT false,
  synthetic boolean NOT NULL DEFAULT false, imported_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE batches(
  ws text REFERENCES workspaces ON DELETE CASCADE, batch text NOT NULL, body bytea NOT NULL,
  dig text NOT NULL, ids jsonb NOT NULL, PRIMARY KEY(ws,batch),
  CHECK (encode(sha256(body),'hex')=dig)
);
CREATE TABLE tasks(
  ws text NOT NULL, batch text NOT NULL, t jsonb NOT NULL,
  state text GENERATED ALWAYS AS (t->>'status') STORED NOT NULL,
  PRIMARY KEY(ws,batch), FOREIGN KEY(ws,batch) REFERENCES batches ON DELETE CASCADE,
  CHECK(state IN ('pending','running','done','error')),
  CHECK(state='pending' OR (t ?& array['claim','device','started'])),
  CHECK(state!='running' OR jsonb_typeof(t->'until') IS NOT DISTINCT FROM 'number')
);
CREATE INDEX queue ON tasks(ws,state,batch);
CREATE UNIQUE INDEX unique_ticket ON tasks(ws,(t->>'claim')) WHERE state!='pending';
CREATE TABLE attempts(
  ws text NOT NULL, batch text NOT NULL, claim text NOT NULL, entry jsonb NOT NULL,
  digest text, source bytea, PRIMARY KEY(ws,claim),
  FOREIGN KEY(ws,batch) REFERENCES batches ON DELETE CASCADE,
  CHECK(claim=entry->>'claim' AND batch=entry->>'batch')
);
CREATE TABLE results(
  ws text NOT NULL, batch text NOT NULL, claim text NOT NULL, body bytea NOT NULL,
  dig text NOT NULL, PRIMARY KEY(ws,batch,claim), FOREIGN KEY(ws,claim) REFERENCES attempts ON DELETE CASCADE,
  CHECK(encode(sha256(body),'hex')=dig)
);
CREATE TABLE credentials(
  fingerprint text PRIMARY KEY, ws text REFERENCES workspaces ON DELETE CASCADE,
  device text NOT NULL, UNIQUE(ws,device)
);
CREATE TABLE requests(
  ws text REFERENCES workspaces ON DELETE CASCADE, device text NOT NULL, request uuid NOT NULL,
  digest text NOT NULL, reply jsonb, PRIMARY KEY(ws,device,request)
);
CREATE VIEW progress AS
SELECT w.name,w.enabled,w.revision,w.imported_at,
  (convert_from(w.ledger,'UTF8')::jsonb ->>'updated')::bigint AS snapshot_time,
  (SELECT jsonb_agg(jsonb_build_object('batch',batch,'count',t->'count','state',state,
     'failures',CASE WHEN state='running' THEN coalesce((t->>'failures')::integer,0) END,
     'device',CASE WHEN state='running' THEN t->>'device' END,
     'started',CASE WHEN state='running' THEN t->'started' END,
     'until',CASE WHEN state='running' THEN t->'until' END) ORDER BY batch::bigint)
    FROM tasks WHERE ws=w.name) AS blocks,
  (SELECT jsonb_build_object('attempts',count(*),
    'input',coalesce(sum((entry#>>'{usage,input_tokens}')::bigint),0),
    'output',coalesce(sum((entry#>>'{usage,output_tokens}')::bigint),0),
    'missing',count(*) FILTER(WHERE entry#>>'{usage,input_tokens}' IS NULL OR entry#>>'{usage,output_tokens}' IS NULL))
   FROM attempts WHERE ws=w.name AND coalesce(entry->>'reason','')!='expired_without_report') AS usage
FROM workspaces w WHERE NOT w.synthetic;
GRANT SELECT ON progress TO ai4s_viewer;
GRANT SELECT(name,manifest,identity,enabled) ON workspaces TO ai4s_worker;
GRANT SELECT ON credentials,batches,tasks,attempts,requests TO ai4s_worker;
GRANT UPDATE(t) ON tasks TO ai4s_worker;
GRANT INSERT ON results,attempts,requests TO ai4s_worker;
GRANT UPDATE(reply) ON requests TO ai4s_worker;
