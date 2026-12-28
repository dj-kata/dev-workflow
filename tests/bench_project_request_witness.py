"""Offline synthetic P11 REST counts + actual temporary Git transport.
Run from repository root with PYTHONPATH=. python tests/bench_project_request_witness.py.
No GitHub credentials, network requests, Project, or public ingress calls.
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from test_project_request_git import LocalFixture
from tools import project_request_git as transport
from tools.project_request_ledger import GitHubLedgerAPI
from tools.project_request_witness import GitHubWitnessAPI, Witness, WitnessLedger, WitnessRecord, request_key

D = "1" * 64
EPOCH = "f" * 32


def witness_fixture(directory, ledger):
    fixture = LocalFixture(directory, 0)
    commands = bytearray()
    previous = ledger.anchor
    mark = 1
    for i, head in enumerate(ledger.chain[1:]):
        for phase in ("prepare", "finalize"):
            record = WitnessRecord(mark, EPOCH, 123, ledger.anchor, previous,
                head, "started" if i % 2 == 0 else "succeeded", i // 2 + 2, phase,
                request_key=request_key(i // 2 + 1))
            raw = record.encode()
            commands.extend(f"commit refs/heads/sample\nmark :{mark}\n"
                            "committer Test <test@example.invalid> 1700000000 +0000\n"
                            "data 6\nappend\n".encode())
            commands.extend(f"from {fixture.anchor if mark == 1 else ':'+str(mark-1)}\n"
                            f"M 100644 inline {record.path}\ndata {len(raw)}\n".encode())
            commands.extend(raw + b"\n\n")
            mark += 1
        previous = head
    if commands:
        fixture.git("fast-import", "--quiet",data=bytes(commands))
        fixture.head = fixture.git("rev-parse","refs/heads/sample").decode().strip()
    return fixture


class LocalREST:
    def setup(self, fixture):
        self.fixture = fixture
        self.calls = self.fetches = self.storage = 0

    def _raw_call(self, method, path, payload=None):
        self.calls += 1
        g = self.fixture.git
        ref = "refs/heads/" + self.branch
        if path == "":
            return dict(id=self._repository_id, full_name=self.repository,
                        private=True, visibility="private"), None
        if method == "GET" and path.startswith("/git/ref/"):
            return dict(ref=ref, object=dict(type="commit",sha=g(
                "rev-parse","refs/heads/sample").decode().strip())), None
        if method == "POST" and path == "/git/trees":
            g("read-tree",payload["base_tree"])
            item,=payload["tree"]
            blob=g("hash-object","-w","--stdin",data=item["content"].encode()).decode().strip()
            g("update-index","--add","--cacheinfo",f"100644,{blob},{item['path']}")
            return dict(sha=g("write-tree").decode().strip()),None
        if method=="POST" and path=="/git/commits":
            return dict(sha=g("commit-tree",payload["tree"],"-p",payload["parents"][0],
                              data=payload["message"].encode()).decode().strip()),None
        if method=="PATCH" and path.startswith("/git/refs/"):
            parent=g("rev-parse",payload["sha"]+"^").decode().strip()
            g("update-ref","refs/heads/sample",payload["sha"],parent)
            return dict(ref=ref,object=dict(type="commit",sha=payload["sha"])),None
        raise AssertionError((method,path))

    def fetch(self,repo,env,remote):
        before=transport._storage_size(repo)
        self.fixture.local_fetch(repo,env,remote)
        self.fetches+=1
        self.storage+=max(0,transport._storage_size(repo)-before)


class LAPI(LocalREST, GitHubLedgerAPI):
    def __init__(self, fixture):
        super().__init__("synthetic-l",123)
        self.setup(fixture)


class WAPI(LocalREST, GitHubWitnessAPI):
    def __init__(self, fixture):
        super().__init__("synthetic-w",124)
        self.setup(fixture)


def run(ledger, witness, count, scenario):
    la,wa=LAPI(ledger),WAPI(witness)
    book=WitnessLedger(la,ledger.anchor,Witness(wa,witness.anchor,ledger_id=123,
                       ledger_anchor=ledger.anchor,generation=EPOCH))
    def fetch(repo,env,remote):
        (la if remote==transport.REMOTE else wa).fetch(repo,env,remote)
    started=perf_counter()
    with patch.object(transport,"_fetch",side_effect=fetch):
        assert bool(book.unresolved()) == (scenario=="uncertain")
        if scenario in ("new","seed"):
            assert book.claim(count+1,D,count+10000,target_key=f"{count+1:064x}",
                request_created_at="2026-12-27T00:00:00.000000Z",apply=True)=="CLAIMED"
            if scenario=="new":
                book.verify_claim(count+1,D,count+10000)
                book.verify_claim(count+1,D,count+10000)
                assert book.finish(count+1,D,count+10000,"succeeded")=="FINISHED"
    report=dict(l_rest=la.calls,w_rest=wa.calls,scope_rest=6,
                public_ingress_rest=0,fetches=la.fetches+wa.fetches,
                storage_bytes=la.storage+wa.storage,wall_ms=round((perf_counter()-started)*1000))
    book.close()
    return report


if __name__=="__main__":
    for count in (0,10,100,500,1000):
        with TemporaryDirectory() as td:
            root=Path(td)
            (root/"l").mkdir()
            (root/"w").mkdir()
            ledger=LocalFixture(root/"l",count)
            witness=witness_fixture(root/"w",ledger)
            idle=run(ledger,witness,count,"idle")
            new=run(ledger,witness,count,"new")
            ledger.git("update-ref","refs/heads/sample",ledger.head)
            witness.git("update-ref","refs/heads/sample",witness.head)
            run(ledger,witness,count,"seed")
            uncertain=run(ledger,witness,count,"uncertain")
            print(json.dumps(dict(count=count,idle=idle,new=new,uncertain=uncertain)),flush=True)
