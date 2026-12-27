"""Synthetic actual IngressClient REST call count, never network."""
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from tools import project_request_worker as w
from tools.project_request_ingress import IngressClient
from tools.project_update import Result
from test_project_request_ingress import req_comment, approval_comment, Response, CONF, REPO, ISSUE, NOW

START = NOW - timedelta(hours=2)
END = NOW + timedelta(hours=1)


class PagedRest:
    def __init__(self, comments):
        self.comments = comments
        self.by_id = {item["id"]:item for item in comments}
        self.calls = 0
        self.list_calls = 0
        self.direct = 0
    def opener(self, req, timeout):
        self.calls += 1
        url = req.full_url
        if url == REPO:
            value = {"id": CONF.repository_id, "full_name": w.REPO, "private": False,
                     "default_branch": "main", "owner": {"id": w.OWNER_ID, "login": w.OWNER}}
        elif url == ISSUE:
            value = {"id": CONF.issue_id, "number": CONF.issue_number, "repository_url": REPO,
                     "url": ISSUE, "state": "open", "comments": len(self.comments)}
        elif url == f"{REPO}/git/ref/heads/main":
            value = {"ref":"refs/heads/main","url":f"{REPO}/git/refs/heads/main",
                     "object":{"type":"commit","sha":"a"*40}}
        elif url.startswith(f"{ISSUE}/comments?per_page=100&page="):
            self.list_calls += 1
            page = int(url.rsplit("=",1)[1])
            value = self.comments[(page-1)*100:page*100]
        else:
            self.direct += 1
            value = self.by_id[int(url.rsplit("/",1)[1])]
        return Response(url,value)


class Ledger:
    def __init__(self, historical, variant):
        self.historical=historical
        self.variant=variant
        self.claims=0
    def unresolved(self):
        return ((1, "0"*64, 42),) if self.variant=="unknown" else ()
    def replay_status(self, ident, digest, **metadata):
        return "REPLAY_TERMINAL" if ident in self.historical else "UNKNOWN"
    def claim(self, ident, digest, run, **metadata):
        self.claims+=1
        return "REPLAY_TERMINAL" if ident in self.historical else "CLAIMED"
    def finish(self, ident, digest, run, state):
        return "FINISHED"


def one(n, mode, variant):
    reqs = [req_comment(10001+i, authorization=mode, apply=False) for i in range(n)]
    historical=set(x["id"] for x in reqs)
    if variant=="new":
        reqs.append(req_comment(10001+n, authorization=mode, apply=False))
    comments=list(reqs)
    if mode=="individual":
        comments += [approval_comment(r, ident=20001+i) for i,r in enumerate(reqs)]
    comments.sort(key=lambda x: x["id"])
    rest=PagedRest(comments)
    ingress=IngressClient("synthetic", CONF, opener=rest.opener, now=lambda:NOW)
    if mode=="standing":
        standing=w.StandingPolicy(START,END,((("dj-kata/sdvx_helper",61,"issue"),frozenset({"review"})),))
        individual=None
    else:
        # IndividualPolicy contract: maximum100 grants. All historical
        # comments remain within TTL; only last100 grant scope active.
        import hashlib
        individual=w.IndividualPolicy(START,END,tuple((r["id"],(hashlib.sha256(r["body"].encode()).hexdigest(),"approve")) for r in reqs[-100:]))
        standing=None
    settings=w.Settings(90210,CONF.issue_number,CONF.issue_id,"a"*40,START,None,standing,individual)
    ledger=Ledger(historical, variant)
    t=time.perf_counter()
    api=0
    def factory():
        nonlocal api
        api+=1
        return object()
    try:
        import inspect
        extra={"revision_guard":lambda _api,request,_created: request} if "revision_guard" in inspect.signature(w.process).parameters else {}
        w.process(ingress,ledger,factory,settings,clock=lambda:NOW,
                  executor=lambda *_: Result("DRY_RUN_CHANGE"), **extra)
    except w.Rejected:
        if variant!="unknown": raise
    print(json.dumps({"n":n,"mode":mode,"variant":variant,"comments":len(comments),
                      "rest_calls":rest.calls,"page_calls":rest.list_calls,
                      "direct_comment_calls":rest.direct,"claims":ledger.claims,
                      "project_factory_calls":api,"seconds":round(time.perf_counter()-t,5)}),flush=True)


for mode in ("individual","standing"):
    for n in (0,10,100,500,1000):
        for variant in sys.argv[1:]:
            one(n,mode,variant)
