"""Read-only P10 R7/R8 synthetic local Git benchmark. No network or secrets.

PYTHONPATH=. python tests/bench_project_result_reader.py
Counts are private REST + actual local fetches + synthetic GraphQL separately.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from types import SimpleNamespace
import json
import io

from bench_project_request_witness import witness_fixture
from test_project_request_git import LocalFixture
from tools import project_result_reader as rd
from tools import project_request_ledger as l
from tools import project_request_witness as w
from tools import project_request_git as git
from tools.project_request_ingress import OWNER_ID, OWNER_LOGIN

D="1"*64
EPOCH="f"*32

class Floor:
    def __init__(self,la,wa):
        self.config=SimpleNamespace(ledger_checkpoint=la,witness_checkpoint=wa)
        self.value=dict(ledger=la,witness=wa)
        self.count=0
    def advance(self,ls,ws):
        assert self.value["ledger"] in ls.ancestry and self.value["witness"] in ws.ancestry
        self.value=dict(ledger=ls.head,witness=ws.head)
        self.count+=1

class Repo:
    def __init__(self,fixture,repo,branch,ident,budget):
        self.fixture=fixture
        self.rest=0
        self.fetches=0
        self.api=rd.ReadAPI(repo,branch,ident,"synthetic",opener=self,budget=budget)
    def open(self,req,timeout):
        assert req.get_method()=="GET"
        self.rest+=1
        base="https://api.github.com/repos/"+self.api.repository
        if req.full_url==base:
            data=dict(id=self.api.ident,full_name=self.api.repository,private=True,visibility="private",
                      owner=dict(id=OWNER_ID,login=OWNER_LOGIN))
        elif req.full_url==base+"/git/ref/heads/"+self.api.branch:
            data=dict(ref="refs/heads/"+self.api.branch,object=dict(type="commit",
                 sha=self.fixture.git("rev-parse","refs/heads/sample").decode().strip()))
        else: raise AssertionError("unexpected endpoint")
        return io.BytesIO(json.dumps(data).encode())
    def fetch(self,repo,env,remote):
        self.fetches+=1
        self.fixture.local_fetch(repo,env,remote)

def measure(count):
    with TemporaryDirectory() as td:
        root=Path(td)
        (root/"ledger").mkdir(); (root/"witness").mkdir()
        # Generate one additional newer request; start with refs at N then
        # move them forward from inside the reader's first Git fetch.
        ledger=LocalFixture(root/"ledger",count+1)
        witness=witness_fixture(root/"witness",ledger)
        wc=witness.git("rev-list","--reverse",witness.head).decode().splitlines()
        def refs(n):
            ledger.git("update-ref","refs/heads/sample",ledger.chain[n*2])
            witness.git("update-ref","refs/heads/sample",wc[n*4])
        out={}
        for scenario in ("normal","race"):
            refs(count)
            budget=rd.ReadBudget(rd.WAIT_SECONDS)
            la=Repo(ledger,l.REPOSITORY,l.BRANCH,123,budget)
            wa=Repo(witness,git.WITNESS_REPOSITORY,git.WITNESS_BRANCH,124,budget)
            book=w.WitnessLedger(la.api,ledger.anchor,w.Witness(wa.api,witness.anchor,
                ledger_id=123,ledger_anchor=ledger.anchor,generation=EPOCH))
            floor=Floor(ledger.anchor,witness.anchor)
            fired=False
            def fetch(repo,env,remote):
                nonlocal fired
                if scenario=="race" and not fired:
                    fired=True
                    refs(count+1)
                (la if remote==git.REMOTE else wa).fetch(repo,env,remote)
            def read():
                start=perf_counter()
                before=(la.rest,wa.rest,la.fetches+wa.fetches)
                ans=rd.poll(book,floor,dict(request_id=count+1,digest=D,wait=False),
                            None,budget=budget,sleep=lambda x:None)
                after=(la.rest,wa.rest,la.fetches+wa.fetches)
                assert ans["receipt"]==("succeeded" if scenario=="race" else "absent"),ans["diagnostic"]
                return dict(l_rest=after[0]-before[0],w_rest=after[1]-before[1],
                            git_fetch=after[2]-before[2],graphql=0,ms=round((perf_counter()-start)*1000))
            try:
                with patch.object(git,"_fetch",side_effect=fetch):
                    out[scenario+"_cold"]=read()
                    out[scenario+"_warm"]=read()
            finally:
                book.close()
        return out

if __name__=="__main__":
    for count in (0,10,100,500,1000):
        print(json.dumps(dict(requests=count,**measure(count))),flush=True)
