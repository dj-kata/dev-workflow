"""固定した Git ツリーから開発文書だけを配布する。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
META = ".dev-workflow.json"
SOURCE = "dj-kata/dev-workflow"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(["git", *args], cwd=repo, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    require(not result.returncode, f"Git失敗 {args}: {result.stderr.decode(errors='replace')}")
    return result.stdout


def portable(name):
    parts = name.split("/")
    for part in parts:
        require(valid_part(part), f"不正なパス: {name}")
    require(name.endswith(".md") and (len(parts) == 1 or
            len(parts) == 2 and parts[0] == "templates"), f"配布対象外: {name}")


def valid_part(part):
    return (re.fullmatch(r"[\w-][\w .-]*", part) and part == part.rstrip(" .")
            and not re.match(r"(?i)^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(\.|$)", part))


def lf(data):
    return data.replace(b"\r\n", b"\n")


def version_status(version):
    core, separator, suffix = version.partition("-")
    require(re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", core),
            "VERSION不正")
    if not separator:
        return "stable"
    for part in suffix.split("."):
        require(re.fullmatch(r"[a-zA-Z0-9-]+", part) and
                not (part.isdigit() and len(part) > 1 and part.startswith("0")),
                "VERSION不正")
    return "development"


def encode_meta(meta):
    return (json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def verify_recorded(recorded, expected):
    # 信頼するのは旧SHAから再構築した情報だけ。旧版も完全一致を要求する。
    if recorded == expected:
        return
    meta = json.loads(expected)
    if meta["status"] == "stable":
        meta["status"] = "untagged"
        if recorded == encode_meta(meta):
            return
    raise ValueError("管理情報と旧コミットが不一致")


def snapshot(ref):
    require(re.fullmatch(r"[\w][\w./-]*", ref), "不正なref")
    sha = git(ROOT, "rev-parse", "--verify", "--end-of-options",
              ref + "^{commit}").decode().strip()
    version = git(ROOT, "show", sha + ":VERSION").decode().removesuffix("\n").removesuffix("\r")
    status = version_status(version)
    files = {}
    names = set()
    for entry in git(ROOT, "ls-tree", "-rz", sha, "workflow/").split(b"\0"):
        if not entry:
            continue
        info, path = entry.decode().split("\t", 1)
        name = path.removeprefix("workflow/")
        portable(name)
        mode, kind, oid = info.split()
        require(mode == "100644" and kind == "blob" and name.casefold() not in names,
                f"配布形式または名前衝突: {name}")
        names.add(name.casefold())
        files[name] = lf(git(ROOT, "cat-file", "blob", oid))
        files[name].decode()
    require({"README.md", "handoff.md", "issue-workflow.md"} <= files.keys(),
            "必須文書不足")
    meta = dict(schema_version=1, source_repository=SOURCE, version=version,
                source_commit=sha, status=status,
                files={n: hashlib.sha256(b).hexdigest() for n, b in files.items()})
    files[META] = encode_meta(meta)
    return files


def inspect(path):
    try:
        mode = path.lstat()
    except FileNotFoundError:
        return None
    require(not stat.S_ISLNK(mode.st_mode) and
            not getattr(mode, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            f"リンク禁止: {path}")
    return mode.st_mode


def read(path):
    for parent in reversed(path.parents):
        mode = inspect(parent)
        if mode is None:
            return None
        require(stat.S_ISDIR(mode), f"ディレクトリ衝突: {parent}")
    mode = inspect(path)
    if mode is None:
        return None
    require(stat.S_ISREG(mode), f"通常ファイル以外: {path}")
    return path.read_bytes()


def tracked_paths(target, names):
    """欠落した追跡ファイルも保護する。indexは読み取りだけに使う。"""
    prefix = "docs/development/"
    wanted = {(prefix + name).casefold() for name in names}
    indexed = set()
    for entry in git(target, "ls-files", "--stage", "-z", "--", "docs").split(b"\0"):
        if not entry:
            continue
        fields, path = entry.split(b"\t", 1)
        key = os.fsdecode(path).casefold()
        if key in wanted:
            require(fields.split()[-1] == b"0", f"未解決のマージ競合: {os.fsdecode(path)}")
            indexed.add(key)
    # 初回コミット前は HEAD がなく、ステージ済みの追加だけを検査する。
    committed = set()
    if git(target, "rev-parse", "--revs-only", "HEAD").strip():
        paths = git(target, "ls-tree", "-rz", "--name-only", "HEAD", "--", "docs")
        committed = {os.fsdecode(p).casefold() for p in paths.split(b"\0") if p}
    return indexed, committed


def plan(base, new):
    target = base.parent.parent
    indexed, committed = tracked_paths(target, new)
    recorded = read(base / META)
    old = {}
    if recorded is not None:
        try:
            meta = json.loads(recorded)
        except (ValueError, RecursionError) as exc:
            raise ValueError("管理JSON不正") from exc
        require(isinstance(meta, dict) and isinstance(meta.get("files"), dict),
                "管理情報の形式不正")
        require(type(meta.get("schema_version")) is int and meta["schema_version"] == 1,
                "schema_version不正")
        for name in meta["files"]:
            portable(name)
        sha = meta.get("source_commit")
        require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha), "SHA不正")
        old = snapshot(sha)
        verify_recorded(lf(recorded), old[META])
        # 旧形式は現状として比較し、次回同期で新形式へ移行する。
        old[META] = lf(recorded)
    names = set(old) | set(new)
    if old.keys() - new.keys():
        indexed, committed = tracked_paths(target, names)
    require(len({n.casefold() for n in names}) == len(names), "大小文字の衝突")
    changes, conflicts = [], []
    for name in sorted(names - {META}) + [META]:
        path = base / name
        raw = read(path)
        current = lf(raw) if raw is not None else None
        key = path.relative_to(target).as_posix().casefold()
        if raw is None and key in indexed:
            conflicts.append(f"{name}: indexにあるファイルの作業ツリー削除")
        elif key in committed and key not in indexed and current != new.get(name):
            conflicts.append(f"{name}: ステージ済み削除")
        elif current != old.get(name):
            conflicts.append(f"{name}: " + ("ローカル変更・欠落" if name in old else "未管理"))
        elif current != new.get(name):
            action = "追加" if raw is None else "更新" if name in new else "削除"
            print(action, name)
            changes.append((path, raw, new.get(name)))
    require(not conflicts, "競合: " + ", ".join(conflicts))
    return changes


def rollback(undo, created):
    for path, raw, data, backup in reversed(undo):
        if raw is not None:
            # 退避前に失敗した場合は元ファイルをそのまま残す。
            if inspect(backup) is not None:
                require(read(backup) == raw, f"退避内容不一致: {backup}")
                require(read(path) in (None, data), f"復元先に別の変更: {path}")
                backup.replace(path)
        elif inspect(path) is not None:
            require(read(path) == data, f"追加先に別の変更: {path}")
            path.unlink()
        require(read(path) == raw, f"復元未確認: {path}")
    for folder in reversed(created):
        if inspect(folder) is not None:
            folder.rmdir()


def apply(target, changes):
    work = Path(tempfile.mkdtemp(prefix=".workflow-", dir=target))
    undo, created = [], []
    cleanup = False
    try:
        paths = [p.relative_to(target).as_posix() for p, _, _ in changes]
        (work / "paths.json").write_text(json.dumps(paths), encoding="utf-8")
        for i, (_, _, data) in enumerate(changes):
            if data is not None:
                (work / str(i)).write_bytes(data)
        for i, (path, raw, data) in enumerate(changes):
            require(read(path) == raw, f"検査後に変更: {path}")
            for parent in reversed(path.parents):
                if inspect(parent) is None:
                    created.append(parent)
                    parent.mkdir()
            backup = work / ("old-" + str(i))
            undo.append((path, raw, data, backup))
            if raw is not None:
                path.replace(backup)
            if data is not None:
                (work / str(i)).replace(path)
            require(read(path) == data, f"配置未確認: {path}")
    except BaseException:
        try:
            rollback(undo, created)
        except BaseException:
            print(f"復元未完了: {work} を保全し、paths.json の番号と old-番号を"
                  "照合して原本を戻してください。README参照。", file=sys.stderr)
            raise
        cleanup = True
        raise
    else:
        cleanup = True
    finally:
        if cleanup:
            try:
                shutil.rmtree(work)
            except OSError as exc:
                print(f"後片付け失敗: {work} を確認してください: {exc}", file=sys.stderr)


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--ref", default="HEAD")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    target = args.target.absolute()
    for part in [*reversed(target.parents), target]:
        inspect(part)
    require(target.is_dir() and inspect(target / ".git") is not None and
            git(target, "rev-parse", "--is-inside-work-tree", "--show-prefix")
            == b"true\n\n", "Gitルートを指定してください")
    def common(repo):
        return Path(git(repo, "rev-parse", "--path-format=absolute",
                        "--git-common-dir").decode().strip())
    require(not common(ROOT).samefile(common(target)), "管理元への同期禁止")
    for folder in ("docs", "docs/development", "docs/development/templates"):
        path = target / folder
        if inspect(path) is not None:
            require(inspect(path / ".git") is None, f"入れ子のGit: {path}")
    changes = plan(target / "docs/development", snapshot(args.ref))
    if args.check:
        return int(bool(changes))
    if changes and not args.dry_run:
        apply(target, changes)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except (OSError, ValueError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(2)
