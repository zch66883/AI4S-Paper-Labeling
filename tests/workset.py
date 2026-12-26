"""Verify transactional workspace initialization and full database readback."""
from io import BytesIO
from database import cluster, dump, scalar
from common import sha
from workset import add,verify


def test(db):
    name="example"
    items=[dump(dict(id="same" if i%4==0 else i, abstract="sample")) for i in range(503)]
    first=b"".join(items[:500])
    last=b"".join(items[500:])
    body=first+last
    raw=dump(dict(year=name,size=500,count=503,layout="sequential",source_sha256=sha(body),
                  batches={"001":dict(first=1,stride=1,count=500,bytes=len(first),sha256=sha(first)),
                           "002":dict(first=501,stride=1,count=3,bytes=len(last),sha256=sha(last))}))
    for bad in (body+b"\n",body[:-1],body[:-5]+b"error"):
        try:
            with db.transaction():
                add(db,name,raw,BytesIO(bad))
        except ValueError:
            pass
        else:
            raise AssertionError("expected atomic rollback")
        assert scalar(db,"SELECT count(*) FROM workspaces")==0
        db.commit()
    with db.transaction():
        add(db,name,raw,BytesIO(body))
    assert scalar(db,"SELECT enabled FROM workspaces WHERE name=%s",name) is False
    verify(db,name,raw)
    try:
        add(db,name,raw,BytesIO(body))
    except ValueError as exc:
        assert "exists" in str(exc)
    else:
        raise AssertionError("existing workspace modified")
    assert scalar(db,"SELECT count(*) FROM tasks WHERE state='pending'")==2
    assert scalar(db,"SELECT count(*) FROM results")==0
    print("PASS  atomic import, short final block, disabled until reviewed, existing workspaces preserved")


if __name__=="__main__":
    with cluster() as (_,db):
        test(db)
