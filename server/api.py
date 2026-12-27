"""Database scheduler. No Git transport or dashboard work in the claim path."""
import base64
from contextlib import asynccontextmanager, contextmanager
import json
from pathlib import Path
import threading
import time
import uuid

from fastapi import FastAPI, Depends, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from psycopg import Error
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from board import dashboard_rows, effective_state
from common import CONFIG, sha
import ingest
from validate import REPAIR_LIMIT, encode, validate

TTL=CONFIG['lease_seconds']
def pool(name,n):
    return ConnectionPool('',kwargs={'host':'db','dbname':'ai4s','user':'ai4s_'+name,
        'password':Path('/run/secrets/'+name).read_text().strip(),'connect_timeout':5,
        'row_factory':dict_row},min_size=1,max_size=n,timeout=6,open=False,
        check=ConnectionPool.check_connection)

workers,readers=pool('worker',5),pool('viewer',2)
publishers=pool('ingest',2) if Path('/run/secrets/ingest').is_file() else None
@asynccontextmanager
async def lifespan(application):
    workers.open(wait=True,timeout=15)
    readers.open(wait=True,timeout=15)
    try:
        with workers.connection() as db:
            migrations = db.execute(
                """SELECT to_regclass('public.ingest_blocks') IS NOT NULL AS ready,
                          to_regclass('public.ingest_device_access') IS NOT NULL AS devices,
                          to_regprocedure('public.ingest_matches(text,jsonb)') IS NOT NULL AS matches""").fetchone()
            application.state.appends = migrations["ready"]
        if publishers:
            if not application.state.appends or not migrations["devices"] or not migrations["matches"]:
                raise RuntimeError("Apply ingest.sql before enabling uploads")
            publishers.open(wait=True,timeout=15)
        yield
    finally:
        if publishers:
            publishers.close()
        readers.close()
        workers.close()

app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
app.add_middleware(GZipMiddleware,minimum_size=1024,compresslevel=3)

@app.middleware('http')
async def guard(request: Request,call_next):
    if request.method=='POST':
        s=request.headers.get('content-length','')
        if not s.isdecimal() or len(s)>8 or int(s)>4*1024**2:
            return Response(status_code=413)
    r=await call_next(request)
    r.headers['Cache-Control']='no-store'
    r.headers['X-Content-Type-Options']='nosniff'
    r.headers['Content-Security-Policy']="default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
    return r

@app.exception_handler(PoolTimeout)
@app.exception_handler(Error)
async def unavailable(request,exc):
    return JSONResponse({'detail':'database unavailable'},status_code=503)

@app.get('/health')
def health():
    with readers.connection() as db:
        db.execute('select 1').fetchone()
    return {'ok':True}

cache_lock = threading.Lock()
cache = {}


@app.get('/api/progress')
def progress(blocks_only: bool = False):
    # Keep the Mac client response independent of the compact browser response.
    with cache_lock:
        expires, data = cache.get(blocks_only, (0, None))
        if time.monotonic() >= expires:
            with readers.connection() as db:
                if blocks_only:
                    rows = db.execute("""
                        SELECT name, blocks,
                               floor(extract(epoch FROM statement_timestamp()))::bigint AS server_time
                        FROM progress ORDER BY name DESC
                    """).fetchall()
                    data = {"workspaces": dashboard_rows(rows)}
                else:
                    rows = db.execute("SELECT * FROM progress ORDER BY name DESC").fetchall()
                    at = now(db)
                    # Project expired leases here too, including for older Mac clients.
                    for row in rows:
                        for block in row["blocks"] or ():
                            state = effective_state(block, at)
                            if state != block["state"]:
                                block.update(state=state, device=None, started=None, until=None, failures=None)
                    data = {"workspaces": rows, "at": at}
            cache[blocks_only] = (time.monotonic() + 10, data)
        return data


def check(ok,code,reason):
    if not ok:raise HTTPException(code,reason)

def fingerprint(authorization:str=Header(default='',max_length=256)):
    check(authorization.startswith('Bearer ') and len(authorization)>38,401,'credential required')
    return sha(authorization[7:].encode())

def now(db):
    return db.execute("select floor(extract(epoch from clock_timestamp()))::bigint as n").fetchone()['n']

def digest(obj):
    data = obj.model_dump(mode='json')
    # Keep normal requests replayable across the upgrade, including old eligible lists.
    if data.get("errors_only") is False:
        del data["errors_only"]
    if data.get("max_batch") is None:
        data.pop("max_batch", None)
    return sha(json.dumps(data,sort_keys=True,allow_nan=False,separators=(',',':')).encode())

def commit_upload(key, ws, upload_id, body, relay, manual):
    result = ingest.publish(publishers, key, ws, upload_id, body, relay=relay, manual=manual)
    # A slow dashboard read must never block the asynchronous API event loop.
    with cache_lock:
        cache.clear()
    return result


@app.post('/v1/ingest/{ws}/known')
async def lookup_ids(ws:str, request:Request, key=Depends(fingerprint)):
    check(publishers is not None, 503, "uploads disabled")
    check(request.headers.get('content-type', '').split(';')[0].strip().lower() == 'application/json',
          415, 'expected application/json')
    check(ingest.SLOTS.acquire(blocking=False), 429, "upload busy")
    try:
        return await run_in_threadpool(ingest.known_ids, publishers, key, ws, await request.body())
    finally:
        ingest.SLOTS.release()


@app.post('/v1/ingest/{ws}/blocks')
@app.post('/v1/ingest/{ws}/append')
async def upload(ws:str, request:Request, manual:bool=False, key=Depends(fingerprint)):
    check(publishers is not None, 503, "uploads disabled")
    check(request.headers.get('content-type', '').split(';')[0].strip().lower() == 'application/x-ndjson',
          415, 'expected application/x-ndjson')
    check(ingest.SLOTS.acquire(blocking=False), 429, "upload busy")
    try:
        body = await request.body()
        return await run_in_threadpool(commit_upload, key, ws, request.headers.get('idempotency-key', ''),
                                       body, request.url.path.endswith("/append"), manual)
    finally:
        ingest.SLOTS.release()

@app.get('/v1/access')
def workspace_access(key=Depends(fingerprint), updates:bool=False):
    """Only additional grants for this token. Never expose other tokens or their digests."""
    with workers.connection() as db:
        row = db.execute("""SELECT device, ARRAY(
            SELECT ws FROM automatic_access WHERE fingerprint=c.fingerprint ORDER BY ws DESC
        ) AS workspaces FROM credentials c WHERE fingerprint=%s""", (key,)).fetchone()
        check(row, 403, 'invalid credential')
        if updates and app.state.appends:
            # Head numbers only. Each snapshot and claim separately authenticates
            # the target workspace with its own direct or automatic credential.
            rows = db.execute("""SELECT i.ws,max(i.batch::int) AS last FROM ingest_blocks i
                JOIN workspaces w ON w.name=i.ws AND w.enabled
                WHERE i.ws=ANY(%s::text[]) OR i.ws IN (
                    SELECT ws FROM credentials WHERE device=%s)
                GROUP BY i.ws""", (row["workspaces"],row["device"])).fetchall()
            row["heads"] = {r["ws"]:r["last"] for r in rows}
        return row


@contextmanager
def access(ws,key,identity=None):
    with workers.connection() as db:
        a=db.execute("""select w.identity, w.enabled,c.device from workspaces w
            join (select fingerprint,ws,device from credentials
                  union all select fingerprint,ws,device from automatic_access) c
            on w.name=c.ws where w.name=%s and c.fingerprint=%s""",(ws,key)).fetchone()
        check(a,403,'invalid credential')
        check(a['enabled'],409,'workspace is read-only')
        if identity is not None:check(identity==a['identity'],409,'workspace version mismatch')
        yield db,a['device']

def unsupported(request, manifest):
    if request.headers.get("x-ai4s-subbatches") == "1":
        return []
    return json.loads(manifest).get("needs_subbatches", [])


@app.get('/v1/{ws}/snapshot')
def snapshot(ws:str,request:Request,key=Depends(fingerprint)):
    with access(ws,key) as (db,device):
        # One statement so readers cannot mix an old manifest with a new queue.
        extend = app.state.appends and request.headers.get("x-ai4s-append") == "1"
        extra = """, (SELECT jsonb_agg(jsonb_build_object(
                    'batch',batch,'first',first_row,'count',nrows,'bytes',nbytes,'sha256',dig)
                    ORDER BY batch::int) FROM ingest_blocks
                    WHERE ws=w.name AND NOT created_workspace) AS additions""" if extend else ""
        snapshot = db.execute("""SELECT manifest,
            (SELECT jsonb_object_agg(batch,t) FROM tasks WHERE ws=w.name) AS tasks"""
            + extra + " FROM workspaces w WHERE name=%s", (ws,)).fetchone()
        data = dict(manifest=base64.b64encode(snapshot["manifest"]).decode(), device=device,
                    tasks=snapshot["tasks"] or {}, now=now(db))
        if extend:
            data["additions"] = snapshot["additions"] or []
        elif app.state.appends:
            base = json.loads(snapshot["manifest"])["batches"]
            data["tasks"] = {b:t for b,t in data["tasks"].items() if b in base}
        skipped = unsupported(request, snapshot["manifest"])
        if skipped:
            data["unsupported"] = skipped
        return data

class Message(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True,allow_inf_nan=False)
    identity:str=Field(pattern=r'^[0-9a-f]{64}$')

class Reserve(Message):
    request_id:str=Field(pattern=r'^[0-9a-f]{32}$')
    count:int=Field(ge=1,le=64)
    max_batch:int | None=Field(default=None,ge=1,le=2147483647,strict=True)
    eligible:dict[str,str]=Field(default_factory=dict)
    errors_only:bool=Field(default=False,strict=True)
    replacement:tuple[str,str] | None=None
    model_config=ConfigDict(strict=False,extra='forbid')

class Ticket(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    batch:str=Field(pattern=r'^[0-9]{3,10}$')
    claim:str=Field(pattern=r'^[0-9a-f]{32}$')

class Read(Message):
    ticket:Ticket

class Beat(Message):
    tickets:list[Ticket]=Field(max_length=128)

class Report(Read):
    items:list[dict] | None=Field(default=None,max_length=CONFIG['batch_size'])
    error:str | None=Field(default=None,min_length=1,max_length=256)
    usage:dict[str,int]=Field(default_factory=dict)
    # Two attempts per node of a binary split tree, including the repair pass.
    calls:int=Field(default=0,ge=0,le=4*(CONFIG["batch_size"]+REPAIR_LIMIT))
    seconds:float | None=Field(default=None,ge=0,le=1e7)

# An abrupt shutdown can leave no client to send a final report. Expiry and
# explicit returns must preserve exactly the same number of real failures.
RETURNS = {"quota_exhausted", "app_closed", "interrupted", "device_offline"}


def unfinished_task(t, n, reason):
    # Keep the ticket for idempotent replay. An interrupted manual retry stays
    # in the pre-existing error queue, without charging another failure.
    failures = t.get("failures", 0) + int(reason not in RETURNS)
    task = dict(t, ended=n, reason=reason, failures=failures,
                status="pending" if failures < 2 else "error")
    task.pop("until", None)
    task.pop("requeued", None)
    if failures == 0:
        task["requeued"] = True
    return task


def expire(db,ws,n):
    stale=db.execute("""select batch,t from tasks where ws=%s and state='running'
         and (t->>'until')::bigint<=%s order by batch for update skip locked""",(ws,n)).fetchall()
    for r in stale:
        t=unfinished_task(r['t'], n, 'device_offline')
        db.execute('update tasks set t=%s where ws=%s and batch=%s',(Jsonb(t),ws,r['batch']))
    return [r['batch'] for r in stale]

@app.post('/v1/{ws}/claim')
def claim(ws:str,r:Reserve,request:Request,key=Depends(fingerprint)):
    check(not (r.errors_only and r.replacement),422,"incompatible claim modes")
    with access(ws,key,r.identity) as (db,device):
        args=(ws,device,r.request_id)
        created=db.execute("""insert into requests(ws,device,request,digest) values(%s,%s,%s,%s)
                              on conflict do nothing""",args+(digest(r),)).rowcount
        if not created:
            prior=db.execute('select digest,reply from requests where ws=%s and device=%s and request=%s',args).fetchone()
            check(prior['digest']==digest(r),409,'request id conflict')
            return prior['reply']
        # During a controlled reblock, leave heartbeat/finish and replay available.
        if not db.execute("SELECT pg_try_advisory_xact_lock_shared(300,hashtext(%s)) AS ok",
                          (ws,)).fetchone()["ok"]:
            db.execute("UPDATE requests SET reply='[]' WHERE ws=%s AND device=%s AND request=%s",args)
            return []
        version = db.execute("SELECT identity,manifest FROM workspaces WHERE name=%s",(ws,)).fetchone()
        check(r.identity == version["identity"],409,"workspace version mismatch")
        # Never lease a batch published after the client's authenticated snapshot.
        # Old clients only understand the original, immutable base manifest.
        ceiling = r.max_batch or len(json.loads(version["manifest"])["batches"])
        # Older clients can safely keep processing the smaller, single-call jobs.
        skip = unsupported(request, version["manifest"])
        n=now(db)
        expire(db,ws,n)
        if r.replacement:
            b,old=r.replacement
            check(b.isascii() and b.isdigit() and len(b) <= 10 and int(b) <= ceiling
                  and b not in skip,409,"client update required")
            rows=db.execute("""select batch,t from tasks where ws=%s and batch=%s and state='done'
                and t->>'claim'=%s for update skip locked""",(ws,b,old)).fetchall()
            check(len(rows)==1,409,'replacement target changed')
        elif r.errors_only:
            # Older clients send eligible automatically. Only an explicit retry
            # may claim errors, and only while the original claim is unchanged.
            rows = db.execute("""
                SELECT batch,t FROM tasks
                WHERE ws=%s AND batch::int<=%s AND batch <> ALL(%s::text[]) AND state='error'
                  AND (%s::jsonb ->> batch)=t->>'claim'
                ORDER BY (t->>'ended')::bigint NULLS LAST, batch::int
                LIMIT %s FOR UPDATE SKIP LOCKED
            """, (ws,ceiling,skip,Jsonb(r.eligible),r.count)).fetchall()
        else:
            # Keep new work and retries in separate rounds. A late failure may still
            # be reported by another Mac, so normal claims must also have finished.
            rows = db.execute("""
                SELECT batch,t FROM tasks
                WHERE ws=%s AND batch::int<=%s AND batch <> ALL(%s::text[]) AND state='pending'
                  AND coalesce((t->>'failures')::int,0)=0 AND NOT (t ? 'requeued')
                ORDER BY batch::int LIMIT %s FOR UPDATE SKIP LOCKED
            """, (ws,ceiling,skip,r.count)).fetchall()
            if not rows:
                rows = db.execute("""
                    SELECT batch,t FROM tasks
                    WHERE ws=%s AND batch::int<=%s AND batch <> ALL(%s::text[])
                      AND state='pending' AND ((t->>'failures')::int=1 OR t ? 'requeued')
                      AND NOT EXISTS (
                        SELECT 1 FROM tasks fresh
                        WHERE fresh.ws=%s AND fresh.batch::int<=%s AND fresh.state IN ('pending','running')
                          AND fresh.batch <> ALL(%s::text[])
                          AND coalesce((fresh.t->>'failures')::int,0)=0 AND NOT (fresh.t ? 'requeued')
                      )
                    ORDER BY (t->>'ended')::bigint NULLS LAST, batch::int
                    LIMIT %s FOR UPDATE SKIP LOCKED
                """, (ws,ceiling,skip,ws,2147483647 if r.max_batch else ceiling,skip,r.count)).fetchall()
        tickets=[]
        for row in rows:
            prior = row["t"]
            # Imported errors predate this counter. They stay red until a successful retry.
            failures = prior.get("failures", 2 if prior["status"] == "error" else 0)
            t = dict(count=prior["count"], status="running", device=device, started=n,
                     until=n+TTL, claim=uuid.uuid4().hex, failures=failures)
            if prior.get("requeued"):
                t["requeued"] = True
            db.execute('update tasks set t=%s where ws=%s and batch=%s',(Jsonb(t),ws,row['batch']))
            tickets.append(dict(batch=row['batch'],**t))
        db.execute('update requests set reply=%s where ws=%s and device=%s and request=%s',(Jsonb(tickets),*args))
        return tickets

def owned(t,x,device):
    return t and t.get('claim')==x.claim and t.get('device')==device

@app.post('/v1/{ws}/batch')
def batch(ws:str,r:Read,key=Depends(fingerprint)):
    with access(ws,key,r.identity) as (db,device):
        row=db.execute("""select b.body,b.dig from batches b join tasks q using(ws,batch)
           where ws=%s and batch=%s and state='running' and t->>'claim'=%s and t->>'device'=%s
             and (t->>'until')::bigint>extract(epoch from clock_timestamp())""",
             (ws,r.ticket.batch,r.ticket.claim,device)).fetchone()
        check(row,409,'stale')
        return Response(row['body'],media_type='application/x-ndjson',headers={'X-Content-SHA256':row['dig']})

@app.post('/v1/{ws}/heartbeat')
def beat(ws:str,r:Beat,key=Depends(fingerprint)):
    with access(ws,key,r.identity) as (db,device):
        renewed={}
        for x in sorted(r.tickets,key=lambda t:t.batch):
            row=db.execute("""select t from tasks where ws=%s and batch=%s and state='running'
                and t->>'claim'=%s and t->>'device'=%s for update""",(ws,x.batch,x.claim,device)).fetchone()
            n=now(db)
            if row and row['t']['until']>n:
                db.execute("update tasks set t=jsonb_set(t,'{until}',to_jsonb(%s::bigint)) where ws=%s and batch=%s",
                           (n+TTL,ws,x.batch))
                renewed[x.batch]=n+TTL
        return dict(renewed=renewed,expired=expire(db,ws,now(db)))

@app.post('/v1/{ws}/finish')
def finish(ws:str,r:Report,key=Depends(fingerprint)):
    x=r.ticket
    b=x.batch
    check((r.items is None)!=(r.error is None),422,'provide items or error')
    check(all(k in ('input_tokens','cached_input_tokens','output_tokens','reasoning_output_tokens')
              and 0<=v<10**12 for k,v in r.usage.items()),422,'bad usage')
    with access(ws,key,r.identity) as (db,device):
        sig=digest(r)
        if r.items is not None:
            row=db.execute('select ids from batches where ws=%s and batch=%s',(ws,b)).fetchone()
            check(row,409,'stale')
            try:
                body=encode(r.items)
                validate(body,row['ids'])
            except (TypeError,ValueError,RecursionError):
                raise HTTPException(422,'invalid paper results')
        row=db.execute('select t from tasks where ws=%s and batch=%s for update',(ws,b)).fetchone()
        check(row, 409, "stale")
        t = row["t"]
        if not owned(t,x,device) or t["status"] != "running":
            prior = db.execute("""SELECT digest,entry FROM attempts
                                  WHERE ws=%s AND batch=%s AND claim=%s""", (ws,b,x.claim)).fetchone()
            check(prior and prior["digest"] == sig and prior["entry"]["device"] == device,
                  409, "stale or conflicting submission")
            return {"status":prior["entry"]["status"]}
        n = now(db)
        if t["until"] <= n:
            db.execute("UPDATE tasks SET t=%s WHERE ws=%s AND batch=%s",
                       (Jsonb(unfinished_task(t,n,"device_offline")), ws,b))
            return {"status":"stale"}
        if r.error:
            end = unfinished_task(t,n,r.error)
        else:
            end = dict(t, ended=n, status="done", sha256=sha(body))
            end.pop("until")
            end.pop("failures",None)
            end.pop("requeued",None)
        info=dict(batch=b,usage=r.usage,calls=r.calls,seconds=r.seconds,model=CONFIG['model'],effort=CONFIG['effort'],**end)
        db.execute('insert into attempts(ws,batch,claim,entry,digest) values(%s,%s,%s,%s,%s)',(ws,b,x.claim,Jsonb(info),sig))
        if not r.error:
            db.execute('insert into results values(%s,%s,%s,%s,%s)',(ws,b,x.claim,body,end['sha256']))
        db.execute('update tasks set t=%s where ws=%s and batch=%s',(Jsonb(end),ws,b))
        return {'status':end['status']}

app.mount('/',StaticFiles(directory=Path(__file__).with_name('web'),html=True))
