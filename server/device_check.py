"""An ephemeral test credential is only sent through a private SSH pipe to tests/db_device.py."""
import json
import sys
import select
from check import fixture,demand
from import_snapshot import join_db
with join_db() as db:
    with fixture(db,4,width=500) as (w,sid,tokens):
        print(json.dumps({'name':w,'device':'test-0','token':tokens[0]}),flush=True)
        if not select.select([sys.stdin],[],[],150)[0] or sys.stdin.readline().strip()!='verified':
            raise RuntimeError('device test interrupted')
        row=db.execute("select count(*),sum((t->>'count')::integer) from tasks where ws=%s and state='done'",(w,)).fetchone()
        demand(row==(4,2000),'incomplete reports')
        demand(db.execute("select count(*) from results where ws=%s",(w,)).fetchone()[0]==4)
        demand(db.execute("select count(*) from attempts where ws=%s",(w,)).fetchone()[0]==4)
print('Device reports verified. Temporary data removed.')
