"""Independent clients, real API row locking, concurrent dashboard reads and duplicate requests."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time

from database import Client, check, cluster, local_api, scalar


def run_clients(db, port, directory):
    with check.fixture(db, 36, width=6) as (name, _, keys):
        clients = []
        counts = [1, 3, 4, 8]
        for i in range(4):
            path = Path(directory) / ("device-" + str(i))
            path.mkdir()
            c = Client(path, port, name)
            c.authorize(keys[i], f"test-{i}")
            clients.append(c)
        barrier = threading.Barrier(4)
        def execute(i):
            barrier.wait(timeout=20)
            return clients[i].run("--workers", str(counts[i]), "--blocks", "9")
        reads = 0
        with ThreadPoolExecutor(max_workers=4) as executor:
            work = [executor.submit(execute, i) for i in range(4)]
            while not all(job.done() for job in work):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
                conn.request("GET", "/api/progress?blocks_only=true")
                response = conn.getresponse()
                assert response.status == 200 and json.loads(response.read())["workspaces"] == []
                conn.close()
                reads += 1
                time.sleep(.04)
            for job in work:
                assert "完成 9 块" in job.result()
        assert reads > 0
        counts = db.execute("""select count(*),count(distinct batch),count(distinct claim),
                count(distinct entry->>'device') from attempts where ws=%s""",(name,)).fetchone()
        assert counts == (36,36,36,4), counts
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",name)==36
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='done'",name)==36
        for c in clients:
            c.clean()
            assert not list(c.local.glob("inflight/*/ticket.json"))
        print(f"PASS  4 台模拟 Mac 并行数 1、3、4、8，共 36 块无重复，期间看板读取 {reads} 次")


if __name__=="__main__":
    with cluster() as (sock, db), local_api(sock) as (port,_), tempfile.TemporaryDirectory() as td:
        run_clients(db,port,td)
        with check.fixture(db,100) as args:
            check.test(db,*args,base=f"http://127.0.0.1:{port}/")
        assert scalar(db,"SELECT count(*) FROM workspaces")==0
