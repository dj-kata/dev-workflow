"""B1: reviewed individual targets only. Data from GitHub is never executable."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

OWNER = "dj-kata"
OWNER_ID = 61326119
CENTRAL = OWNER + "/dev-workflow"
CENTRAL_ID = 1513457188
ROOT = "repos/" + CENTRAL
API = "https://api.github.com/"
NEW = {OWNER + "/stream_helper_core": 1502753316, OWNER + "/inf_daken_counter_obsw": 612624392}
ANCHOR = "24bbc2ed714e134da30e0b012e4f614dca4b8625"
PATH = "tools/project_individual_control.json"
CONTROL_PATH = Path(__file__).with_name("project_individual_control.json")
PHASES = {"disabled": ("dry-run",), "dry-run": ("disabled", "apply"), "apply": ("disabled",)}
MAX_SIZE = 16384


class ControlError(Exception):
    """Fixed denial. Never pass remote or local data into the message."""


def require(ok):
    if not ok:
        raise ControlError("B1_CONTROL_RECHECK")


def checked(fn):
    @wraps(fn)
    def bounded(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ControlError:
            raise
        except Exception:
            raise ControlError("B1_CONTROL_RECHECK") from None
    return bounded


def ident(x):
    return type(x) is int and 0 < x < 2**63


def sha(x, size=40):
    return type(x) is str and re.fullmatch("[a-f0-9]{%d}" % size, x) is not None


def utc(s):
    require(type(s) is str and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", s))
    return datetime.fromisoformat(s[:-1] + "+00:00")


def stamp(d):
    return d.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def digest(obj):
    return hashlib.sha256(canonical(obj)).hexdigest()


@checked
def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result
    require(type(raw) is bytes and 0 < len(raw) <= MAX_SIZE)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda _: require(False))


def initial(repo):
    return dict(repository_id=NEW[repo], generation=0, phase="disabled", control_pr=None,
                previous_record_hash=None)


def row_ok(repo, row):
    require(type(row) is dict and row.keys() == initial(repo).keys()
            and ident(row["repository_id"]) and row["repository_id"] == NEW[repo]
            and type(row["generation"]) is int)
    if row["generation"] == 0:
        require(row == initial(repo))
    else:
        require(ident(row["generation"]) and row["phase"] in PHASES
                and ident(row["control_pr"]) and sha(row["previous_record_hash"], 64))


@checked
def rows(raw, only=None):
    data = decode(raw)
    require(data.keys() == {"version", "repositories"} and type(data["version"]) is int
            and data["version"] == 1 and data["repositories"].keys() == NEW.keys())
    for repo in NEW if only is None else (only,):
        row_ok(repo, data["repositories"][repo])
    return data["repositories"]


@checked
def transition(before, after, pr):
    changed = [name for name in NEW if before[name] != after[name]]
    require(len(changed) == 1 and ident(pr))
    name = changed[0]
    old, new = before[name], after[name]
    row_ok(name, old)
    row_ok(name, new)
    require(new["control_pr"] == pr and new["generation"] == old["generation"] + 1
            and new["previous_record_hash"] == digest(old) and new["phase"] in PHASES[old["phase"]])
    return name


def central(repo):
    require(repo["full_name"] == CENTRAL and ident(repo["id"]) and repo["id"] == CENTRAL_ID
            and repo["private"] is False)


def latest(get):
    endpoint = ROOT + "/git/ref/heads/main"
    ref = get(endpoint)
    require(ref["ref"] == "refs/heads/main" and ref["url"] == API + ROOT + "/git/refs/heads/main"
            and ref["object"]["type"] == "commit" and sha(ref["object"]["sha"]))
    return ref["object"]["sha"]


def pull(get, number):
    require(ident(number))
    endpoint = ROOT + "/pulls/" + str(number)
    data = get(endpoint)
    central(data["base"]["repo"])
    central(data["head"]["repo"])
    require(data["url"] == API + endpoint and data["base"]["ref"] == "main"
            and ident(data["number"]) and data["number"] == number
            and data["merged"] is True and data["state"] == "closed"
            and data["merged_by"]["login"] == OWNER and ident(data["merged_by"]["id"])
            and data["merged_by"]["id"] == OWNER_ID and sha(data["merge_commit_sha"])
            and sha(data["head"]["sha"]))
    return data["merge_commit_sha"], data["head"]["sha"], utc(data["merged_at"])


@dataclass(frozen=True)
class GrantV2:
    repository: str
    repository_id: int
    generation: int
    phase: str
    record_hash: str
    control_pr: int
    merge_sha: str
    merged_at: datetime
    head_sha: str
    base_sha: str
    blob_sha: str
    main_sha: str
    request_id: int
    digest: str
    kind: str
    number: int
    apply: bool
    issued_at: datetime
    not_before: datetime
    expires_at: datetime

    @classmethod
    @checked
    def parse(cls, raw):
        require(type(raw) is str)
        data = decode(raw.encode("utf-8"))
        require(type(data["version"]) is int and data.pop("version") == 2
                and data.pop("decision") == "approve")
        for key in ("not_before", "issued_at", "expires_at", "merged_at"):
            data[key] = utc(data[key])
        obj = cls(**data)
        require(ident(obj.repository_id) and NEW[obj.repository] == obj.repository_id
                and ident(obj.request_id) and sha(obj.digest, 64) and obj.kind in ("issue", "pr")
                and ident(obj.number) and obj.number < 2**31 and type(obj.apply) is bool
                and ident(obj.generation) and obj.phase in ("dry-run", "apply")
                and (not obj.apply or obj.phase == "apply") and ident(obj.control_pr)
                and sha(obj.record_hash, 64) and all(sha(x) for x in
                    (obj.main_sha, obj.merge_sha, obj.head_sha, obj.base_sha, obj.blob_sha))
                and len({obj.base_sha, obj.head_sha, obj.merge_sha}) == 3
                and obj.merged_at < obj.not_before <= obj.issued_at < obj.expires_at
                and obj.issued_at - obj.not_before <= timedelta(seconds=1)
                and obj.expires_at <= obj.issued_at + timedelta(seconds=600))
        return obj

    def allows(self, envelope, approval, now):
        if approval is None or envelope.authorization != "individual":
            return False
        q = envelope.request
        return (self.request_id == envelope.comment_id == approval.request_id
                and self.digest == envelope.digest == approval.digest
                and (self.repository, self.kind, self.number) == (q.repository, q.kind, q.number)
                and type(q.number) is int and self.apply is q.apply
                and self.merged_at.replace(microsecond=0) < envelope.created_at.replace(microsecond=0)
                < approval.created_at.replace(microsecond=0)
                and envelope.created_at < self.issued_at <= now < self.expires_at
                <= envelope.created_at + timedelta(days=1)
                and self.not_before <= approval.created_at <= now
                and self.issued_at.replace(microsecond=0) <= approval.created_at)

    @checked
    def verify_checkout(self, main_sha):
        """Check the first-parent chain in the fresh full Actions checkout."""
        repo = CONTROL_PATH.parent.parent
        require(sha(main_sha) and main_sha == self.main_sha)
        require(git_read(repo, "rev-parse", "HEAD").decode().strip() == main_sha)
        require(git_read(repo, "rev-parse", "--is-shallow-repository") == b"false\n")
        require(not os.path.lexists(repo / ".git/info/grafts"))
        lineage = git_read(repo, "rev-list", "--first-parent", main_sha).decode().split()
        require(self.merge_sha in lineage and ANCHOR in lineage
                and lineage.index(self.merge_sha) < lineage.index(ANCHOR))
        require(git_read(repo, "rev-list", "-1", "--parents", self.merge_sha).decode().split()
                == [self.merge_sha, self.base_sha, self.head_sha])
        require(check_proposal(repo, self.base_sha, self.head_sha, self.control_pr) == self.repository)
        change_only(repo, self.base_sha, self.merge_sha)
        require(file_at(repo, self.head_sha) == file_at(repo, self.merge_sha))
        require(git_read(repo, "rev-parse", self.merge_sha + ":" + PATH).decode().strip() == self.blob_sha)
        require(file_at(repo, main_sha) == CONTROL_PATH.read_bytes())
        changes = git_read(repo, "log", "--first-parent", "--no-patch", "--format=%H",
                           self.merge_sha + ".." + main_sha, "--", PATH).decode().split()
        require(len(changes) <= 256)
        for revision in [self.merge_sha, *changes]:
            require(digest(rows(file_at(repo, revision))[self.repository]) == self.record_hash)

    @checked
    def validate_live(self, get, main_sha, run_id, clock):
        require(main_sha == self.main_sha and not CONTROL_PATH.is_symlink()
                and CONTROL_PATH.is_file() and CONTROL_PATH.stat().st_size <= MAX_SIZE)
        row = rows(CONTROL_PATH.read_bytes(), self.repository)[self.repository]
        require(row["generation"] == self.generation and row["phase"] == self.phase
                and row["control_pr"] == self.control_pr and digest(row) == self.record_hash)
        if run_id is not None:
            require(ident(run_id))
            self.verify_checkout(main_sha)
            run = get(ROOT + "/actions/runs/" + str(run_id))
            central(run["repository"])
            require(ident(run["id"]) and run["id"] == run_id
                    and run["head_branch"] == "main" and run["head_sha"] == main_sha
                    and run["path"] == ".github/workflows/project-requests.yml"
                    and run["event"] in ("schedule", "workflow_dispatch", "issue_comment")
                    and type(run["run_attempt"]) is int and run["run_attempt"] == 1
                    and run["status"] == "in_progress")
            commit = get(ROOT + "/commits/" + self.merge_sha)
            require(commit["sha"] == self.merge_sha
                    and [item["sha"] for item in commit["parents"]] == [self.base_sha, self.head_sha]
                    and type(commit["files"]) is list and len(commit["files"]) == 1)
            change = commit["files"][0]
            require(change["filename"] == PATH and change["status"] == "modified"
                    and change["sha"] == self.blob_sha)
            created = utc(run["created_at"])
            require(self.merged_at.replace(microsecond=0) < created.replace(microsecond=0)
                    and created <= clock())
        require(pull(get, self.control_pr) == (self.merge_sha, self.head_sha, self.merged_at))
        require(latest(get) == main_sha and self.issued_at <= clock() < self.expires_at)
        return created if run_id is not None else None


def git_read(repo, *args):
    """Owner-controlled public clone, no worktree/index use or lazy fetch."""
    require(repo.is_absolute() and repo.is_dir() and not repo.is_symlink())
    p = subprocess.run(["/usr/bin/git", "--no-replace-objects", *args],
                       env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1",
                            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": ""},
                       cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=20, check=False)
    require(p.returncode == 0 and len(p.stdout) <= 2**20)
    return p.stdout


def file_at(repo, commit):
    require(sha(commit))
    entry = git_read(repo, "ls-tree", commit, "--", PATH)
    require(entry.startswith(b"100644 blob "))
    return git_read(repo, "show", commit + ":" + PATH)


def change_only(repo, base, tip):
    require(sha(base) and sha(tip))
    require(git_read(repo, "diff-tree", "--no-renames", "--no-commit-id", "--name-only",
                     "-r", "-z", base, tip) == PATH.encode() + b"\0")


@checked
def check_proposal(repo, base, tip, number):
    """Offline review/CI before merge; not a substitute for acceptance."""
    change_only(repo, base, tip)
    require(git_read(repo, "rev-list", "-1", "--parents", tip).decode().split() == [tip, base])
    old, new = file_at(repo, base), file_at(repo, tip)
    require(new == canonical(decode(new)) + b"\n")
    return transition(rows(old), rows(new), number)


@checked
def audit(repo, main, target, get, previous=None, seals=None):
    """Replay every control change since PR-A, under the installed verifier."""
    require(target in NEW and sha(main))
    require(git_read(repo, "rev-parse", "--is-shallow-repository") == b"false\n")
    git_dir = Path(git_read(repo, "rev-parse", "--absolute-git-dir").decode().strip())
    require(not os.path.lexists(git_dir / "info/grafts") and (repo / ".git") == git_dir)
    lineage = git_read(repo, "rev-list", "--first-parent", main).decode().split()
    require(ANCHOR in lineage and lineage[0] == main)
    chain = list(reversed(lineage[:lineage.index(ANCHOR)]))
    if previous:
        require(previous["main_sha"] in chain)
    changes = git_read(repo, "log", "--first-parent", "--no-patch",
                       "--format=%H", ANCHOR + ".." + main, "--", PATH).decode().split()
    changes.reverse()
    require(changes and len(changes) <= 257 and all(c in chain for c in changes))
    baseline = {r: initial(r) for r in NEW}
    require(rows(file_at(repo, changes[0])) == baseline)
    old = baseline
    proof = dict(row=initial(target), main_sha=main, merge_sha=changes[0],
                 merged_at=None, head_sha=None, base_sha=None, blob_sha=None)
    seen = [proof]
    used = set()
    for commit in changes[1:]:
        now = rows(file_at(repo, commit))
        changed = [r for r in NEW if old[r] != now[r]]
        require(len(changed) == 1)
        name = changed[0]
        number = now[name]["control_pr"]
        require(transition(old, now, number) == name and number not in used)
        used.add(number)
        parents = git_read(repo, "rev-list", "-1", "--parents", commit).decode().split()
        require(len(parents) == 3 and parents[0] == commit)
        _, base, head = parents
        require(check_proposal(repo, base, head, number) == name)
        change_only(repo, base, commit)
        require(file_at(repo, head) == file_at(repo, commit))
        if name == target:
            merged, source, at = pull(get, number)
            require((merged, source) == (commit, head))
            require(not proof["merged_at"] or utc(proof["merged_at"]) < at)
            proof = dict(row=now[name], main_sha=main, merge_sha=commit, merged_at=stamp(at),
                         head_sha=head, base_sha=base,
                         blob_sha=git_read(repo, "rev-parse", commit + ":" + PATH).decode().strip())
            seen.append(proof)
        old = now
    require(rows(file_at(repo, main)) == old)
    for generation, value in (seals or {}).items():
        require(generation < len(seen) and seal_value(seen[generation]) == value)
    if previous:
        require(dict(previous, main_sha=main) in seen
                and rows(file_at(repo, previous["main_sha"]))[target] == previous["row"])
    return proof


def local_path(store, repo):
    require(store.locked)
    return store.directory / ("b1-" + str(NEW[repo]) + ".json")


def generation_seals(store, repo):
    # Never replace a recorded generation. Keep an independent local lower
    # bound even when the mutable floor is accidentally restored in isolation.
    prefix = "b1-" + str(NEW[repo]) + "-g"
    seals = {}
    for path in store.directory.glob(prefix + "*"):
        store._private(path)
        n = path.name[len(prefix):]
        require(re.fullmatch("0|[1-9][0-9]{0,18}", n) and path.stat().st_size == 64)
        value = path.read_text(encoding="ascii")
        require(sha(value, 64))
        seals[int(n)] = value
    return seals


def seal_value(proof):
    return digest({k: v for k, v in proof.items() if k != "main_sha"})


@checked
def floor(store, repo, *, recovering=False):
    path = local_path(store, repo)
    seals = generation_seals(store, repo)
    if not os.path.lexists(path):
        require(not seals or recovering)
        return None
    store._private(path)
    require(path.stat().st_size <= MAX_SIZE)
    record = decode(path.read_bytes())
    require(record.keys() == {"proof", "drained", "expiry", "check"})
    check = record.pop("check")
    require(check == digest(record) and type(record["drained"]) is bool)
    if record["expiry"] is not None:
        utc(record["expiry"])
    p = record["proof"]
    require(p.keys() == {"row", "main_sha", "merge_sha", "head_sha", "base_sha", "blob_sha", "merged_at"})
    row_ok(repo, p["row"])
    require(seals and max(seals) == p["row"]["generation"]
            and seals[max(seals)] == seal_value(p))
    require(sha(p["main_sha"]) and sha(p["merge_sha"]))
    if p["row"]["generation"]:
        require(sha(p["base_sha"]) and sha(p["head_sha"]) and sha(p["blob_sha"]))
        utc(p["merged_at"])
    else:
        require(p["base_sha"] is p["head_sha"] is p["merged_at"] is p["blob_sha"] is None)
    require(not record["drained"] or p["row"]["phase"] == "disabled")
    return record


@checked
def save(store, repo, record):
    path = local_path(store, repo)
    if os.path.lexists(path):
        store._private(path)
    seals = generation_seals(store, repo)
    g = record["proof"]["row"]["generation"]
    require(not seals or g >= max(seals))
    value = seal_value(record["proof"])
    if g in seals:
        require(value == seals[g])
    else:
        target = path.with_name(f"b1-{NEW[repo]}-g{g}")
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(value.encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
    fd, tmp = tempfile.mkstemp(dir=store.directory, prefix=".generation-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(canonical(dict(record, check=digest(record))))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        require(floor(store, repo) == record)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


@checked
def read_proof(store, repo, main, get):
    state = floor(store, repo)
    require(state is not None)
    p = state["proof"]
    row = p["row"]
    require(row["phase"] != "disabled" and sha(main))
    response = get(ROOT + "/contents/" + PATH + "?ref=" + main)
    require(response["type"] == "file" and response["encoding"] == "base64"
            and response["path"] == PATH and len(response["content"]) <= MAX_SIZE * 2)
    raw = base64.b64decode(response["content"].replace("\n", ""), validate=True)
    require(rows(raw, repo)[repo] == row)
    require(pull(get, row["control_pr"]) == (p["merge_sha"], p["head_sha"], utc(p["merged_at"])))
    require(latest(get) == main)
    return p


def eligible(p, env, context):
    boundary = max(utc(p["merged_at"]), context.not_before)
    if env.request.apply:
        if context.apply_not_before is None or p["row"]["phase"] != "apply":
            return False
        boundary = max(boundary, context.apply_not_before)
    return (p["row"]["phase"] in ("apply", "dry-run")
            and env.created_at.replace(microsecond=0) > boundary.replace(microsecond=0))


@checked
def issue(p, env, context, now, expiry):
    q = env.request
    row = p["row"]
    require(eligible(p, env, context) and now.replace(microsecond=0) > env.created_at)
    data = dict(version=2, decision="approve", repository=q.repository,
                repository_id=row["repository_id"], generation=row["generation"], phase=row["phase"],
                record_hash=digest(row), control_pr=row["control_pr"], merge_sha=p["merge_sha"],
                merged_at=p["merged_at"], base_sha=p["base_sha"], head_sha=p["head_sha"],
                blob_sha=p["blob_sha"], main_sha=context.main, request_id=env.comment_id, digest=env.digest, kind=q.kind,
                number=q.number, apply=q.apply, issued_at=stamp(now),
                not_before=stamp(now.replace(microsecond=0)), expires_at=stamp(expiry))
    GrantV2.parse(json.dumps(data))
    return data


def marker(store):
    require(store.locked)
    return store.directory / "b1-v2-observed"


@checked
def mark_v2(store):
    path = marker(store)
    if os.path.lexists(path):
        store._private(path)
        require(path.read_bytes() == b"check\n")
        return
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(b"check\n")
        f.flush()
        os.fsync(f.fileno())
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@checked
def accept(cli, action):
    """Installed P12 exclusively owns these state transitions under owner.lock."""
    journal = cli.get_state()
    name = cli.ask("対象の完全名（dj-kata/stream_helper_core または dj-kata/inf_daken_counter_obsw）: ")
    require(name in NEW)
    checkout = Path(cli.ask("本人が最新mainを取得した専用の完全Git cloneの絶対パス: "))
    recovering = action == "control-recover"
    old = floor(cli.store, name, recovering=recovering)
    ctx = cli.g.context(require_enabled=False)
    require([ctx.config.issue_number, ctx.config.issue_id] == journal["intake"])
    proof = audit(checkout, ctx.main, name, cli.g.gh.get, old and old["proof"],
                  generation_seals(cli.store, name))
    row = proof["row"]
    g = row["generation"]
    expiry = old and old["expiry"]
    disabled = row["phase"] == "disabled"
    cli.out(f"{name} G{g} {row['phase']} main={ctx.main} PR={row['control_pr']} "
            f"merged_at={proof['merged_at']} merge={proof['merge_sha']}")
    pending = journal["pending"] is not None
    require(not pending or disabled and action == "control-accept" and old is not None)
    if action == "control-recover":
        # Never restore permission from a missing high-water mark. A prior
        # generation must exist publicly, and be explicitly stopped again.
        require(not old and disabled and g > 0)
        expiry = stamp(cli.clock() + timedelta(seconds=600))
        phrase = "RECOVER-STOP"
    elif action == "control-drained":
        require(disabled and old and not old["drained"]
                and dict(old["proof"], main_sha=ctx.main) == proof)
        require(not expiry or cli.clock() > utc(expiry))
        cli.out("全旧run終了・最終grant失効・台帳整合・実Project照合・未確定なしを本人確認。")
        phrase = "DRAINED"
    else:
        require(action == "control-accept")
        if old is None:
            require(g == 0 and disabled)
            phrase = "ACCEPT-G0"
        else:
            prior = old["proof"]["row"]
            require(g == prior["generation"] + 1 or disabled and g > prior["generation"])
            if not disabled:
                require(prior["phase"] != "disabled" or old["drained"])
                require(not expiry or cli.clock() > utc(expiry))
                cli.out("旧run終了、以前のgrant失効・未確定なし、制御差分を本人確認。")
            phrase = "STOP" if disabled else "ACCEPT"
    if not disabled or action == "control-drained":
        require(cli.g.secret_metadata() == journal["baseline"])
        cli.g.idle()
    if not cli.confirm("上記の履歴と条件を本人が確認しましたか？（設定・投稿なし）", phrase):
        return "CANCELLED"
    if not disabled or action == "control-drained":
        cli.g.idle()
        require(cli.g.secret_metadata() == journal["baseline"])
        require(not expiry or cli.clock() > utc(expiry))
    require(cli.get_state() == journal and floor(cli.store, name, recovering=recovering) == old)
    require(latest(cli.g.gh.get) == ctx.main)
    drained = action == "control-drained" or g == 0
    save(cli.store, name, dict(proof=proof, expiry=expiry, drained=drained))
    if disabled:
        cli.out("停止完了（本人確認時点）" if drained else "停止開始。旧処理排出と本人確認は未完了です。")
    return "B1_GENERATION_RECORDED"


@checked
def rollback_check(store, owner_confirmed):
    """Offline installer: a local marker cannot establish server-side schema."""
    require(store.locked)
    records = [floor(store, name) for name in NEW]
    for record in records:
        if record is not None:
            require(record["drained"] and record["proof"]["row"]["phase"] == "disabled")
            if record["expiry"]:
                require(datetime.now(timezone.utc) > utc(record["expiry"]))
    if os.path.lexists(marker(store)):
        store._private(marker(store))
        require(marker(store).read_bytes() == b"check\n" and any(r and r["expiry"] for r in records))
    if any(records):
        require(owner_confirmed)
