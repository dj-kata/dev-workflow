"""Owner-only P10 read helper. No authorization, Project mutation or journal writes.

Only a bounded, typed result crosses the local pipe; tokens and Git content
stay in this process. The existing P11 validators remain authoritative.
"""
from __future__ import annotations

import io
import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    from . import project_api as pa
    from . import project_request_ledger as l
    from . import project_request_witness as w
    from . import project_request_git as git
    from .project_request_ingress import IngressConfig, _request_fields, _load_json, _time, _positive_id, OWNER_ID, OWNER_LOGIN
    from .project_update import Request, _expected, _desired, _check_content
except ImportError:
    import project_api as pa
    import project_request_ledger as l
    import project_request_witness as w
    import project_request_git as git
    from project_request_ingress import IngressConfig, _request_fields, _load_json, _time, _positive_id, OWNER_ID, OWNER_LOGIN
    from project_update import Request, _expected, _desired, _check_content

REPO_ID = 1513457188
LIMIT = 32768
WAIT_SECONDS = 240
WAIT_DELAYS = (0, 5, 10, 20, 30, 45, 60, 60)
SINGLE_SECONDS = 60
MAX_CONFLICT_RETRIES = 3
HELPER_TIMEOUT = 330
PROGRESS_CODES = frozenset(("READING", "WAITING", "STARTED", "PREPARE", "RECHECK",
                            "PROJECT", "OBSERVED", "STOPPED"))
# P10 only; these limits do not change P9/P11 writer behavior.
class ReadBudget:
    LIMITS = {"rest": 180, "fetch": 24, "graphql": 64}

    def __init__(self, seconds, clock=time.monotonic):
        self.clock = clock
        self.deadline = clock() + seconds
        self.counts = dict.fromkeys(self.LIMITS, 0)

    def check(self):
        require(self.clock() < self.deadline, "P10_WAIT_TIMEOUT")

    def use(self, kind):
        self.check()
        require(self.counts[kind] < self.LIMITS[kind], "P10_READ_BUDGET")
        self.counts[kind] += 1

    def remaining(self, cap):
        self.check()
        return max(.001,min(cap, self.deadline - self.clock()))

CODES = frozenset(("unverified","absent","started","previewed","succeeded","failed","stale","abandoned","aborted"))
IDENTITIES = frozenset(("exact","digest_only","negative_only","none","mismatch"))
HOLDS = frozenset(("none","orphan","witness_pending","inconsistent","unavailable"))
PROJECT_STATES = frozenset(("not_configured","not_evaluated","match","mismatch","unavailable"))
COMMENT_KEYS = ("id","issue_url","url","user","author_association","performed_via_github_app",
                "created_at","updated_at","body")


class ReaderError(Exception):
    """Fixed codes only."""


def require(ok, code="P10_INPUT_INVALID"):
    if not ok:
        raise ReaderError(code)


def now():
    return datetime.now(timezone.utc)


def timestamp(t):
    return l.canonical_created_at(t)


@dataclass(frozen=True, repr=False)
class HistoricalEvidence:
    """Deliberately not an ingress envelope or grant candidate."""
    comment_id: int
    digest: str
    created_at: datetime
    request: Request
    reported_agent: str | None
    authorization: str


def historical_target_key(repository, kind, number):
    require(repository in pa.HISTORY_REPOSITORIES, "P10_HISTORY_MISMATCH")
    return l._canonical_target_key(repository, kind, number)


def historic_request(comment, config, request_id, digest):
    """Parse at its historical creation time for inquiry ONLY, never execution."""
    try:
        created = _time(comment["created_at"])
        historical = replace(pa.load_config(), repositories=pa.HISTORY_REPOSITORIES)
        env = HistoricalEvidence(*_request_fields(comment, config, created, historical))
        require(created <= now() and env.comment_id == request_id
                and env.digest == digest and env.authorization == "individual",
                "P10_HISTORY_MISMATCH")
        return env
    except Exception:
        raise ReaderError("P10_HISTORY_UNVERIFIED") from None


def minimal_comment(comment):
    require(type(comment) is dict and all(k in comment for k in COMMENT_KEYS))
    c = {k: comment[k] for k in COMMENT_KEYS}
    if isinstance(c["user"], dict):
        c["user"] = {k:c["user"].get(k) for k in ("id","login","type")}
    if isinstance(c["performed_via_github_app"], dict):
        app = c["performed_via_github_app"]
        c["performed_via_github_app"] = {k:app.get(k) for k in ("id","slug")}
    require(len(json.dumps(c, ensure_ascii=False).encode("utf-8")) <= LIMIT)
    return c


def private_bytes(path):
    s = path.lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid()
            and s.st_mode & 0o077 == 0 and s.st_nlink == 1 and s.st_size <= LIMIT,
            "P10_PRIVATE_FILE_INVALID")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        actual = os.fstat(stream.fileno())
        require((actual.st_dev,actual.st_ino)==(s.st_dev,s.st_ino), "P10_PRIVATE_FILE_INVALID")
        raw = stream.read(LIMIT + 1)
    require(len(raw)<=LIMIT, "P10_PRIVATE_FILE_INVALID")
    return raw


def private_file(path):
    return _load_json(private_bytes(path).decode("utf-8",errors="strict"))


def private_dir(path):
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and s.st_mode & 0o077 == 0
            and not path.is_symlink(), "P10_PRIVATE_DIRECTORY_REQUIRED")


def save_private(path, data):
    private_file(path)  # never silently recreate a lost observation floor
    fd, temp = tempfile.mkstemp(prefix=".floor-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(data,stream,sort_keys=True,separators=(",",":"))
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temp,path)
        dfd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally:
        if os.path.exists(temp): os.unlink(temp)


@dataclass(frozen=True,repr=False)
class ReaderConfig:
    ledger_id: int
    ledger_anchor: str
    ledger_checkpoint: str
    witness_id: int
    witness_anchor: str
    witness_checkpoint: str
    generation: str
    provider: str
    project_id: str | None

    @classmethod
    def parse(cls, raw):
        require(type(raw) is dict and set(raw)=={"version","mode","ledger_id","ledger_anchor",
                "ledger_checkpoint","witness_id","witness_anchor","witness_checkpoint",
                "epoch","credential_provider","project_id"}
                and type(raw["version"]) is int and raw["version"]==1
                and raw["mode"]=="free-private-witness", "P10_CONFIG_INVALID")
        require(_positive_id(raw["ledger_id"]) and _positive_id(raw["witness_id"])
                and raw["ledger_id"]!=raw["witness_id"], "P10_CONFIG_INVALID")
        for k in ("ledger_anchor","ledger_checkpoint","witness_anchor","witness_checkpoint"):
            l._sha(raw[k])
        w.epoch(raw["epoch"])
        require(raw["credential_provider"] in ("secret-service","windows-dpapi","prompt"),"P10_CONFIG_INVALID")
        pid=raw["project_id"]
        require(pid is None or type(pid) is str and re.fullmatch(r"[A-Za-z0-9_+=/-]{1,256}",pid),
                "P10_CONFIG_INVALID")
        return cls(raw["ledger_id"],raw["ledger_anchor"],raw["ledger_checkpoint"],
                   raw["witness_id"],raw["witness_anchor"],raw["witness_checkpoint"],
                   raw["epoch"],raw["credential_provider"],pid)

    def identity(self):
        body=json.dumps([self.ledger_id,self.ledger_anchor,self.ledger_checkpoint,
            self.witness_id,self.witness_anchor,self.witness_checkpoint,self.generation],
            separators=(",",":")).encode("ascii")
        return hashlib.sha256(body).hexdigest()


class Floor:
    """Independent owner-pinned base; only verified forward observations replace it."""
    def __init__(self,path,config):
        self.path=path
        self.config=config
        value=private_file(path)
        require(type(value) is dict and set(value)=={"version","identity","ledger","witness"}
                and type(value["version"]) is int and value["version"]==1
                and value["identity"]==config.identity(),"P10_FLOOR_INVALID")
        self.value=value
        l._sha(value["ledger"]);l._sha(value["witness"])

    def advance(self, ls, ws):
        require(self.value["ledger"] in ls.ancestry and self.value["witness"] in ws.ancestry
                and self.config.ledger_checkpoint in ls.ancestry
                and self.config.witness_checkpoint in ws.ancestry,"P10_FLOOR_ROLLBACK")
        require(private_file(self.path)==self.value,"P10_FLOOR_CHANGED")
        new={**self.value,"ledger":ls.head,"witness":ws.head}
        if new != self.value:
            save_private(self.path,new)
            self.value=new


def read_owner_tty(slot):
    """Use the controlling terminal only; no fallback to the IPC streams."""
    import termios
    try:
        fd=os.open("/dev/tty",os.O_RDWR|os.O_NOCTTY)
    except OSError:
        raise ReaderError("P10_OWNER_TTY_REQUIRED") from None
    try:
        require(os.isatty(fd),"P10_OWNER_TTY_REQUIRED")
        old=termios.tcgetattr(fd)
        quiet=old[:]
        quiet[3]=(quiet[3] | termios.ICANON | termios.ISIG) & ~(termios.ECHO | termios.ECHONL)
        # FileIO can operate on a character device without seeking; the
        # ordinary buffered open("r+") requires a seekable stream.
        with io.TextIOWrapper(io.FileIO(fd,"r+",closefd=False),encoding="utf-8") as tty:
            try:
                termios.tcsetattr(fd,termios.TCSAFLUSH,quiet)
                tty.write(f"P10 {slot} 読取専用PAT（保存しません）: ")
                tty.flush()
                line=tty.readline(4097)
                require(line.endswith("\n"),"P10_CREDENTIAL_INPUT_INCOMPLETE")
            finally:
                termios.tcsetattr(fd,termios.TCSAFLUSH,old)
                tty.write("\n")
                tty.flush()
        return line[:-1]
    except (OSError,UnicodeError,EOFError):
        raise ReaderError("P10_CREDENTIAL_INPUT_STOPPED") from None
    finally:
        os.close(fd)


def read_credential(config, slot, *, home):
    require(slot in ("ledger","witness","project"))
    if config.provider=="secret-service":
        program=Path("/usr/bin/secret-tool")
        require(program.is_file(),"P10_CREDENTIAL_STORE_UNAVAILABLE")
        env={"PATH":"/usr/bin:/bin","HOME":str(home),"LC_ALL":"C.UTF-8"}
        for name in ("DBUS_SESSION_BUS_ADDRESS","XDG_RUNTIME_DIR","DISPLAY","WAYLAND_DISPLAY"):
            if name in os.environ:
                env[name]=os.environ[name]
        result=subprocess.run([str(program),"lookup","service","dev-workflow-p10","slot",slot],
             stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
             timeout=20,check=False,env=env)
        require(result.returncode==0 and len(result.stdout)<=4096,"P10_CREDENTIAL_UNAVAILABLE")
        value=result.stdout.decode("utf-8",errors="strict").rstrip("\r\n")
    elif config.provider=="windows-dpapi":
        # Optional owner-Windows account vault. Encrypted ciphertext is
        # stored in owner WSL permissions; only that Windows user can decrypt.
        # Never use when AI shares that Windows account. Token output is a
        # private subprocess pipe to this reader, not the terminal or P12.
        program=Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        require(program.is_file(),"P10_DPAPI_UNAVAILABLE")
        blob=private_bytes(home/".config/dev-workflow-p10"/(slot+".dpapi")).strip()
        require(re.fullmatch(rb"[0-9a-fA-F]{32,32768}",blob),"P10_DPAPI_INVALID")
        fixed=("$ErrorActionPreference='Stop';"
               "$s=ConvertTo-SecureString ([Console]::In.ReadToEnd());"
               "$b=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($s);"
               "try{[Console]::Out.Write([Runtime.InteropServices.Marshal]::PtrToStringBSTR($b))}"
               "finally{[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b)}")
        env={"PATH":"/usr/bin:/bin","HOME":str(home)}
        for name in ("WSL_INTEROP","WSL_DISTRO_NAME"):
            if name in os.environ:
                env[name]=os.environ[name]
        reply=subprocess.run([str(program),"-NoLogo","-NoProfile","-NonInteractive","-Command",fixed],
              input=blob,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
              timeout=20,check=False,env=env)
        require(reply.returncode==0 and len(reply.stdout)<=4096,"P10_DPAPI_UNAVAILABLE")
        value=reply.stdout.decode("ascii",errors="strict").rstrip("\r\n")
    else:
        # Only the child owner helper can access its controlling TTY.
        # Never put the credential in the request or response pipe.
        value=read_owner_tty(slot)
    require(type(value) is str and 0<len(value)<=4096 and not any(c.isspace() for c in value),
            "P10_CREDENTIAL_INVALID")
    if slot in ("ledger","witness"):
        require(value.startswith("github_pat_"),"P10_FINE_GRAINED_REQUIRED")
    return value


class ReadAPI:
    """Fixed private object reader. No writer API, HTTP methods are hardcoded."""
    def __init__(self, repository, branch, ident, token, *, opener=None, budget=None):
        require((repository,branch) in ((l.REPOSITORY,l.BRANCH),(git.WITNESS_REPOSITORY,git.WITNESS_BRANCH)))
        self.repository,self.branch,self.ident=repository,branch,ident
        self._token=token
        self.opener=opener or urllib.request.build_opener(l._NoRedirect())
        self.workspace=None
        self.budget=budget
        self.fetch_race_heads=set()

    def _get(self, path):
        require(path in ("","/git/ref/heads/"+self.branch))
        req=urllib.request.Request("https://api.github.com/repos/"+self.repository+path,
            headers={"Authorization":"Bearer "+self._token,"Accept":"application/vnd.github+json",
                     "X-GitHub-Api-Version":"2022-11-28","User-Agent":"dev-workflow-p10-reader"},
            method="GET")
        try:
            if self.budget:
                self.budget.use("rest")
            with self.opener.open(req,timeout=self.budget.remaining(12) if self.budget else 12) as response:
                raw=response.read(l.MAX_RESPONSE+1)
            require(len(raw)<=l.MAX_RESPONSE,"P10_RESPONSE_LIMIT")
            data=_load_json(raw.decode("utf-8",errors="strict"))
            require(type(data) is dict,"P10_RESPONSE_INVALID")
            return data
        except urllib.error.HTTPError as exc:
            if exc.code==429 or (exc.code==403 and (exc.headers.get("Retry-After") or
                                                  exc.headers.get("X-RateLimit-Remaining")=="0")):
                raise ReaderError("P10_RATE_LIMIT") from None
            raise ReaderError("P10_PRIVATE_ACCESS_UNAVAILABLE") from None
        except ReaderError:
            raise
        except Exception:
            raise ReaderError("P10_PRIVATE_ACCESS_UNAVAILABLE") from None

    def _verify_repository(self):
        data=self._get("")
        require(type(data.get("id")) is int and data["id"]==self.ident
                and data.get("full_name")==self.repository
                and data.get("private") is True and data.get("visibility")=="private"
                and type(data.get("owner")) is dict and data["owner"].get("id")==OWNER_ID
                and data["owner"].get("login")==OWNER_LOGIN,
                "P10_REPOSITORY_MISMATCH")

    def head(self):
        self._verify_repository()
        data=self._get("/git/ref/heads/"+self.branch)
        require(data.get("ref")=="refs/heads/"+self.branch and isinstance(data.get("object"),dict)
                and data["object"].get("type")=="commit","P10_REF_INVALID")
        return l._sha(data["object"].get("sha"))

    @contextmanager
    def reader(self,head):
        if self.workspace is None:
            self.workspace=git.GitHistoryWorkspace(repository=self.repository,branch=self.branch)
        if self.budget:
            self.budget.use("fetch")
        try:
            with self.workspace.reader(self,head) as reader:
                yield reader
        except l.LedgerError as exc:
            # A REST/fetch tip mismatch is only a retry candidate. Never
            # discard the REST-seen commit: later fully validated history
            # must contain it, or the observation is a rollback/fork.
            if str(exc) == "LEDGER_FETCH_HEAD_CHANGED":
                self.fetch_race_heads.add(head)
                # The fetched local ref is another observed tip. A later
                # cached REST head must not bypass this fence. Read only the
                # existing local ref (no extra network request).
                if self.budget:
                    self.budget.check()
                lines=git._local(self.workspace.repo,self.workspace.env,
                                 ["rev-parse","--verify",git.LOCAL_REF+"^{commit}"]).splitlines()
                require(len(lines)==1,"P10_REF_INVALID")
                self.fetch_race_heads.add(l._sha(lines[0].decode("ascii")))
            raise

    def close(self):
        if self.workspace:
            self.workspace.close()
            self.workspace=None


class ReadProjectClient(pa.GraphQLClient):
    """Only the fixed lookup documents, never arbitrary or mutation query."""
    def __init__(self, token, *, budget=None, **kw):
        self.budget=budget
        super().__init__(token, attempts=1, **kw)
        transport=self._opener
        owner=self
        class ReadBound:
            def open(self, req, timeout):
                try:
                    return transport.open(req,timeout=owner.budget.remaining(timeout) if owner.budget else timeout)
                except urllib.error.HTTPError as exc:
                    if exc.code==429 or (exc.code==403 and (exc.headers.get("Retry-After") is not None
                                                         or exc.headers.get("X-RateLimit-Remaining")=="0")):
                        # Stop rather than sending another call before Retry-After.
                        raise ReaderError("P10_RATE_LIMIT") from None
                    raise
        self._opener=ReadBound()

    def call(self,query,variables,*,mutation=False):
        require(not mutation and query in (pa.PROJECT_QUERY,pa.FIELDS_QUERY,pa.CONTENT_QUERY,
                 pa.CONTENT_ITEMS_QUERY,pa.ITEM_QUERY),"P10_PROJECT_MUTATION_FORBIDDEN")
        if self.budget:
            self.budget.use("graphql")
        return super().call(query,variables,mutation=False)


def project_current(api, pinned_id, env, record):
    if api is None:
        return "not_configured" if pinned_id is None else "unavailable"
    if env is None or record is None or record.state not in ("previewed","succeeded"):
        return "not_evaluated"
    try:
        q=env.request
        schema=api.resolve()
        require(schema.id==pinned_id,"P10_PROJECT_ID_MISMATCH")
        content=api.content(q.repository,q.number,q.kind)
        _check_content(content,q)
        registered=api.find(schema,content)
        require(registered is not None,"P10_PROJECT_ITEM_MISSING")
        item=api.read_item(schema,registered)
        expected=_expected(api.config,schema,q)
        require(set(expected)=={"status","category","action","next_step"},"P10_EXPECTATION_INVALID")
        desired={**expected,**(_desired(api.config,schema,q,None) if q.apply else {})}
        same=all(item.values[k]==v for k,v in desired.items())
        # Re-read schema/content/item and ensure the observation has not
        # changed during its separate query sequence.
        if (api.resolve()!=schema or api.content(q.repository,q.number,q.kind)!=content
                or api.find(schema,content)!=registered or api.read_item(schema,registered)!=item):
            return "mismatch"
        return "match" if same else "mismatch"
    except (pa.ProjectError, ReaderError) as exc:
        if isinstance(exc,ReaderError) and str(exc) in ("P10_READ_BUDGET","P10_WAIT_TIMEOUT"):
            raise
        if isinstance(exc,pa.ProjectError) and exc.code=="API_RATE_LIMIT":
            raise ReaderError("P10_RATE_LIMIT") from None
        if isinstance(exc,pa.ProjectError) and exc.exit_code==4:
            return "mismatch"
        return "unavailable"


def receipt_binding(env):
    q=env.request
    return dict(request_id=env.comment_id,digest=env.digest,repository=q.repository,
                kind=q.kind,number=q.number,revision=q.expected_revision)


def result(*,binding=None,receipt="unverified",identity="none",hold="unavailable",project="not_evaluated",
           run_id=None,recovery_run_id=None,apply=None,diagnostic="P10_LOOKUP_UNAVAILABLE"):
    return dict(binding=binding,receipt=receipt,identity=identity,hold=hold,project=project,run_id=run_id,
                recovery_run_id=recovery_run_id,apply=apply,diagnostic=diagnostic,
                observed_at=timestamp(now()))


class ObservedHeadsAPI:
    """Inquiry-local fence around every head read, including pair's rereads.

    Only the existing immutable history validators can establish ancestry.
    Observed tips themselves are never accepted as a validated floor.
    """
    def __init__(self,api,verified):
        self._api=api
        self._verified_snapshot=verified
        self.observed_heads=set()
        self._last_head=None

    def head(self):
        head=l._sha(self._api.head())
        snapshot=self._verified_snapshot()
        # A definite previously seen tip reappearing after a different tip,
        # or an already validated older ancestor, is not a forward race.
        # Keep the complete set even if the underlying REST view later
        # oscillates back to a new head.
        require((head==self._last_head or head not in self.observed_heads)
                and (snapshot is None or head==snapshot.head or head not in snapshot.ancestry),
                "P10_FLOOR_ROLLBACK")
        self.observed_heads.add(head)
        self._last_head=head
        return head

    def __getattr__(self,name):
        # P10 constructs only read-only APIs. Keep their existing local
        # reader/cache/close behavior; do not wrap or alter writer instances.
        return getattr(self._api,name)


def track_heads(book):
    # Scope is the owner result helper's single inquiry/book. All its
    # retries and both sides of the Project lookup share these observations.
    if not isinstance(book.api,ObservedHeadsAPI):
        book.api=ObservedHeadsAPI(book.api,lambda:book._verified)
    if not isinstance(book.witness.api,ObservedHeadsAPI):
        book.witness.api=ObservedHeadsAPI(book.witness.api,lambda:book.witness._verified)


def check_prefixes(book, floor, ls=None, ws=None, *, observation_fences=True):
    # Even during a mixed observation the independently validated per-repo
    # prefixes remain rollback fences. Do not reset them to obtain a match.
    for name, snap, api in (("ledger",ls,book.api),("witness",ws,book.witness.api)):
        if snap is None:
            continue
        require(floor.value[name] in snap.ancestry
                and getattr(floor.config,name+"_checkpoint") in snap.ancestry,
                "P10_FLOOR_ROLLBACK")
        if observation_fences:
            require((api.observed_heads | getattr(api,"fetch_race_heads",set())) <= snap.ancestry,
                    "P10_FLOOR_ROLLBACK")


def checked_pair(book, floor):
    track_heads(book)
    try:
        ls,ws=book.pair(allow_pending=True)
    except l.LedgerError as exc:
        code=str(exc)
        ls,ws=book._verified,book.witness._verified
        # These caches may precede an observed new head. The old validated
        # floor still applies now; prove all volatile fences only against
        # the next complete pair, never erase them to make this pass.
        check_prefixes(book,floor,ls,ws,observation_fences=False)
        if code=="LEDGER_FETCH_HEAD_CHANGED":
            # The transport has retained both requested and fetched tips.
            # A later successful pair must prove both are ancestors.
            raise ReaderError("P10_OBSERVATION_CHANGED") from None
        if code in ("WITNESS_HEAD_CHANGED","WITNESS_LEDGER_OPERATION_MISMATCH",
                    "WITNESS_LEDGER_HISTORY_MISMATCH") and ls is not None and ws is not None:
            # A stable mismatch is corruption, not transient. Only a new
            # REST head is a reason to revalidate. The tracking adapters
            # retain these rereads as well as the pair's own head checks.
            # Ancestry of BOTH prior validated snapshots is enforced by
            # the existing readers.
            lh,wh=book.api.head(),book.witness.api.head()
            if lh!=ls.head or wh!=ws.head:
                raise ReaderError("P10_OBSERVATION_CHANGED") from None
        raise
    check_prefixes(book,floor,ls,ws)
    return ls,ws


def observe(book, floor, ident, digest, env, *, project=None,pinned_project=None,
            budget=None,progress=lambda code:None):
    try:
        ls,ws=checked_pair(book,floor)
        if ws.pending is not None:
            return result(hold="witness_pending",diagnostic="P10_WITNESS_PREPARE")
        hold="orphan" if set(ls.started)-set(ls.terminal) else "none"
        record=ls.terminal.get(ident) or ls.started.get(ident)
        def accepted(**kw):
            # Persist only a fully checked pair, never an intermediate
            # observation that failed the post-Project L/W recheck.
            if budget: budget.check()
            floor.advance(ls,ws)
            return result(**kw)
        if record is None:
            if w.request_key(ident) in ws.aborted:
                return accepted(receipt="aborted",identity="negative_only",hold=hold,
                              diagnostic="P10_ABORT_NEGATIVE_ONLY")
            return accepted(receipt="absent",identity="none",hold=hold,
                          diagnostic="P10_NO_RECORD_OBSERVED")
        if record.digest != digest:
            return result(identity="mismatch",hold=hold,diagnostic="P10_DIGEST_MISMATCH")
        identity="digest_only"
        if env is not None:
            q=env.request
            if (record.target_key!=historical_target_key(q.repository,q.kind,q.number)
                    or record.request_created_at!=timestamp(env.created_at) or record.apply is not q.apply):
                return result(identity="mismatch",hold=hold,diagnostic="P10_RECORD_MISMATCH")
            identity="exact"
        project_read=project is not None and env is not None and record.state in ("previewed","succeeded")
        if project_read:
            progress("PROJECT")
        project_state=project_current(project,pinned_project,env,record)
        if project_read or project_state in ("match","mismatch"):
            final_l, final_w=checked_pair(book,floor)
            if (final_l.head!=ls.head or final_w.head!=ws.head or final_w.pending is not None):
                # Both pairs were validated, including ancestry. Discard
                # the entire previous Project observation and try anew.
                raise ReaderError("P10_OBSERVATION_CHANGED")
        return accepted(binding=receipt_binding(env) if identity=="exact" else None,
                      receipt=record.state,identity=identity,hold=hold,project=project_state,
                      run_id=record.run_id,recovery_run_id=record.recovery_run_id,apply=record.apply,
                      diagnostic="P10_RECEIPT_OBSERVED")
    except ReaderError as exc:
        code=str(exc)
        inconsistent=("P10_FLOOR_ROLLBACK","P10_FLOOR_CHANGED","P10_REPOSITORY_MISMATCH",
                      "P10_REF_INVALID","P10_OBSERVATION_CHANGED")
        known=inconsistent+("P10_RATE_LIMIT","P10_READ_BUDGET","P10_WAIT_TIMEOUT",
                            "P10_PRIVATE_ACCESS_UNAVAILABLE")
        return result(hold="inconsistent" if code in inconsistent else "unavailable",
                      diagnostic=code if code in known else "P10_LOOKUP_UNAVAILABLE")
    except l.LedgerError as exc:
        code=str(exc)
        if code in ("LEDGER_FETCH_TIMEOUT","LEDGER_FETCH_FAILED","LEDGER_LOCAL_GIT_FAILED"):
            return result(diagnostic="P10_GIT_FETCH_RECHECK")
        if code=="LEDGER_API_FAILED":
            return result(diagnostic="P10_PRIVATE_ACCESS_UNAVAILABLE")
        if code in ("LEDGER_CHECKPOINT_NOT_REACHED","WITNESS_CHECKPOINT_NOT_REACHED"):
            return result(hold="inconsistent",diagnostic="P10_FLOOR_ROLLBACK")
        return result(hold="inconsistent",diagnostic="P10_LEDGER_INCONSISTENT")
    except Exception:
        return result()


def validate_input(value):
    require(type(value) is dict and set(value)=={"request_id","digest","intake","comment","wait"}
            and _positive_id(value["request_id"]) and type(value["wait"]) is bool
            and type(value["intake"]) is list and len(value["intake"])==2
            and all(_positive_id(x) for x in value["intake"]))
    l._digest(value["digest"])
    config=IngressConfig(REPO_ID,*value["intake"])
    env=None
    if value["comment"] is not None:
        c=minimal_comment(value["comment"])
        env=historic_request(c,config,value["request_id"],value["digest"])
    return env


def poll(book,floor,request,env,*,project=None,pinned_project=None,clock=time.monotonic,
         sleep=time.sleep,budget=None,progress=lambda code:None):
    deadline=budget.deadline if budget else clock()+(WAIT_SECONDS if request["wait"] else SINGLE_SECONDS)
    last=result()
    delays=iter(WAIT_DELAYS if request["wait"] else (0,))
    delay=next(delays)
    conflicts=0
    while True:
        if clock()+delay>=deadline:
            break
        if delay:
            sleep(delay)
        progress("READING")
        last=observe(book,floor,request["request_id"],request["digest"],env,
                     project=project,pinned_project=pinned_project,budget=budget,progress=progress)
        if clock()>=deadline:
            return result(diagnostic="P10_WAIT_TIMEOUT")
        if last["diagnostic"]=="P10_OBSERVATION_CHANGED":
            conflicts+=1
            if conflicts>MAX_CONFLICT_RETRIES:
                return result(hold="inconsistent",diagnostic="P10_OBSERVATION_RETRY_LIMIT")
            progress("RECHECK")
            delay=(1,2,4)[conflicts-1]
            continue
        if (last["hold"] in ("inconsistent","unavailable") or last["identity"]=="mismatch"):
            progress("STOPPED")
            return last
        if last["hold"]=="witness_pending":
            progress("PREPARE")
        elif last["receipt"]=="started":
            progress("STARTED")
        elif last["receipt"]=="absent":
            progress("WAITING")
        else:
            progress("OBSERVED")
            return last
        delay=next(delays,None)
        if delay is None:
            break
    if last["diagnostic"]=="P10_OBSERVATION_CHANGED":
        return result(hold="inconsistent",diagnostic="P10_OBSERVATION_RETRY_LIMIT")
    if request["wait"]:
        # Keep verified nonterminal evidence distinct from action success.
        last={**last,"diagnostic":"P10_WAIT_TIMEOUT"}
    return last


@contextmanager
def floor_lock(directory):
    import fcntl
    path=directory/"reader.lock"
    fd=os.open(path,os.O_CREAT|os.O_RDWR|getattr(os,"O_NOFOLLOW",0),0o600)
    try:
        st=os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid()
                and st.st_mode&0o077==0 and st.st_nlink==1,"P10_FLOOR_LOCK_INVALID")
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def main():
    book=None
    fd=None
    if len(sys.argv)==3 and sys.argv[1]=="--progress-fd" and sys.argv[2].isdecimal():
        candidate=int(sys.argv[2])
        if candidate>2:
            fd=candidate
    def progress(code):
        if fd is not None and code in PROGRESS_CODES:
            try: os.write(fd,(code+"\n").encode("ascii"))
            except OSError: pass
    try:
        require(os.name=="posix" and sys.platform.startswith("linux"))
        require(not any(os.environ.get(k) for k in ("GH_TOKEN","GITHUB_TOKEN","GITHUB_ACTIONS","CI",
                "GH_ENTERPRISE_TOKEN","GITHUB_ENTERPRISE_TOKEN","PROJECT_TOKEN")))
        home=Path.home().resolve()
        install=home/".local/lib/dev-workflow-p12"
        require(Path(__file__).resolve()==install/"tools/project_result_reader.py")
        private_dir(install)
        directory=home/".config/dev-workflow-p10"
        private_dir(directory)
        raw=sys.stdin.buffer.read(LIMIT+1)
        require(len(raw)<=LIMIT)
        request=_load_json(raw.decode("utf-8",errors="strict"))
        env=validate_input(request)
        with floor_lock(directory):
            config=ReaderConfig.parse(private_file(directory/"reader.json"))
            floor=Floor(directory/"floor.json",config)
            lt=read_credential(config,"ledger",home=home);wt=read_credential(config,"witness",home=home)
            require(lt!=wt,"P10_TOKEN_SEPARATION_REQUIRED")
            la=ReadAPI(l.REPOSITORY,l.BRANCH,config.ledger_id,lt)
            wa=ReadAPI(git.WITNESS_REPOSITORY,git.WITNESS_BRANCH,config.witness_id,wt)
            book=w.WitnessLedger(la,config.ledger_anchor,
                w.Witness(wa,config.witness_anchor,ledger_id=config.ledger_id,
                    ledger_anchor=config.ledger_anchor,generation=config.generation,checkpoint=floor.value["witness"]),
                checkpoint=floor.value["ledger"])
            project=None
            if config.project_id:
                try:
                    pt=read_credential(config,"project",home=home)
                    require(pt!=lt and pt!=wt,"P10_TOKEN_SEPARATION_REQUIRED")
                    project=pa.HistoryProjectAPI(ReadProjectClient(pt), pa.load_config())
                except Exception as exc:
                    # An interrupted interactive entry stops the entire
                    # helper, rather than reading private state afterwards.
                    if config.provider=="prompt" and isinstance(exc,ReaderError) and str(exc) in (
                            "P10_OWNER_TTY_REQUIRED","P10_CREDENTIAL_INPUT_STOPPED","P10_CREDENTIAL_INPUT_INCOMPLETE"):
                        raise
                    # Optional read scope cannot obscure a verified Ledger
                    # observation. A missing/invalid token is not read auth.
                    project=None
            budget=ReadBudget(WAIT_SECONDS if request["wait"] else SINGLE_SECONDS)
            la.budget=wa.budget=budget
            if project is not None:
                project.client.budget=budget
            answer=poll(book,floor,request,env,project=project,pinned_project=config.project_id,
                        budget=budget,progress=progress)
    except ReaderError as exc:
        code=str(exc)
        answer=result(hold="inconsistent" if code in ("P10_FLOOR_INVALID","P10_FLOOR_ROLLBACK","P10_FLOOR_CHANGED") else "unavailable",
                      diagnostic=code if code in ("P10_FLOOR_INVALID","P10_FLOOR_ROLLBACK","P10_FLOOR_CHANGED",
                           "P10_RATE_LIMIT","P10_PRIVATE_ACCESS_UNAVAILABLE","P10_WAIT_TIMEOUT","P10_READ_BUDGET")
                      else "P10_LOOKUP_UNAVAILABLE")
    except (Exception,KeyboardInterrupt):
        answer=result()
    finally:
        if book:
            try: book.close()
            except Exception: answer=result()
    print(json.dumps(answer,ensure_ascii=True,separators=(",",":")))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
