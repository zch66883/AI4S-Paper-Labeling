"""Local demo button action. This copy has no production host or SSH capability."""
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import uuid
from dbclient import device_entry, entries


def send(ws):
    assert ws.isascii() and ws.isdigit() and len(ws)==4
    fixture = json.loads((Path(__file__).resolve().parents[1]/".local/demo.json").read_bytes())
    assigned = entries()
    device = assigned[ws] if ws in assigned else device_entry(assigned)
    upload_id = uuid.uuid4().hex
    body = b"".join((json.dumps(dict(id=f"{upload_id}-{i}", title=f"模拟论文 {i}",
                     article_type="unknown", abstract="演示专用的模拟摘要。", keywords=[]),
                     ensure_ascii=False)+"\n").encode() for i in range(1,301))
    host = HTTPConnection("127.0.0.1",fixture["port"],timeout=8)
    try:
        host.request("POST",f"/v1/ingest/{ws}/blocks",body,headers={
                     "Content-Type":"application/x-ndjson","Idempotency-Key":upload_id,
                     "Authorization":"Bearer "+device["token"]})
        res = host.getresponse()
        if res.status != 200:
            sys.exit("模拟上传失败，请重新启动本地演示。")
        receipt = json.loads(res.read())
        print(f"{ws} · {receipt['batch']} · 收到 {receipt['count']} 篇")
    finally:
        host.close()


if __name__=="__main__":
    send(sys.argv[1])
