"""Loopback-only transport injected into a disposable demo/test copy. No SSH or real config."""
from http.client import HTTPConnection
from common import LOCAL
from dbclient import entries
from tunnel import PORT
import import_papers
import push


def local():
    assigned = entries()
    def make_sender(ws, stop):
        entry = assigned[ws] if ws in assigned else assigned[min(assigned)]
        def send(path, uid, body):
            return push.exchange(HTTPConnection("127.0.0.1", PORT, timeout=8),
                                 entry["token"], path, uid, body)
        return send
    return LOCAL / "imports" / "demo", make_sender


if __name__ == "__main__":
    import_papers.run(local)
