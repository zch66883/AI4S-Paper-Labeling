"""One atomic import. A nonempty workspace is never overwritten or activated."""
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path
import psycopg
from psycopg.types.json import Jsonb
from common import manifest,identity,require,sha,marker,state_path,result_path,workspace
from validate import inputs,validate
from monitor import inspect

def join_db():
    return psycopg.connect(host='db', dbname='ai4s',user='postgres',
        password=Path('/run/secrets/db').read_text().strip(),connect_timeout=8)

def read_snapshot(q, name, src):
    md=f'data/{name}/manifest.json'
    seen=set()
    other={}
    with tarfile.open(fileobj=src,mode='r|gz') as tf:
        for obj in tf:
            path=obj.name
            require(obj.isfile() and path not in seen and 0<obj.size<32*1024**2,'invalid entry')
            seen.add(path)
            if path not in ('revision',md,state_path(name)) and not path.startswith((
              f'data/{name}/',f'results/{name}/',f'monitor/usage/{name}/',f'monitor/errors/{name}/',f'monitor/locks/{name}/')):
                continue
            body=tf.extractfile(obj).read()
            if path.startswith(f'data/{name}/') and path!=md:
                require(re.fullmatch('[0-9]{3,}\\.jsonl',path.rsplit('/',1)[1]),'bad batch name')
                b=Path(path).stem
                q.execute('insert into incoming values (%s,%s)',(b,body))
            elif path.startswith(f'results/{name}/'):
                q.execute('insert into outgoing values (%s,%s)',(path,body))
            else:
                other[path]=body
    rev=other.pop('revision').decode()
    require(re.fullmatch('[a-f0-9]{40}',rev),'invalid revision')
    raw=other.pop(md)
    m=manifest(name,raw)
    ledger=other.pop(state_path(name))
    s=json.loads(ledger)
    expected=inspect(s,m)
    require(not any(t['status']=='running' for t in s['tasks'].values()),'active claims: do not import')
    require(q.execute('select count(*) from incoming').fetchone()[0]==len(m['batches']),'input count')
    q.execute('insert into workspaces(name,manifest,identity,revision,ledger) values(%s,%s,%s,%s,%s)',
              (name,raw,identity(m),rev,ledger))
    for b,info in m['batches'].items():
        data=q.execute('select body from incoming where batch=%s',(b,)).fetchone()[0]
        require(len(data)==info['bytes'],'length')
        ids=[i for i,_ in inputs(b,m,data)]
        q.execute('insert into batches values (%s,%s,%s,%s,%s)',(name,b,data,info['sha256'],Jsonb(ids)))
        q.execute('insert into tasks(ws,batch,t) values (%s,%s,%s)',(name,b,Jsonb(s['tasks'][b])))
    print('Verified input',m['count'],'papers in',len(m['batches']),'blocks',flush=True)
    for path,raw in expected.items():
        if path.startswith('monitor/'):
            require(other.pop(path)==raw,'marker mismatch')
    for path,body in other.items():
        entry=json.loads(body)
        b,c=entry['batch'],entry['claim']
        require(path==marker(name,'usage',b+'-'+c),'invalid usage path')
        q.execute('insert into attempts(ws,batch,claim,entry,source) values(%s,%s,%s,%s,%s)',(name,b,c,Jsonb(entry),body))
    for b,t in s['tasks'].items():
        if t['status']=='pending': continue
        row=q.execute('select entry from attempts where ws=%s and batch=%s and claim=%s',(name,b,t['claim'])).fetchone()
        if row:
            require(all(row[0].get(k)==v for k,v in t.items()),'attempt mismatch')
        else:
            require(t['status']=='error' and t.get('reason')=='device_offline','missing usage record')
        path=result_path(name,b)
        res=q.execute('delete from outgoing where path=%s returning body',(path,)).fetchone()
        if not res:
            require(t['status']!='done','missing result')
            continue
        data=res[0]
        digest=sha(data)
        claim=t['claim']
        if t['status']!='done':
            claim=q.execute("""select claim from attempts where ws=%s and batch=%s and entry->>'status'='done'
               and entry->>'sha256'=%s order by (entry->>'ended')::bigint desc limit 1""",(name,b,digest)).fetchone()[0]
        else:
            oid=hashlib.sha1(b'blob '+str(len(data)).encode()+bytes([0])+data).hexdigest()
            require(t['sha256']==digest and t['oid']==oid,'result digest mismatch')
        ids=q.execute('select ids from batches where ws=%s and batch=%s',(name,b)).fetchone()[0]
        validate(data,ids)
        q.execute('insert into results values (%s,%s,%s,%s,%s)',(name,b,claim,data,digest))
    require(not q.execute('select 1 from outgoing limit 1').fetchone(),'unexpected result')
    u=q.execute('select usage from progress where name=%s',(name,)).fetchone()[0]
    require(u==dict(attempts=s['attempts'],input=s['input_tokens'],output=s['output_tokens'],missing=s['missing_usage']),'usage mismatch')
    print(rev,name,s['totals'],u)

if __name__=='__main__':
    with join_db() as db:
        db.execute('create temp table incoming(batch text primary key,body bytea) on commit drop')
        db.execute('create temp table outgoing(path text primary key,body bytea) on commit drop')
        read_snapshot(db,workspace(sys.argv[1]),sys.stdin.buffer)
    print('Committed with distribution disabled.')
