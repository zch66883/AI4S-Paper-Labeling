"""Run only against a disposable synthetic server fixture, with no model CLI or production repository."""
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
from tempfile import TemporaryDirectory

root=Path(__file__).resolve().parents[1]
with TemporaryDirectory() as td:
    d=Path(td)
    for name in ['scripts','rules']:
        shutil.copytree(root/name,d/name)
    shutil.copyfile(root/'config.json',d/'config.json')
    code=ast.parse((root/'tests'/'offline.py').read_text())
    fake=next(ast.literal_eval(x.value) for x in code.body if isinstance(x,ast.Assign) and x.targets[0].id=='FAKE')
    (d/'codex').write_text(fake)
    (d/'codex').chmod(0o700)
    env=dict(PATH=str(d)+':/usr/bin:/bin',HOME=str(d),PYTHONDONTWRITEBYTECODE='1',LANG='en_US.UTF-8')
    (d/'.local').mkdir(mode=0o700)
    with sp.Popen(sys.argv[1:],stdin=sp.PIPE,stdout=sp.PIPE,text=True) as proc:
        try:
            meta=json.loads(proc.stdout.readline())
            name=meta.pop('name')
            assert re.fullmatch('qa-[a-f0-9]{32}',name)
            opt=d/'.local/database.json'
            opt.touch(mode=0o600)
            opt.write_text(json.dumps(dict(workspaces={name:meta})))
            def run(*args):
                return sp.check_output([sys.executable,'-B',*args],cwd=d,env=env,timeout=75).decode()
            rows=json.loads(run('scripts/monitor.py','--workspaces'))
            assert name not in {row['name'] for row in rows}, 'synthetic workspace exposed in dashboard'
            status=run('scripts/run.py','--workspace',name,'--device','test-0','--workers','4','--blocks','4','--execute')
            print(status.strip().splitlines()[-1],flush=True)
            assert not any((d/'.local').glob('inflight/*/ticket.json'))
            proc.stdin.write('verified\n')
            proc.stdin.flush()
            print(proc.stdout.read().strip())
            assert proc.wait(timeout=10)==0
        finally:
            proc.stdin.close()
