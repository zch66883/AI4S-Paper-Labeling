"""Offline length, merge, CLI fallback, API compatibility and migration checks."""
from io import BytesIO
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from database import Client, cluster, dump, local_api, scalar
from common import sha, manifest
import resilience
import validate as v
from workset import add
from reblock import current, history, migrate, verify_source


def model_checks():
    rows = [("repeat", dict(id="repeat", abstract="核酸🧪" * 1100, other=[i, None])) for i in range(300)]
    expected = list(range(1,301))
    calls = []
    def fake(prompt):
        assert len(prompt.decode()) <= v.MAX_CHARS
        data = [json.loads(line) for line in prompt.splitlines() if line.startswith(b"[")]
        indexes = [line[0] for line in data]
        for i, r, *_ in data:
            assert rows[i-1][1] == r
        repair = len(data[0]) == 3
        calls.append((repair,indexes))
        if len(calls) == 1:
            raise v.InputRejected()
        # A foreign position can never replace a valid value for another group.
        reply = [dump(dict(index=i,fixed=["研究论文","AI"],dynamic=[str(i)]))
                 for i in reversed(indexes) if repair or i not in (1,300)]
        if 1 not in indexes:
            reply.append(dump(dict(index=1,fixed=["排除"],dynamic=[])))
        return b"".join(reply)
    assert len(v.plan(rows)) == 2
    output = v.annotate(rows,fake)
    assert calls[-1] == (True,[1,300])
    assert [i for repair,group in calls[1:] if not repair for i in group] == expected
    assert [r["dynamic"] for r in output] == [[str(i)] for i in expected]
    assert all(r["id"] == "repeat" for r in output)
    n = v.MAX_CHARS-len(v.make_input([(None, {"t":""})]).decode())
    assert v.plan([(None, {"t":"汉"*n})]) == [[1]]
    try:
        v.annotate([(None, {"t":"汉"*(n+1)})],lambda _: (_ for _ in ()).throw(AssertionError()))
    except v.PaperTooLong:
        pass
    else:
        raise AssertionError("Oversize record accepted")
    with patch.object(v,"MAX_CHARS",12000):
        groups = v.plan(rows,{1:"补标",2:"补标",3:"补标"})
        assert len(groups) >= 2 and sum(groups,[])==[1,2,3]
    assert resilience.kind_of_cli_error('{"input_error_code":"input_too_large"}')=="input_too_large"
    print("PASS complete Unicode records, exact cap, split fallback, repair and original positions")


def data(db):
    # One legacy completion, one returned block and a fresh run of 501 rows.
    data = [dump(dict(id=str(i%7),extra="sample_title",**(
        {"abstract":"x" * (7900 if 500<=i<800 else 56)} if i%100 else {}))) for i in range(1501)]
    batches={}
    for offset in range(0,len(data),500):
        body=b"".join(data[offset:offset+500])
        batches[f"{1+offset//500:03d}"]=dict(first=offset+1,stride=1,bytes=len(body),
            count=len(data[offset:offset+500]),sha256=sha(body))
    raw=dump(dict(year="qa",size=500,layout="sequential",batches=batches,count=len(data),
                  source_sha256=sha(b"".join(data))))
    add(db,"qa",raw,BytesIO(b"".join(data)))
    db.execute("UPDATE workspaces SET enabled=true WHERE name='qa'")
    token="dummy-"+"x"*46
    db.execute("INSERT INTO credentials VALUES(%s,'qa','test-0')",(sha(token.encode()),))
    db.commit()
    return raw,token


def migration():
    with cluster() as (sock,db),local_api(sock) as (port,_),tempfile.TemporaryDirectory() as tmp:
        raw,token=data(db)
        client=Client(tmp,port,"qa")
        client.authorize(token)
        client.run("--blocks","1")
        client.mode("missing")
        client.run("--blocks","1",expected=1)
        client.mode("normal")
        old=current(db,"qa")
        assert old["001"]["status"]=="done" and old["002"]["failures"]==1
        before=history(db,"qa")
        prior=scalar(db,"SELECT body FROM batches WHERE batch='001'")
        assert migrate(db,"qa")["new_blocks"]==5
        db.commit()
        with db.transaction(force_rollback=True):
            db.execute("""UPDATE tasks SET t=jsonb_build_object('claim','test','device','fake',
                'started',1,'until',200,'status','running','count',500) WHERE batch='003'""")
            try:
                migrate(db,"qa",sha(raw))
            except ValueError as exc:
                assert "Active tasks" in str(exc)
            else:
                raise AssertionError("live migration allowed")
        with db.transaction(force_rollback=True):
            migrate(db,"qa",sha(raw))
        assert current(db,"qa")==old and history(db,"qa")==before
        db.commit()
        with db.transaction():
            stats=migrate(db,"qa",sha(raw))
        assert stats["new_blocks"]==5 and stats["protected_results"]==1
        assert current(db,"qa")["001"]==old["001"] and history(db,"qa")==before
        assert prior==scalar(db,"SELECT body FROM batches WHERE batch='001'")
        m=manifest("qa",scalar(db,"SELECT manifest FROM workspaces"))
        assert verify_source(db,"qa",m,current(db,"qa"))[0]==["002"]
        assert sorted(t["count"] for t in current(db,"qa").values())==[200,201,300,300,500]
        assert all(t["count"]<=300 for t in current(db,"qa").values() if t["status"]=="pending")
        db.commit()
        # Simulate an older client. It must leave multi-call work for capable clients.
        code=client.root/"scripts/dbclient.py"
        new=code.read_text()
        code.write_text(new.replace('headers["X-AI4S-Subbatches"] = "1"','pass'))
        client.run("--current-only","--workers","1")
        assert current(db,"qa")["002"]["status"]=="pending"
        code.write_text(new)
        client.run("--current-only","--workers","1")
        assert all(t["status"]=="done" for t in current(db,"qa").values())
        assert scalar(db,"SELECT max((entry->>'calls')::int) FROM attempts") >= 3
        assert not list((client.local/"inflight").glob("**/*"))
        assert before[0][0] in history(db,"qa")[0]
        print("PASS preview, rollback, existing results, active guard, legacy client and 3-call commit")


if __name__=="__main__":
    model_checks()
    migration()
