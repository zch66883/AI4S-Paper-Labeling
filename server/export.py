"""Export only verified data at a fixed local Git commit. stdout is a tar.gz stream."""
import argparse
import hashlib
import io, gzip
from pathlib import Path
import subprocess as sp
import sys
import tarfile
import tempfile

def git(repo, *args, data=None):
    return sp.check_output(['git','-C',str(repo),'--no-lazy-fetch','-c','maintenance.auto=false',*args],input=data)

def export(rev, stores, out):
    commit=git('.', 'rev-parse','--verify',rev+'^{commit}').decode().strip()
    entries={}
    for row in git('.', 'ls-tree','-rz',commit,'--','data','results','monitor').split(b'\0'):
        if not row: continue
        head, name=row.split(b'\t',1)
        if not name.endswith((b'.json',b'.jsonl')): continue
        mode,kind,oid=head.split()
        if mode!=b'100644' or kind!=b'blob': raise ValueError('unexpected object')
        entries[name.decode()]=oid
    remaining=set(entries.values())
    owners={}
    with tempfile.TemporaryDirectory() as tmp:
        for repo in ['.',*stores]:
            ids=[o for o in remaining]
            for result in git(repo,'cat-file','--batch-check',data=b''.join(i+b'\n' for i in ids)).splitlines():
                fields=result.split()
                if fields[1]==b'blob':
                    owners[fields[0]]=repo
                    remaining.remove(fields[0])
        if remaining:
            git(tmp,'init','-q','--bare')
            git(tmp,'remote','add','origin','https://github.com/zch66883/AI4S-Paper-Labeling.git')
            git(tmp,'config','remote.origin.promisor','true')
            print('Downloading',len(remaining),'missing blobs', file=sys.stderr)
            for start in range(0,len(remaining),96):
                batch=sorted(remaining)[start:start+96]
                git(tmp,'fetch','-q','--no-auto-maintenance','--filter=blob:none','--no-write-fetch-head',
                    '--no-tags','origin',*map(bytes.decode,batch))
                owners.update({o:tmp for o in batch})
        processes={r:sp.Popen(['git','-C',str(r),'--no-lazy-fetch','cat-file','--batch'],
                stdin=sp.PIPE,stdout=sp.PIPE) for r in set(owners.values())}
        try:
            with gzip.GzipFile(fileobj=out,mode="wb",compresslevel=2) as z, tarfile.open(fileobj=z,mode="w|") as tf:
                def add(name,raw):
                    info=tarfile.TarInfo(name)
                    info.size=len(raw)
                    info.mode=0o600
                    tf.addfile(info,io.BytesIO(raw))
                add('revision',commit.encode())
                for path,oid in entries.items():
                    proc=processes[owners[oid]]
                    proc.stdin.write(oid+b'\n')
                    proc.stdin.flush()
                    actual,kind,size=proc.stdout.readline().split()
                    payload=proc.stdout.read(int(size))
                    if (proc.stdout.read(1)!=b'\n' or actual!=oid or kind!=b'blob' or
                        hashlib.sha1(b'blob '+size+b'\0'+payload).hexdigest()!=oid.decode()):
                        raise ValueError(path)
                    add(path,payload)
        finally:
            for p in processes.values():
                p.stdin.close()
                p.stdout.close()
                p.wait()
    print('Verified',len(entries),'objects at',commit,file=sys.stderr)

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('revision')
    p.add_argument('--cache',type=Path,action='append',default=[])
    opt=p.parse_args()
    export(opt.revision,opt.cache,sys.stdout.buffer)
