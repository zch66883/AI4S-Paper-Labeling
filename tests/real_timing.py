"""Optional full-duration release rehearsal. No production endpoint, model or adjusted clocks."""
from contextlib import ExitStack
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch

from database import Client, Replies, check, cluster, local_api, scalar
from recovery import state, wait_until
from continuity import no_papers


def launch(stack, client, *args):
    proc = sp.Popen([sys.executable, "-B", "-u", "scripts/run.py", "--workspace", client.ws,
                     "--execute", "--workers", "1", *args], cwd=client.root, env=client.env,
                    stdout=sp.PIPE, stderr=sp.STDOUT)
    def stop():
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=12)
    stack.callback(stop)
    return proc


def main():
    original = Replies.__call__
    cut = set()
    async def partition(self, scope, receive, send):
        if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") in cut:
            await send({"type":"http.response.start", "status":503, "headers":[]})
            await send({"type":"http.response.body","body":b""})
            return
        await original(self,scope,receive,send)

    with patch.object(Replies, "__call__", partition), cluster() as (sock,db), local_api(sock) as (port,_), \
            check.fixture(db,2,width=15) as pair, check.fixture(db,7,width=15) as circuit, \
            check.fixture(db,2,width=15) as timed, ExitStack() as stack:
        def mac(ws,index,mode):
            home=stack.enter_context(tempfile.TemporaryDirectory())
            client=Client(home,port,ws[0])
            client.authorize(ws[2][index],"test-"+str(index))
            client.mode(mode)
            return client
        a=mac(pair,0,"wait")
        b=mac(pair,1,"normal")
        c=mac(circuit,0,"bad11")
        d=mac(timed,0,"wait")
        timed_cli=d.bin/"codex"
        timed_cli.write_text(timed_cli.read_text().replace("time.sleep(30)", "time.sleep(220)"))
        # The synthetic CLI stays busy beyond one lease. Only its duration changes.
        cli=a.bin/"codex"
        cli.write_text(cli.read_text().replace("time.sleep(30)", "time.sleep(940)"))
        start=time.monotonic()
        def elapsed():
            return round(time.monotonic()-start,1)
        first=launch(stack,a,"--blocks","1")
        wait_until(lambda:len(list(a.local.glob("started-*")))==1)
        cut.add(("Bearer "+pair[2][0]).encode())
        record=scalar(db,"SELECT t FROM tasks WHERE ws=%s AND batch='001'",a.ws)
        assert record["until"]-record["started"]==600
        second=launch(stack,b,"--until-empty")
        third=launch(stack,c,"--blocks","6")
        end=int(time.time())+12
        fourth=launch(stack,d,"--deadline",str(end))
        wait_until(lambda:state(c).get("phase")=="cooldown")
        paused=time.monotonic()
        assert state(c)["issued"]==3
        c.mode("normal")
        wait_until(lambda:state(b).get("phase")=="revisit")
        assert state(b)["completed"]==1
        print(elapsed(),"s  A isolated, B waiting for 001 after finishing 002, C cooling down after 3 failures",flush=True)
        wait_until(lambda:state(d).get("phase")=="draining",18)
        assert time.time() >= end and state(d)["issued"]==1
        original_lease=scalar(db,"SELECT (t->>'until')::bigint FROM tasks WHERE ws=%s AND batch='001'",d.ws)
        print(elapsed(),"s  PASS cutoff reached, D draining one task",flush=True)
        wait_until(lambda:state(a).get("phase")=="waiting",205)
        assert 177<elapsed()<205
        assert scalar(db,"SELECT t FROM tasks WHERE ws=%s AND batch='001'",a.ws)==record
        print(elapsed(),"s  A missed renewal, no new claims",flush=True)
        wait_until(lambda:scalar(db,"SELECT (t->>'until')::bigint FROM tasks WHERE ws=%s AND batch='001'",d.ws)>original_lease,12)
        fourth.wait(timeout=70)
        assert fourth.returncode==0 and state(d)["reason"]=="deadline"
        assert state(d)["issued"]==state(d)["completed"]==1
        assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",d.ws)==1
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='pending'",d.ws)==1
        print(elapsed(),"s  PASS real renewal and submission after cutoff, no additional claim",flush=True)
        wait_until(lambda:third.poll() is not None,150)
        sec=time.monotonic()-paused
        assert 299<sec<330 and state(c)["issued"]==6 and state(c)["completed"]==3
        assert "恢复原并行数" in third.stdout.read().decode()
        print(elapsed(),"s  PASS 5 minute real cooldown, one probe and recovery",flush=True)
        wait_until(lambda:state(a).get("phase")=="offline",210)
        assert 477<elapsed()<510
        wait_until(lambda:not list((a.local/"inflight").glob("*/ticket.json")))
        assert scalar(db,"SELECT t FROM tasks WHERE ws=%s AND batch='001'",a.ws)==record
        print(elapsed(),"s  PASS 5 minute network grace, no extended lease, A stopped computation",flush=True)
        wait_until(lambda:second.poll() is not None,168)
        assert second.returncode==0 and 598<elapsed()<650
        settled=scalar(db,"SELECT t FROM tasks WHERE ws=%s AND batch='001'",a.ws)
        assert settled["status"]=="done" and settled["device"]=="test-1" and settled["started"]>=record["until"]
        print(elapsed(),"s  PASS actual 600 second expiry and takeover by B",flush=True)
        cut.clear()
        first.wait(timeout=55)
        assert state(a)["issued"]==1 and state(a)["completed"]==0
        assert scalar(db,"SELECT t FROM tasks WHERE ws=%s AND batch='001'",a.ws)==settled
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",a.ws)==2
        for client in (a,b,c,d):
            no_papers(client)
        print(elapsed(),"s  PASS reconnect, no duplicate, no stale overwrite or local paper residue",flush=True)


if __name__=="__main__":
    main()
