"""Non-production end-to-end checks. Creates and removes exactly one random synthetic workspace."""
import concurrent.futures as cf
from contextlib import contextmanager
from pathlib import Path
import json
import secrets
import sys
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
import uuid
from psycopg.types.json import Jsonb
from common import sha,dump,manifest,identity,CONFIG
from monitor import initial
from import_snapshot import join_db

def demand(value,message='check failed'):
    if not value:raise RuntimeError(message)

@contextmanager
def fixture(q,n,width=1):
    w='qa-'+uuid.uuid4().hex
    tokens=[secrets.token_urlsafe(32) for i in range(n)]
    rows={f'{i:03d}': [dict(id=(i-1)*width+j+1,extra='sample_title',**(
          {'abstract':'synthetic input '*96} if j else {})) for j in range(width)] for i in range(1,n+1)}
    data={b:b''.join(map(dump,records)) for b,records in rows.items()}
    raw=dump(dict(year=w,count=n*width,size=CONFIG['batch_size'],layout='qa',
          batches={b:dict(first=(int(b)-1)*width+1,stride=1,count=width,bytes=len(d),sha256=sha(d)) for b,d in data.items()}))
    m=manifest(w,raw)
    sid=identity(m)
    s=initial(m)
    q.execute("""insert into workspaces(name,manifest,identity,revision,ledger,synthetic,enabled)
               values (%s,%s,%s,'test',%s,true,true)""",(w,raw,sid,dump(s)))
    for i,(b,d) in enumerate(data.items()):
        q.execute('insert into credentials values(%s,%s,%s)',(sha(tokens[i].encode()),w,f'test-{i}'))
        q.execute('insert into batches values(%s,%s,%s,%s,%s)',(w,b,d,sha(d),Jsonb([r['id'] for r in rows[b]])))
        q.execute('insert into tasks(ws,batch,t) values(%s,%s,%s)',(w,b,Jsonb(s['tasks'][b])))
    q.commit()
    try: yield w,sid,tokens
    finally:
        q.rollback()
        demand(q.execute("delete from workspaces where name=%s and synthetic and revision='test'",(w,)).rowcount==1)
        q.commit()

def test(q,w,sid,tokens,base='http://api:8000/'):
    n=len(tokens)
    def request(action,idx=0,expected=200,**body):
        req=Request(base+'v1/'+w+'/'+action,data=dump(dict(identity=sid,**body)) if body else None,
            headers={'Authorization':'Bearer '+tokens[idx],'Content-Type':'application/json'})
        try:
            with build_opener(ProxyHandler({})).open(req,timeout=25) as resp:
                raw=resp.read()
                demand(resp.status==expected,action+' unexpected success')
                return json.loads(raw)
        except HTTPError as exc:
            demand(exc.code==expected,action+' HTTP '+str(exc.code)+' expected '+str(expected))
    def receive(i,**kw):
        return request('claim',i,count=1,request_id=uuid.uuid4().hex,**kw)
    def ticket(t):
        return {k:t[k] for k in ['batch','claim']}
    def result(t):
        return dict(ticket=ticket(t),items=[dict(id=int(t['batch']),fixed=[],dynamic=[])],
             usage=dict(input_tokens=20,output_tokens=4),calls=1,seconds=2)
    def many(fn,seq):
        with cf.ThreadPoolExecutor(max_workers=12) as pool:
            return list(pool.map(fn,seq))
    demand(request('snapshot')['device']=='test-0')
    key=uuid.uuid4().hex
    a=many(lambda _:request('claim',request_id=key,count=1),range(8))
    demand(all(v==a[0] for v in a))
    request('claim',count=2,request_id=key,expected=409)
    ts=[a[0][0]]+[v[0] for v in many(receive,range(1,n))]
    demand(len(set(t['batch'] for t in ts))==n)
    demand(len(set(t['claim'] for t in ts))==n)
    demand(not receive(0))
    print('Unique claimed:',n,'devices, 12 concurrent clients; 8 concurrent identical requests deduplicated')
    t=ts[0]
    demand(request('batch',ticket=ticket(t))['id']==int(t['batch']))
    request('batch',1,409,ticket=ticket(t))
    request('finish',1,409,**result(t))
    request('finish',0,422,ticket=ticket(t),items=[dict(id=-1,fixed=[],dynamic=[])])
    demand(t['batch'] in request('heartbeat',tickets=[ticket(t)])['renewed'])
    q.execute("""update tasks set t=jsonb_set(t,'{until}','1') where ws=%s and batch=%s""",(w,t['batch']))
    q.commit()
    demand(request('finish',**result(t))['status']=='stale')
    # A first expiry is pending at the end of the queue. Other normal tickets are active.
    demand(not receive(0))
    demand(q.execute("select state from tasks where ws=%s and batch=%s",(w,t["batch"])).fetchone()[0]=="pending")
    # Complete the other normal tickets before a retry is allowed.
    many(lambda j:request("finish",j,**result(ts[j])),range(1,n))
    ts[0]=receive(0)[0]
    demand(ts[0]['claim']!=t['claim'])
    request('finish',0,409,**result(t))
    demand(not request('heartbeat',tickets=[ticket(t)])['renewed'])
    print('Ownership, invalid ID, renewal, expiry, explicit retry and stale write rejection passed')
    def settle(i):
        return request('finish',i,**result(ts[i]))['status']
    outcomes=many(settle,list(range(n))+[0]*8)
    demand(set(outcomes)=={'done'})
    conflict=result(ts[0])
    conflict['usage']['input_tokens']+=1
    request('finish',0,409,**conflict)
    counts=q.execute("""select count(*),sum((entry#>>'{usage,input_tokens}')::int) from attempts where ws=%s""",(w,)).fetchone()
    demand(counts==(n,n*20))
    demand(q.execute("select count(*) from results where ws=%s",(w,)).fetchone()[0]==n)
    demand(q.execute("select count(*) from tasks where ws=%s and state='done'",(w,)).fetchone()[0]==n)
    print('Unique settled:',n,'and 8 repeated reports, no duplicate charges')
    target=ts[0]
    repl=receive(1,replacement=[target['batch'],target['claim']])[0]
    for _ in range(2):
        demand(request('finish',1,ticket=ticket(repl),error='simulated_failure')['status']=='pending')
    demand(q.execute('select count(*) from results where ws=%s',(w,)).fetchone()[0]==n)
    second = receive(0)[0]
    demand(second["batch"]==target["batch"] and second["failures"]==1)
    demand(request("finish",ticket=ticket(second),error="simulated_failure")["status"]=="error")
    eligible = {second["batch"]:second["claim"]}
    demand(not receive(0,eligible=eligible))  # Old clients include this automatically.
    demand(not receive(1))
    demand(not receive(0,errors_only=True,eligible={target["batch"]:target["claim"]}))
    request("claim",count=1,request_id=uuid.uuid4().hex,errors_only="true",eligible=eligible,expected=422)
    request("claim",count=1,request_id=uuid.uuid4().hex,errors_only=True,eligible=eligible,
            replacement=[target["batch"],target["claim"]],expected=422)
    key=uuid.uuid4().hex
    demand(not request("claim",count=1,request_id=key,eligible=eligible))
    demand(not request("claim",count=1,request_id=key,eligible=eligible,errors_only=False))
    request("claim",count=1,request_id=key,eligible=eligible,errors_only=True,expected=409)
    # Two Macs retry the same frozen claim. Only one can win and a new
    # failure must not be eligible again under either original request.
    red = many(lambda i:receive(i,errors_only=True,eligible=eligible),[0,1])
    demand(sum(map(len,red))==1)
    idx=0 if red[0] else 1
    retry=red[idx][0]
    demand(retry["batch"]==second["batch"] and retry["failures"]==2)
    demand(request("finish",idx,ticket=ticket(retry),error="again")["status"]=="error")
    demand(not receive(1-idx,errors_only=True,eligible=eligible))
    demand(not receive(0))
    demand(q.execute("SELECT (t->>'failures')::int FROM tasks WHERE ws=%s AND batch=%s",
                     (w,retry["batch"])).fetchone()[0]==3)
    demand(q.execute("SELECT count(*) FROM results WHERE ws=%s",(w,)).fetchone()[0]==n)
    print("Shared failure count, legacy exclusion, request replay and exclusive opt-in retry passed")
    demand(not q.execute('select 1 from progress where name=%s',(w,)).fetchone())
    print('Failed replacement retained original result; synthetic rows excluded from dashboard')
    q.execute('update workspaces set enabled=false where name=%s and synthetic',(w,));q.commit()
    request('claim',count=1,request_id=uuid.uuid4().hex,expected=409)
    print('Read-only gate verified')

if __name__=='__main__':
    with join_db() as q:
        with fixture(q,100) as values:test(q,*values)
    print('Temporary workspace and test credentials removed')
