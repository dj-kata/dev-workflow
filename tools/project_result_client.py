"""P10's owner-side public observation and typed local reader connection.

Historical queries do not use the current authorization predicate to grant
access. This module neither posts approval nor changes the pending journal.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from datetime import timedelta, timezone
import subprocess
import select
import threading
import time

try:
    from . import project_result_reader as reader
    from .project_api import HISTORY_REPOSITORIES
    from .project_request_ingress import (API, REPOSITORY, OWNER_ID, OWNER_LOGIN,
        APPROVAL_PREFIX, MAX_COMMENT_BYTES, IngressConfig, IngressError, _positive_id, _time,
        parse_approval, _load_json)
except ImportError:
    import project_result_reader as reader
    from project_api import HISTORY_REPOSITORIES
    from project_request_ingress import (API, REPOSITORY, OWNER_ID, OWNER_LOGIN,
        APPROVAL_PREFIX, MAX_COMMENT_BYTES, IngressConfig, IngressError, _positive_id, _time,
        parse_approval, _load_json)

ROOT="repos/"+REPOSITORY
JST=timezone(timedelta(hours=9),"JST")
RECEIPTS={
    "unverified":"未確認","absent":"台帳記録なし（処理状況は未確認）","started":"startedのみ（終端未確定）",
    "previewed":"previewed（ドライラン、更新なし）","succeeded":"succeeded（更新又は既一致）",
    "failed":"failed（既知失敗）","stale":"stale（順序拒否）",
    "abandoned":"abandoned（本人復旧による終端、元結果不明）","aborted":"abort済み（負のフェンス、成功ではない）",
}
HOLDS={"none":"検証時点で未解決なし","orphan":"未確定startedあり・全体保留",
       "witness_pending":"Witness prepare未解決・全体保留",
       "inconsistent":"L/W不整合・安全停止","unavailable":"照会不能・安全停止"}
IDENTITY={"exact":"要求ID・digest・対象・時刻・mode一致",
          "digest_only":"ID/digest一致、元の公開要求・対象/revisionの完全な裏付けなし",
          "negative_only":"Wの負フェンスのみ","none":"対応する正の証拠なし","mismatch":"要求との不一致"}
PROJECT={"not_configured":"読取未設定（本人の実状態確認が必要）","not_evaluated":"未評価",
         "match":"読取時点の予定状態と一致","mismatch":"現在値または対象/revision不一致",
         "unavailable":"照会不能"}
APPROVAL={"verified":"直接承認の公開記録と一致","found":"直接承認候補と一致（journal未確認、昇格しない）",
          "missing":"直接承認を確認できない（不存在・未承認の断定ではない）",
          "ambiguous":"重複・不一致・編集等で承認未確認","unavailable":"承認照会不能"}
RUN={"not_observed":"対応run未確認","unavailable":"run metadata照会不能",
     "active":"run実行中/待機中","success":"run成功（個別処理成功とは別）",
     "failure":"run失敗（個別終端とは別）","completed":"run終了（個別結果とは別）"}
DIAGNOSTICS=frozenset(("P10_LOOKUP_UNAVAILABLE","P10_RATE_LIMIT","P10_FLOOR_ROLLBACK","P10_FLOOR_CHANGED",
                       "P10_REPOSITORY_MISMATCH","P10_REF_INVALID","P10_LEDGER_INCONSISTENT",
                       "P10_WITNESS_PREPARE","P10_ABORT_NEGATIVE_ONLY","P10_NO_RECORD_OBSERVED",
                       "P10_DIGEST_MISMATCH","P10_RECORD_MISMATCH","P10_RECEIPT_OBSERVED",
                       "P10_OBSERVATION_CHANGED","P10_OBSERVATION_RETRY_LIMIT","P10_WAIT_TIMEOUT",
                       "P10_READ_BUDGET","P10_PRIVATE_ACCESS_UNAVAILABLE",
                       "P10_GIT_FETCH_RECHECK","P10_HELPER_TIMEOUT","P10_FLOOR_INVALID"))
PROGRESS_TEXT={
    "READING":"台帳を検証中",
    "WAITING":"対応する台帳記録はまだ未観測です",
    "STARTED":"startedを確認（終端未確定）",
    "PREPARE":"Witness prepare未解決。再照会します",
    "RECHECK":"更新競合の可能性を含む観測不一致。再検証します",
    "PROJECT":"Project現在値を照合中",
    "OBSERVED":"台帳の観測が完了（最終照合前）",
    "STOPPED":"照会を安全停止しました",
}
DIAGNOSTIC_TEXT={
    "P10_OBSERVATION_CHANGED":"更新競合の可能性を含む観測不一致",
    "P10_OBSERVATION_RETRY_LIMIT":"観測競合の再検証上限。保留を維持します",
    "P10_WITNESS_PREPARE":"Witness prepare未解決",
    "P10_LEDGER_INCONSISTENT":"Ledger/Witness履歴不整合",
    "P10_FLOOR_ROLLBACK":"checkpoint/floorまたは履歴の後退",
    "P10_FLOOR_CHANGED":"ローカルfloorが変化",
    "P10_FLOOR_INVALID":"ローカルfloorの検証条件不一致",
    "P10_PRIVATE_ACCESS_UNAVAILABLE":"読取API取得不能",
    "P10_GIT_FETCH_RECHECK":"Git取得・検証不能",
    "P10_RATE_LIMIT":"API制限。指定された待機時間より早く再試行しません",
    "P10_WAIT_TIMEOUT":"有限待機上限。次回起動時に再照会できます",
    "P10_READ_BUDGET":"API呼出上限。保留を維持します",
    "P10_HELPER_TIMEOUT":"helper時間上限。保留を維持します",
}


@contextmanager
def progress_pipe(output):
    """Dedicated bounded progress channel. Never relay arbitrary child bytes.

    stdout remains one result JSON; stderr is discarded. The heartbeat is
    generated locally and cannot assert any remote state.
    """
    rd,wr=os.pipe()
    done=threading.Event()
    started=time.monotonic()
    def show(message):
        seconds=int(time.monotonic()-started)
        output(f"[{seconds//60:02d}:{seconds%60:02d}] {message}")
    def receive():
        buf=b""
        total=0
        last=time.monotonic()
        try:
            while not done.is_set():
                ready,_,_=select.select([rd],[],[],.25)
                if ready:
                    data=os.read(rd,512)
                    if not data: break
                    total+=len(data)
                    if total>8192: break
                    buf+=data
                    while b"\n" in buf:
                        item,buf=buf.split(b"\n",1)
                        code=item.decode("ascii",errors="replace")
                        if code in PROGRESS_TEXT:
                            show(PROGRESS_TEXT[code])
                            last=time.monotonic()
                    if len(buf)>64: break
                if time.monotonic()-last>=10:
                    show("読取照会の応答待ち（保留維持）")
                    last=time.monotonic()
        except (OSError,ValueError):
            pass
    thread=threading.Thread(target=receive,daemon=True)
    thread.start()
    try:
        yield wr
    finally:
        os.close(wr)
        # Drain completed progress before final result; no unbounded join.
        thread.join(timeout=.5)
        done.set()
        thread.join(timeout=.5)
        os.close(rd)



class PublicRead:
    def __init__(self, gh, seconds, calls):
        self.gh=gh
        self.deadline=time.monotonic()+seconds
        self.calls=calls

    def get(self, endpoint, *, timeout=45):
        remaining=self.deadline-time.monotonic()
        if remaining<=0 or self.calls<=0:
            raise ValueError("P10_PUBLIC_READ_LIMIT")
        self.calls-=1
        return self.gh.get(endpoint,timeout=min(timeout,remaining))


def historical_public(g,pending,intake,clock,*,approvals=True,read=None):
    read=g.gh.get if read is None else read
    cfg=IngressConfig(reader.REPO_ID,*intake)
    ident=pending["request_id"]
    digest=pending["digest"]
    env=comment=None
    approval="unavailable"
    approval_id=None
    history="unavailable"
    # Public metadata/identity check is independent from L/W access. Never
    # require an enabled grant or current TTL to inspect historical results.
    try:
        g.repo(REPOSITORY,read=read)
        v=read(f"{ROOT}/issues/{cfg.issue_number}")
        if (type(v) is not dict or type(v.get("id")) is not int or v["id"]!=cfg.issue_id
                or v.get("number")!=cfg.issue_number or "pull_request" in v
                or v.get("repository_url")!=API+"/"+ROOT):
            return comment,env,approval,approval_id,history
    except Exception:
        return comment,env,approval,approval_id,history
    try:
        c=read(f"{ROOT}/issues/comments/{ident}")
        history="mismatch"
        c=reader.minimal_comment(c)
        env=reader.historic_request(c,cfg,ident,digest)
        comment=c
        history="verified"
    except Exception:
        # A ledger digest match without original body is partial evidence.
        pass
    if not approvals:
        return comment,env,approval,approval_id,history
    try:
        matches=[]
        for c in g.comments(cfg,read=read):
            body=c.get("body")
            user=c.get("user")
            if (type(body) is not str or not body.startswith(APPROVAL_PREFIX)
                    or type(user) is not dict or user.get("id")!=OWNER_ID
                    or user.get("login")!=OWNER_LOGIN or c.get("author_association")!="OWNER"):
                continue
            if len(body.encode("utf-8",errors="strict"))>MAX_COMMENT_BYTES:
                raise ValueError()
            fields=_load_json(body[len(APPROVAL_PREFIX):])
            if type(fields) is not dict or not _positive_id(fields.get("request_id")):
                raise ValueError()
            if fields["request_id"]==ident:
                matches.append(c)
        if not matches:
            approval="missing"
        elif len(matches)!=1:
            approval="ambiguous"
        else:
            c=matches[0]
            created=_time(c["created_at"])
            a=parse_approval(c,cfg,created)
            known=pending["approval_id"]
            expiry=_time(pending["expires_at"])
            if (a.digest!=digest or a.request_id!=ident
                    or known is not None and known!=a.comment_id
                    or created>=expiry or created>clock()
                    or env is None or created<env.created_at
                    or created>=env.created_at+timedelta(seconds=cfg.ttl_seconds)):
                approval="ambiguous"
            else:
                # Individual GET must agree with the complete list snapshot.
                direct=reader.minimal_comment(read(f"{ROOT}/issues/comments/{a.comment_id}"))
                if direct!=reader.minimal_comment(c):
                    approval="ambiguous"
                else:
                    approval="verified" if known==a.comment_id else "found"
                    approval_id=a.comment_id
    except Exception:
        approval="unavailable"
    return comment,env,approval,approval_id,history


def run_observation(g,run_id,*,timeout=45,read=None):
    read=g.gh.get if read is None else read
    if not _positive_id(run_id):
        return "not_observed"
    try:
        value=read(f"{ROOT}/actions/runs/{run_id}",timeout=timeout)
        owner=value.get("repository",{})
        if (not isinstance(value,dict) or value.get("id")!=run_id
                or owner.get("id")!=reader.REPO_ID or owner.get("full_name")!=REPOSITORY
                or value.get("head_branch")!="main" or value.get("run_attempt")!=1
                or value.get("path") not in (".github/workflows/project-requests.yml",
                                             ".github/workflows/project-requests.yml@main",
                                             ".github/workflows/project-requests.yml@refs/heads/main")
                or value.get("event") not in ("issue_comment","workflow_dispatch","schedule")
                or not isinstance(value.get("head_sha"),str)
                or len(value["head_sha"])!=40
                or not isinstance(value.get("actor"),dict) or value["actor"].get("id")!=OWNER_ID):
            return "unavailable"
        if value.get("status") in ("queued","in_progress","waiting","requested","pending"):
            return "active"
        if value.get("status")!="completed":
            return "unavailable"
        return "success" if value.get("conclusion")=="success" else (
            "failure" if value.get("conclusion")=="failure" else "completed")
    except Exception:
        return "unavailable"


def validate_result(value):
    expected={"binding","receipt","identity","hold","project","run_id","recovery_run_id","apply","diagnostic","observed_at"}
    if (type(value) is not dict or set(value)!=expected or value["receipt"] not in RECEIPTS
            or value["identity"] not in IDENTITY or value["hold"] not in HOLDS
            or value["project"] not in PROJECT or value["diagnostic"] not in DIAGNOSTICS
            or any(value[k] is not None and not _positive_id(value[k]) for k in ("run_id","recovery_run_id"))
            or value["apply"] is not None and type(value["apply"]) is not bool):
        raise ValueError("P10_BAD_RESULT")
    binding=value["binding"]
    if value["identity"]=="exact":
        if (type(binding) is not dict or set(binding)!={"request_id","digest","repository","kind","number","revision"}
                or not _positive_id(binding["request_id"]) or not _positive_id(binding["number"])
                or binding["kind"] not in ("issue","pr")
                or binding["repository"] not in HISTORY_REPOSITORIES
                or not isinstance(binding["digest"],str) or not re.fullmatch(r"[0-9a-f]{64}",binding["digest"])):
            raise ValueError("P10_BAD_RESULT")
        _time(binding["revision"])
    elif binding is not None:
        raise ValueError("P10_BAD_RESULT")
    _time(value["observed_at"])
    if value["receipt"] in ("succeeded","previewed","failed","stale","abandoned","started"):
        if (value["identity"] not in ("exact","digest_only") or value["run_id"] is None
                or type(value["apply"]) is not bool or value["hold"] not in ("none","orphan")):
            raise ValueError("P10_BAD_RESULT")
        if value["receipt"]=="succeeded" and not value["apply"] or value["receipt"]=="previewed" and value["apply"]:
            raise ValueError("P10_BAD_RESULT")
    if value["project"]=="match" and (value["identity"]!="exact"
                                      or value["receipt"] not in ("succeeded","previewed")):
        raise ValueError("P10_BAD_RESULT")
    return value


@contextmanager
def preserve_controlling_tty():
    """Restore owner terminal even if the isolated helper is killed/timeout.

    The child normally restores its own modes. Its process timeout can bypass
    finally (SIGKILL), so retain only terminal attributes, never input bytes.
    """
    fd=None
    old=None
    if os.name=="posix":
        import termios
        try:
            fd=os.open("/dev/tty",os.O_RDWR|os.O_NOCTTY)
            if os.isatty(fd):
                old=termios.tcgetattr(fd)
        except OSError:
            pass
    try:
        yield
    finally:
        if fd is not None:
            try:
                if old is not None and termios.tcgetattr(fd)!=old:
                    termios.tcsetattr(fd,termios.TCSAFLUSH,old)
            finally:
                os.close(fd)



class ResultClient:
    def __init__(self, helper, home, *, runner=subprocess.run):
        self.helper=Path(helper)
        self.home=Path(home)
        self.runner=runner

    @classmethod
    def configured(cls,install,home):
        path=home/".config/dev-workflow-p10/reader.json"
        if not path.exists() and not path.is_symlink():
            return None
        return cls(install/"tools/project_result_reader.py",home)

    def inquire(self,g,state,*,wait,clock,progress=None):
        p=state["pending"]
        first=PublicRead(g.gh,30,3)
        c,env,approval,approval_id,history=historical_public(g,p,state["intake"],clock,approvals=False,read=first.get)
        payload=dict(request_id=p["request_id"],digest=p["digest"],intake=state["intake"],
                     comment=c,wait=wait)
        safe_env={"HOME":str(self.home),"PATH":"/usr/bin:/bin","LC_ALL":"C.UTF-8"}
        for name in ("DBUS_SESSION_BUS_ADDRESS","XDG_RUNTIME_DIR","DISPLAY","WAYLAND_DISPLAY","WSL_INTEROP","WSL_DISTRO_NAME"):
            if name in os.environ:
                safe_env[name]=os.environ[name]
        try:
            data=json.dumps(payload,ensure_ascii=False,separators=(",",":")).encode("utf-8")
            if len(data)>reader.LIMIT:
                raise ValueError("P10_REQUEST_LIMIT")
            # Separate process receives only typed public request metadata.
            # No P12 auth context or tokens are inherited. The helper handles
            # bounded polling and read-only private Git verification internally.
            args=["/usr/bin/python3","-E","-s","-B",str(self.helper)]
            kwargs=dict(input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                        timeout=reader.HELPER_TIMEOUT,env=safe_env,cwd=str(self.home),
                        check=False,shell=False)
            with preserve_controlling_tty():
                if progress is not None and os.name=="posix" and self.runner is subprocess.run:
                    with progress_pipe(progress) as fd:
                        reply=self.runner(args+["--progress-fd",str(fd)],pass_fds=(fd,),**kwargs)
                else:
                    reply=self.runner(args,**kwargs)
            if reply.returncode!=0 or len(reply.stdout)>reader.LIMIT:
                raise ValueError("P10_HELPER_FAILED")
            answer=validate_result(_load_json(reply.stdout.decode("utf-8",errors="strict")))
            if answer["identity"]=="exact" and (env is None or answer["binding"]!=reader.receipt_binding(env)
                    or answer["apply"] is not env.request.apply):
                raise ValueError("P10_BAD_RESULT")
        except KeyboardInterrupt:
            # No subsequent network calls after explicit cancellation.
            return reader.result(),approval,approval_id,"not_observed","not_observed","unavailable",history
        except subprocess.TimeoutExpired:
            answer=reader.result(diagnostic="P10_HELPER_TIMEOUT")
        except Exception:
            answer=reader.result()
        # Public run is supplementary, never the proof of a receipt.
        # A completed receipt can precede runner shutdown by a few seconds.
        run_reader=PublicRead(g.gh,30 if wait else 15,5)
        run=run_observation(g,answer["run_id"],timeout=10,read=run_reader.get)
        if wait and answer["identity"]=="exact" and answer["receipt"] in ("succeeded","previewed") and run=="active":
            for delay in (3,7,10):
                if time.monotonic()+delay>=run_reader.deadline:
                    break
                if progress: progress("対応するActionsが実行中／待機中。終了を確認しています。")
                time.sleep(delay)
                run=run_observation(g,answer["run_id"],timeout=10,read=run_reader.get)
                if run!="active": break
        recovery=run_observation(g,answer["recovery_run_id"],timeout=10,read=run_reader.get)
        # Re-observe public approval and original proof after ALL waiting.
        # The budget may leave them unavailable, never falsely verified.
        final=PublicRead(g.gh,45,207)
        final_c,final_env,final_approval,final_id,final_history=historical_public(
            g,p,state["intake"],clock,read=final.get)
        if c is not None and (final_c!=c or env!=final_env):
            if answer["identity"]=="exact":
                answer={**answer,"identity":"digest_only","project":"not_evaluated","binding":None}
        try:
            meta=g.secret_metadata(read=final.get)
            grant_meta="missing" if meta is None else (
                "match" if p["after_meta"] is not None and meta==p["after_meta"] else "different")
        except Exception:
            grant_meta="unavailable"
        return answer,final_approval,final_id,run,recovery,grant_meta,final_history


def terminal_evidence_key(state,evidence):
    """Immutable proof the owner was shown; never includes observation time.

    This compares only the particular request's evidence. An unrelated L/W
    head advance is not a reason to invalidate the owner's attestation.
    """
    p=state["pending"]
    try:
        r,approval,aid,run,recovery,meta,history=evidence
        validate_result(r)
        b=r["binding"]
        eligible=(p["stage"]=="posted" and r["receipt"] in ("succeeded","previewed")
                  and r["identity"]=="exact" and r["hold"]=="none"
                  and approval=="verified" and aid==p["approval_id"]
                  and history=="verified" and meta=="match"
                  and run in ("success","failure","completed")
                  and r["project"] in ("match","not_configured")
                  and b["request_id"]==p["request_id"] and b["digest"]==p["digest"])
        if not eligible:
            return None
        # Immutable snapshots, not references into a mutable mock or journal.
        return (p["request_id"],p["digest"],p["stage"],p["approval_id"],
                tuple(p["after_meta"]),p["expires_at"],tuple(state["intake"]),
                tuple(b[k] for k in ("repository","kind","number","revision")),
                r["identity"],r["receipt"],r["apply"],r["run_id"],r["recovery_run_id"],
                r["project"],r["hold"],approval,aid,run,recovery,meta,history)
    except (KeyError,TypeError,ValueError,AttributeError,IngressError):
        return None


def print_result(output,state,evidence,clock):
    p=state["pending"]
    result,approval,approval_id,run,recovery,meta,history=evidence
    expires=_time(p["expires_at"])
    seconds=int((expires-clock()).total_seconds())
    output(f"要求ID：{p['request_id']} ／ stage：{p['stage']}")
    output(f"grant期限：{expires.isoformat()} UTC / {expires.astimezone(JST).strftime('%Y-%m-%d %H:%M:%S')} JST")
    output(f"残り：{max(0,seconds)}秒（期限経過だけでは解除しません）")
    output("元要求："+{"verified":"履歴本文とmetadata一致","mismatch":"編集・不一致または証拠不足","unavailable":"取得不能（削除・権限・通信の区別不能）"}[history])
    output("直接承認："+APPROVAL[approval]+(f" / ID {approval_id}" if approval_id is not None else ""))
    output("L/W："+RECEIPTS[result["receipt"]]+" / "+IDENTITY[result["identity"]])
    # Display only the typed, public request identity, not private receipt data.
    try:
        validate_result(result)
        b=result["binding"]
        if b is not None and b["request_id"]==p["request_id"] and b["digest"]==p["digest"]:
            output(f"対象：{b['repository']} #{b['number']} ({b['kind']}) / revision {b['revision']}")
            output("要求digest："+b["digest"])
    except (TypeError,ValueError,KeyError,AttributeError,IngressError):
        pass
    output("実行モード："+("実更新" if result["apply"] is True else
                         "ドライラン" if result["apply"] is False else "未確認"))
    output("全体状態："+HOLDS[result["hold"]])
    output("観測時刻："+result["observed_at"]+" / "+_time(result["observed_at"]).astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST"))
    output("Project現在値："+PROJECT[result["project"]])
    output("run："+RUN[run]+(f" / https://github.com/{REPOSITORY}/actions/runs/{result['run_id']}" if result["run_id"] else ""))
    if result["recovery_run_id"]:
        output("復旧run："+RUN[recovery]+f" / https://github.com/{REPOSITORY}/actions/runs/{result['recovery_run_id']}")
    output("Secretメタデータ："+{"match":"一致","different":"未確認または変化",
        "missing":"現在未設定","unavailable":"照会不能"}[meta])
    code=result["diagnostic"]
    output("診断："+code+("："+DIAGNOSTIC_TEXT[code] if code in DIAGNOSTIC_TEXT else ""))
    eligible=terminal_evidence_key(state,evidence) is not None
    if eligible:
        output("解除候補：本人が終端・実状態を確認してTERMINAL。自動解除はしません。")
    elif p["stage"]!="posted":
        output("解除：posted未確認のためTERMINAL不可。再承認・再投稿・Secret再設定をしないでください。")
        output("旧grant失効又は撤回後、本人が既存手順で正規処置を完了した場合だけHANDLED。")
    else:
        output("解除：確認不足・不一致または未確定。本人の正規確認・処置まで保留。")
    return eligible
