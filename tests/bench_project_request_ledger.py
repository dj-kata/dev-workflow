"""Offline synthetic REST/Git benchmark; run from repository root. No network."""
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd() / "tests"))
from test_project_request_git import LocalFixture
from tools import project_request_git as transport
from tools.project_request_ledger import GitHubLedgerAPI, Ledger, Record, REF, REPOSITORY
D="1"*64

class API(GitHubLedgerAPI):
    def __init__(self, fixture):
        super().__init__("synthetic-ledger-token", 123)
        self.fixture=fixture
        self.calls=0
        self.fetches=0
        self.storage=0
        self.fetch_time=0.
    def _raw_call(self, method, path, payload=None):
        self.calls += 1
        g=self.fixture.git
        if path == "":
            return dict(id=123,full_name=REPOSITORY,private=True,visibility="private"),None
        if method=="GET" and path.startswith("/git/ref/"):
            return dict(ref=REF,object=dict(type="commit",sha=g("rev-parse","refs/heads/sample").decode().strip())),None
        if method=="POST" and path=="/git/trees":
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
            return dict(ref=REF,object=dict(type="commit",sha=payload["sha"])),None
        raise AssertionError((method,path))
    def fetch(self,repo,env,remote):
        started=perf_counter()
        before=transport._storage_size(repo)
        self.fixture.local_fetch(repo,env,remote)
        self.fetch_time += perf_counter()-started
        self.fetches += 1
        self.storage += max(0, transport._storage_size(repo)-before)

def run(fixture, count, scenario):
    api=API(fixture)
    book=Ledger(api,fixture.anchor)
    start=perf_counter()
    with patch.object(transport,"_fetch",side_effect=api.fetch):
        assert not book.unresolved() or scenario=="uncertain"
        if scenario=="new":
            assert book.claim(count+1,D,count+10000,target_key=f"{count+1:064x}",
                              request_created_at="2026-12-27T00:00:00.000000Z",apply=True)=="CLAIMED"
            assert book.finish(count+1,D,count+10000,"succeeded")=="FINISHED"
        elif scenario=="uncertain":
            assert book.unresolved()
    report=dict(rest=api.calls,fetches=api.fetches,storage_bytes=api.storage,
                fetch_ms=round(api.fetch_time*1000),wall_ms=round((perf_counter()-start)*1000))
    book.close()
    return report

for count in (0,10,100,160,500,1000):
    with TemporaryDirectory() as td:
        fixture=LocalFixture(td,count)
        empty=run(fixture,count,"idle")
        new=run(fixture,count,"new")
        # Reset synthetic local ref to original with an extra outstanding
        # claim, using the code's same append transport; no network.
        fixture.git("update-ref","refs/heads/sample",fixture.head)
        api=API(fixture)
        with patch.object(transport,"_fetch",side_effect=api.fetch):
            seed=Ledger(api,fixture.anchor)
            assert seed.claim(count+1,D,count+10000,target_key=f"{count+1:064x}",
                              request_created_at="2026-12-27T00:00:00.000000Z",apply=True)=="CLAIMED"
            seed.close()
        uncertain=run(fixture,count,"uncertain")
        print(json.dumps(dict(count=count,idle=empty,new=new,uncertain=uncertain)),flush=True)
