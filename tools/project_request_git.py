"""Isolated read-only Git transport for validating the entire private ledger.

No checkout, hooks, persistent credentials, Actions cache or trusted summary.
Git objects are fetched once, then inspected locally by content address;
the existing ledger state machine still validates every immutable record.
"""
from __future__ import annotations

import base64
from bisect import insort
import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
import time

try:
    from .project_request_ledger import (Commit, LedgerError, MAX_HISTORY,
                                        MAX_RECORD, MAX_RESPONSE, REF, REPOSITORY,
                                        _sha, require)
except ImportError:
    from project_request_ledger import (Commit, LedgerError, MAX_HISTORY,
                                        MAX_RECORD, MAX_RESPONSE, REF, REPOSITORY,
                                        _sha, require)


REMOTE = "https://github.com/" + REPOSITORY + ".git"
LOCAL_REF = "refs/heads/ledger-verification"
MAX_FETCH_STORAGE = 64 * 1024 * 1024
GIT_TIMEOUT = 45


def _environment(home, token=None):
    # Never inherit caller Git settings, credential helpers, hooks, tracing,
    # replace objects, remote rewrites, proxy credentials, or Git directories.
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR",
           "COMSPEC", "PATHEXT", "TMP", "TEMP", "TMPDIR") if key in os.environ}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1",
               GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    config = {
        "http.followRedirects": "false",
        "http.sslVerify": "true",
        "credential.helper": "",
        "core.hooksPath": os.devnull,
        "protocol.allow": "never",
        "protocol.https.allow": "always",
        "fetch.fsckObjects": "true",
        "transfer.fsckObjects": "true",
        "gc.auto": "0",
    }
    if token is not None:
        # Equivalent to GitHub's HTTPS token authentication, but scoped to
        # the fixed host, ephemeral process environment only (not argv,
        # URL, .git/config, stdout/stderr, or a credential helper).
        header = base64.b64encode(("x-access-token:" + token).encode()).decode("ascii")
        config["http.https://github.com/.extraheader"] = "Authorization: Basic " + header
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for index, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _local(repo, env, args, data=None):
    try:
        # A bounded read of output stored in a temporary file, never logs.
        with TemporaryFile() as output:
            result = subprocess.run(
                ["git", "--git-dir=" + str(repo), *args],
                stdout=output, stderr=subprocess.DEVNULL,
                **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}),
                env=env, timeout=GIT_TIMEOUT, check=False, shell=False,
            )
            require(result.returncode == 0, "LEDGER_LOCAL_GIT_FAILED")
            require(output.tell() <= MAX_RESPONSE, "LEDGER_LOCAL_GIT_LIMIT")
            output.seek(0)
            return output.read(MAX_RESPONSE + 1)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise LedgerError("LEDGER_LOCAL_GIT_FAILED") from None


def _storage_size(repo):
    total = 0
    for parent, _, files in os.walk(repo):
        for name in files:
            try:
                total += (Path(parent) / name).stat().st_size
            except FileNotFoundError:
                # Git may atomically rename a temporary pack while fetching.
                continue
            if total > MAX_FETCH_STORAGE:
                return total
    return total


WITNESS_REPOSITORY = "dj-kata/project-request-witness"
WITNESS_BRANCH = "project-request-witness"
WITNESS_REMOTE = "https://github.com/" + WITNESS_REPOSITORY + ".git"
WITNESS_REF = "refs/heads/" + WITNESS_BRANCH


def _fetch(repo, env, remote, *, timeout=GIT_TIMEOUT):
    require(remote in (REMOTE, WITNESS_REMOTE), "LEDGER_FETCH_REMOTE_INVALID")
    ref = REF if remote == REMOTE else WITNESS_REF
    args = ["git", "--git-dir=" + str(repo), "fetch", "--no-tags",
            "--no-recurse-submodules", "--no-auto-maintenance",
            remote, ref + ":" + LOCAL_REF]
    proc = None
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, shell=False,
                                start_new_session=(os.name != "nt"))
        while proc.poll() is None:
            require(time.monotonic() < deadline, "LEDGER_FETCH_TIMEOUT")
            require(_storage_size(repo) <= MAX_FETCH_STORAGE, "LEDGER_FETCH_SIZE_LIMIT")
            time.sleep(.05)
        require(proc.returncode == 0, "LEDGER_FETCH_FAILED")
        require(_storage_size(repo) <= MAX_FETCH_STORAGE, "LEDGER_FETCH_SIZE_LIMIT")
    except (OSError, subprocess.SubprocessError, ValueError):
        raise LedgerError("LEDGER_FETCH_FAILED") from None
    finally:
        if proc is not None and proc.poll() is None:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass


class GitHistoryWorkspace:
    """One process-local bare repository; never save a cross-run cache."""

    def __init__(self, *, repository=REPOSITORY, branch=REF.rsplit("/", 1)[-1]):
        require((repository, branch) in ((REPOSITORY, REF.rsplit("/", 1)[-1]),
                (WITNESS_REPOSITORY, WITNESS_BRANCH)), "LEDGER_FETCH_REMOTE_INVALID")
        self.remote = "https://github.com/" + repository + ".git"
        self.directory = TemporaryDirectory(prefix="project-ledger-")
        self.home = Path(self.directory.name)
        self.repo = self.home / "ledger.git"
        self.env = _environment(self.home)
        try:
            _local(self.repo, self.env, ["init", "--bare", "--template="])
        except BaseException:
            self.close()
            raise

    def close(self):
        self.directory.cleanup()

    @contextmanager
    def reader(self, api, head):
        """Private fixed-URL Git fetch; validate identity and current ref."""
        _sha(head)
        api._verify_repository()
        # The same invocation can negotiate objects already fetched and
        # verified. The local update is deliberately non-force; rollback
        # cannot overwrite even this temporary reference. Each changed head
        # is still completely inspected, not accepted based on local data.
        _fetch(self.repo, _environment(self.home, api._token), self.remote)
        api._verify_repository()
        actual = _local(self.repo, self.env,
                        ["rev-parse", "--verify", LOCAL_REF + "^{commit}"])
        require(actual.splitlines() == [head.encode("ascii")], "LEDGER_FETCH_HEAD_CHANGED")
        require(_local(self.repo, self.env,
                       ["rev-parse", "--is-shallow-repository"]).splitlines() == [b"false"],
                "LEDGER_SHALLOW_HISTORY")
        yield GitHistoryReader(self.repo, head, env=self.env)


class GitHistoryReader:
    """One local history scan and batched blob reads on immutable Git objects."""
    def __init__(self, repo, head, *, env=None):
        self.repo = Path(repo)
        self.env = env or _environment(self.repo.parent)
        self.commits = self._history(head)
        self._validate_trees()
        self.blobs = self._blobs()

    def _git(self, *args, data=None):
        return _local(self.repo, self.env, list(args), data)

    @staticmethod
    def _text(value):
        try:
            return value.decode("ascii")
        except UnicodeError:
            raise LedgerError("LEDGER_LOCAL_GIT_INVALID") from None

    def _history(self, head):
        # The explicit header, raw NUL-separated diff entries and full object
        # IDs avoid parsing commit messages, filenames with quoting or patches.
        raw = self._git("log", "--first-parent", "--root", "--no-renames",
                        "--no-abbrev", "--no-decorate", "--no-color", "--no-ext-diff",
                        "--no-textconv", "--format=commit %H %T %P", "--raw", "-z",
                        f"--max-count={MAX_HISTORY + 2}", _sha(head), "--")
        fields = raw.split(b"\0")
        require(fields and fields[-1] == b"", "LEDGER_LOCAL_GIT_INVALID")
        fields.pop()
        commits = {}
        index = 0
        while index < len(fields):
            header = self._text(fields[index]).split()
            require(len(header) >= 3 and header[0] == "commit", "LEDGER_LOCAL_GIT_INVALID")
            sha, tree = _sha(header[1]), _sha(header[2])
            parents = tuple(_sha(p) for p in header[3:])
            require(sha not in commits, "LEDGER_HISTORY_INVALID")
            index += 1
            entries = []
            while index < len(fields) and not fields[index].startswith(b"commit "):
                diff = self._text(fields[index].lstrip(b"\r\n")).split()
                require(len(diff) == 5 and diff[0] == ":000000" and diff[1] == "100644"
                        and diff[2] == "0" * 40 and diff[4] == "A",
                        "LEDGER_HISTORY_TAMPER")
                require(index + 1 < len(fields), "LEDGER_LOCAL_GIT_INVALID")
                path = self._text(fields[index + 1])
                entries.append((path, "added", _sha(diff[3])))
                require(len(entries) <= 1, "LEDGER_HISTORY_TAMPER")
                index += 2
            commits[sha] = Commit(sha, tree, parents, tuple(entries))
        require(head in commits and len(commits) <= MAX_HISTORY + 1,
                "LEDGER_HISTORY_LIMIT")
        return commits

    @staticmethod
    def _tree_entry(mode, name, sha):
        return mode + b" " + name + b"\0" + bytes.fromhex(_sha(sha))

    @staticmethod
    def _tree_hash(raw):
        return hashlib.sha1(b"tree " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()

    def _validate_trees(self):
        # Reconstruct the exact canonical tree ID at every generation from
        # the prior immutable append entries. Recursive Git diff alone could
        # miss a transient empty directory in an older commit. A tree mismatch
        # (including prior-file/mode changes or any extra path) is a hard stop.
        request_order = []
        request_entries = {}
        request_tree_entries = {}
        previous = None
        for commit in reversed(tuple(self.commits.values())):
            if previous is None:
                require(not commit.parents and not commit.files
                        and commit.tree == self._tree_hash(b""), "LEDGER_ANCHOR_INVALID")
            else:
                require(commit.parents == (previous,) and len(commit.files) == 1,
                        "LEDGER_HISTORY_ROLLBACK_OR_TAMPER")
                path, _, blob = commit.files[0]
                parts = path.encode("ascii").split(b"/")
                require(len(parts) == 3 and parts[0] == b"requests"
                        and parts[1].isdigit() and not parts[1].startswith(b"0")
                        and parts[2] in (b"started.json", b"terminal.json"),
                        "LEDGER_RECORD_PATH_INVALID")
                request, name = parts[1:]
                if request not in request_entries:
                    insort(request_order, request)
                    request_entries[request] = {}
                entries = request_entries[request]
                require(name not in entries, "LEDGER_HISTORY_TAMPER")
                entries[name] = self._tree_entry(b"100644", name, blob)
                request_tree = self._tree_hash(b"".join(entries[k] for k in sorted(entries)))
                request_tree_entries[request] = self._tree_entry(b"40000", request, request_tree)
                requests_tree = self._tree_hash(b"".join(request_tree_entries[k] for k in request_order))
                expected_tree = self._tree_hash(self._tree_entry(b"40000", b"requests", requests_tree))
                require(commit.tree == expected_tree, "LEDGER_TREE_TAMPER")
            previous = commit.sha

    def _blobs(self):
        hashes = sorted({entry[2] for commit in self.commits.values() for entry in commit.files})
        if not hashes:
            return {}
        query = ("\n".join(hashes) + "\n").encode("ascii")
        sizes = self._git("cat-file", "--batch-check", data=query).splitlines()
        require(len(sizes) == len(hashes), "LEDGER_BLOB_INVALID")
        expected = []
        for sha, line in zip(hashes, sizes):
            info = self._text(line).split()
            require(len(info) == 3 and info[0] == sha and info[1] == "blob"
                    and info[2].isdecimal(), "LEDGER_BLOB_INVALID")
            size = int(info[2])
            require(0 <= size <= MAX_RECORD, "LEDGER_BLOB_INVALID")
            expected.append(size)
        data = self._git("cat-file", "--batch", data=query)
        blobs = {}
        pos = 0
        for sha, size in zip(hashes, expected):
            prefix = f"{sha} blob {size}\n".encode("ascii")
            require(data[pos:pos+len(prefix)] == prefix, "LEDGER_BLOB_INVALID")
            pos += len(prefix)
            require(pos + size < len(data) and data[pos+size] == 10, "LEDGER_BLOB_INVALID")
            blobs[sha] = data[pos:pos+size]
            pos += size + 1
        require(pos == len(data), "LEDGER_BLOB_INVALID")
        return blobs

    def commit(self, sha):
        require(sha in self.commits, "LEDGER_HISTORY_ROLLBACK_OR_TAMPER")
        return self.commits[sha]

    def blob(self, sha):
        require(sha in self.blobs, "LEDGER_BLOB_INVALID")
        return self.blobs[sha]

    def tree(self, sha):
        raw = self._git("ls-tree", "-r", "-t", "-z", _sha(sha))
        fields = raw.split(b"\0")
        require(fields[-1] == b"", "LEDGER_TREE_INVALID")
        blobs, dirs, seen = {}, set(), set()
        for value in fields[:-1]:
            header, sep, raw_path = value.partition(b"\t")
            parts = self._text(header).split()
            require(sep == b"\t" and len(parts) == 3, "LEDGER_TREE_INVALID")
            mode, kind, entry_sha = parts
            path = self._text(raw_path)
            require(path not in seen, "LEDGER_TREE_INVALID")
            seen.add(path)
            if mode == "040000" and kind == "tree":
                dirs.add(path)
            elif mode == "100644" and kind == "blob":
                blobs[path] = _sha(entry_sha)
            else:
                raise LedgerError("LEDGER_TREE_INVALID")
        expected_dirs = {part for path in blobs for part in (
            path.split("/")[0], "/".join(path.split("/")[:2]))}
        require(dirs == expected_dirs, "LEDGER_TREE_INVALID")
        return blobs
