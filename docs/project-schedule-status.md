# GitHub Projects 自動化：公開Actionsの稼働状況確認（P17 C-PR1）

本人が必要なときだけ起動する読取専用CLIです。**個別要求の処理結果やProjectへの反映は確認しません。** P9の受付要求のcatch-upとP6の整合性巡回という別々のworkflowを観測します。定期配送はbest effortであり、認可のない処理を許可する手段ではありません。

## 実行方法

承認済み版の dev-workflow のcheckoutで、Python 3.11以上を使用します。追加ライブラリ、PAT、Secret、常駐プロセス、外部scheduler・通知サービスは不要です。

WSL / Linux:

```sh
cd /path/to/dev-workflow
python3 -I -B tools/project_schedule_status.py
# 詳細なschedule統計（必要時のみ、直近7日）
python3 -I -B tools/project_schedule_status.py --days 7
# 機械処理・比較用の固定フィールド（UTC）
python3 -I -B tools/project_schedule_status.py --json
```

Windows PowerShell:

```powershell
Set-Location C:\path\to\dev-workflow
py -3.12 -I -B tools/project_schedule_status.py
py -3.12 -I -B tools/project_schedule_status.py --days 7
```

公開情報だけの確認用です。Project認証、ghログイン、P12本人用CLIの設定は不要です。通常の認証不要proxyを利用することはありますが、user/password付きproxyは採用せず、GitHubの既存token・環境変数内のtoken・資格情報ファイルを探索しません。通信に失敗しても別資格情報を要求・使用しません。

詳細表示は簡易表示の情報を含みます。同じ目的なら詳細表示1回で足りるため、
簡易と詳細を続けて起動する必要はありません。別々に起動した場合は両方で新たに公開情報を取得します。
前回起動結果の永続キャッシュ、常時実行、バックグラウンド取得は行いません。

C-PR1は独立CLIだけで、P12ショートカットへの組み込み、C-PR3のcron調整、通知、外部scheduler、常駐監視は行いません。
終了コードは0=観測成功（注意表示があっても0）、1=一部観測不能・上限到達等、2=引数不正、130=中断です。いずれもProjectの処理結果を意味しません。

## 固定版の独立配置・更新・切り戻し（WSL）

既存のWindowsショートカットが起動する `~/.local/lib/dev-workflow-p17/tools/project_schedule_status.py` の場所を変えず、本人が独立レビュー・承認した固定版の単一Pythonファイルを配置します。初回導入から `REVIEWED_SHA`（40桁の完全コミットSHAと末尾LF）を本体と一緒に管理します。記録は版識別用であり、**本体の真正性を単独で証明しません**。旧版・新版それぞれについて独立レビュー済みの完全コミットSHAとtree SHAを照合し、実際のファイル内容もGitオブジェクトと照合します。短縮SHA、main等のref、未承認Draftは指定しません。

### P19 PR1（方式A）の配布互換性（R4）

現行の単一ファイル方式を継続します。P13と共有する予算・時刻・ヘッダー検証コードは
開発時に同一の生成範囲として組み込み、回帰試験で一致を確認します。実行時の共通helperを
追加する方式だと、既存の `/usr/bin/python3 -I -B` ではscript directoryがimport対象にならず、
明示的なmodule探索や配布ファイル集合・旧版rollbackの変更が必要です。組み込み方式なら
既存の単一ファイル、固定パス、`-I -B`、別版P13との独立性を維持でき、
cwd/PYTHONPATHや利用者側の同名helperを読み込む必要がありません。
配布物の欠落・改変・版不整合は従来どおり固定SHA照合で停止し、外部helperへのfallbackはありません。

旧版には次の候補のうち、**実際に導入した本人承認済みの組**だけを指定します。
記録だけを置換したり、取得された最新版を承認版と見なしたりしないでください。

| 確認済みの候補 | コミットSHA | tree SHA |
|---|---|---|
| #67 独立レビュー版 | `423e6ed7d40aa8fab0d0567b8ef0947b309ab77c` | `4bc2ef3832a1420ccf2ec3b8bf7a91759cce2e32` |
| #67/#68 マージ後の統合版 | `c72eb61ee51433dfaeebf51cfba9e3b5c28d0c8f` | `723a30e17d85278de5d5b2dad4a18b5163b6ac1c` |

通常のzshから次のbash heredocをそのまま使用できます。手順冒頭の変数だけを本人の確認済み値に変更してください。必要なGitオブジェクトがない場合は、先に信頼済みの公開管理元checkoutで取得します（例：`git fetch origin main`）。現在の作業ブランチは変更しません。日常checkoutを使いたくない場合は、本人が一時のbare repoを作成し、公開管理元から承認済みSHAの取得を確認して `repo` にその絶対パスを指定しても構いません。取得できないSHAは推測せず停止します。追加認証・sudo・TLS設定変更は不要です。PythonはWSLの `/usr/bin/python3`（3.11以上）を使用します。既存のショートカット2種・固定パス・引数・終了待ちを変更する必要はありません。

- 初回導入：`mode=install`、旧SHA/treeとbackupとlegacy_backupは空欄。既存配置があれば上書きしません。
- 更新：`mode=update`、現在導入済みの旧SHA/treeと導入先の新SHA/treeを本人の独立レビュー結果から設定します。既存の `REVIEWED_SHA` がない旧配置も、旧本体を完全照合できる場合だけ更新します。旧版が不明なら停止し、便宜上新SHAを割り当てません。
- 切り戻し：同じ更新手順で現在版と承認済み旧版のSHA/treeを入れ替えます。新しいbackupも作成されます。失敗時のbackup復元は後述の `recover`。
- 過去手順によるSHA記録の不整合だけを修復：後述の `mode=repair` を利用し、古い記録のSHA/treeと実ファイルの本人レビュー済みSHA/treeを別々に明示します。通常の更新は不整合を拒否します。
- 更新済み版への再実行：新本体と新SHA記録が完全一致するときだけ既に導入済みとして終わります（backupの追加や本体の変更なし）。不一致の場合は停止します。
- 実行前にP17の両ショートカットから起動したCLIを閉じ、成功または復旧の確認まで起動しないでください。手順同士はロックで直列化しますが、P17本体はロックを取得しない読取専用CLIです。同一ユーザー自身や管理者による同時改変を防ぐ仕組みではありません。

```bash
bash <<'BASH'
set -eu
repo="$HOME/path/to/dev-workflow"  # 信頼済みの管理元checkout
mode=update                      # update / install / recover / repair
old_sha='423e6ed7d40aa8fab0d0567b8ef0947b309ab77c'
old_tree='4bc2ef3832a1420ccf2ec3b8bf7a91759cce2e32'
new_sha='本人レビュー済みの40桁コミットSHA'
new_tree='本人レビュー済みの40桁tree SHA'
backup=''                        # recover、または中断したrepairのbackup/previous
legacy_backup=''                 # repair時のみ既知の旧手順backupファイル名
umask 077
/usr/bin/python3 -I -B - "$repo" "$mode" "$old_sha" "$old_tree" "$new_sha" "$new_tree" "$backup" "$legacy_backup" <<'PY'
import fcntl
import hashlib
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile

repo, mode, old_sha, old_tree, new_sha, new_tree, recovery, legacy_backup = sys.argv[1:]
home = Path.home()
parent = home / ".local/lib"
dest = parent / "dev-workflow-p17"
rel = "tools/project_schedule_status.py"
marker = "REVIEWED_SHA"
uid = os.getuid()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def present(path):
    return os.path.lexists(path)


def check_dir(path, private=False):
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid == uid, "directory owner/type")
    m = stat.S_IMODE(s.st_mode)
    require(m == 0o700 if private else m in (0o700, 0o750, 0o755), "directory permission")


def check_file(path, private=False):
    s = path.lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_uid == uid and s.st_nlink == 1,
            "file owner/type/link")
    m = stat.S_IMODE(s.st_mode)
    require(m == 0o600 if private else m in (0o600, 0o640, 0o644), "file permission")


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", repo, *args])


def git_object_id(kind, data):
    return hashlib.sha1(kind.encode() + b" " + str(len(data)).encode() + b"\0" + data).hexdigest()


def approved(sha, tree):
    require(all(re.fullmatch("[0-9a-f]{40}", v) for v in (sha, tree)), "complete SHA/tree required")
    require(git("rev-parse", "--verify", sha + "^{commit}").strip() == sha.encode(), "commit mismatch")
    require(git("rev-parse", "--verify", sha + "^{tree}").strip() == tree.encode(), "tree mismatch")
    require(git_object_id("commit", git("cat-file", "commit", sha)) == sha, "Git commit mismatch")
    require(git_object_id("tree", git("cat-file", "tree", tree)) == tree, "Git tree mismatch")
    entry = git("ls-tree", tree, "--", "tools").split(b"\t")
    require(len(entry) == 2 and entry[0].startswith(b"040000 tree ") and
            entry[1] == b"tools\n", "Git tools subtree type")
    subtree = entry[0].split()[-1].decode("ascii")
    require(git_object_id("tree", git("cat-file", "tree", subtree)) == subtree, "Git subtree mismatch")
    entry = git("ls-tree", sha, "--", rel).split(b"\t")
    require(len(entry) == 2 and entry[0].startswith(b"100644 blob ") and
            entry[1] == (rel + "\n").encode(), "unexpected Git file type")
    data = git("show", sha + ":" + rel)
    blob = git_object_id("blob", data)
    require(entry[0] == ("100644 blob " + blob).encode(), "Git blob mismatch")
    return data


def verify(root, sha, data, *, legacy=False, backup_name="", backup_data=None):
    check_dir(root, private=not legacy)
    names = set(p.name for p in root.iterdir())
    expected = {"tools", marker}
    require(names == expected or (legacy and names == {"tools"}), "unknown or missing files")
    check_dir(root / "tools", private=not legacy)
    expected_tools = {Path(rel).name}
    if backup_name:
        expected_tools.add(backup_name)
    require({p.name for p in (root / "tools").iterdir()} == expected_tools,
            "unknown or missing tools")
    if backup_name:
        check_file(root / "tools" / backup_name, private=False)
        require((root / "tools" / backup_name).read_bytes() == backup_data, "old backup mismatch")
    check_file(root / rel, private=not legacy)
    require((root / rel).read_bytes() == data, "installed file mismatch")
    if marker in names:
        check_file(root / marker, private=True)
        require((root / marker).read_bytes() == (sha + "\n").encode(), "REVIEWED_SHA mismatch")


def verify_previous(root):
    if mode == "repair":
        # The stale record is deliberately retained and checked in the backup.
        require(present(root / marker), "repair requires old REVIEWED_SHA")
        verify(root, old_sha, new_data, legacy=True, backup_name=legacy_backup,
               backup_data=old_data)
    else:
        verify(root, old_sha, old_data, legacy=True)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_file(path, data):
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def interrupt(signum, frame):
    raise InterruptedError("interrupted")


signal.signal(signal.SIGTERM, interrupt)
signal.signal(signal.SIGINT, interrupt)
stage = saved = None
lock = None
try:
    require(mode in ("install", "update", "recover", "repair"), "unknown mode")
    require(bool(old_sha) == bool(old_tree), "old SHA/tree pair required")
    new_data = approved(new_sha, new_tree)
    old_data = approved(old_sha, old_tree) if old_sha else None
    require((mode == "install" and old_data is None) or
            (mode == "update" and old_data is not None) or
            (mode == "recover" and old_sha == new_sha and old_tree == new_tree) or
            (mode == "repair" and old_sha != new_sha and old_data is not None and old_data != new_data),
            "mode/SHA mismatch")
    require((mode == "recover" and bool(recovery)) or mode == "repair" or
            (mode in ("install", "update") and not recovery), "unexpected backup option")
    require(not legacy_backup or (mode == "repair" and
            re.fullmatch(r"\.p17-before\.[A-Za-z0-9]{6}", legacy_backup)),
            "invalid legacy backup name")
    # Do not follow symlinks in the fixed HOME placement path.
    require(home.is_absolute() and home.resolve() == home, "HOME path must be real")
    check_dir(home)
    for d in (home / ".local", parent):
        if not present(d):
            d.mkdir(mode=0o700)
        check_dir(d)

    lock_path = parent / ".dev-workflow-p17.install.lock"
    lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    check_file(lock_path, private=True)
    s = os.fstat(lock)
    require((s.st_dev, s.st_ino) == (lock_path.lstat().st_dev, lock_path.lstat().st_ino), "lock changed")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    if present(dest):
        require(mode != "recover" and not recovery, "recovery requires destination absent")
        # Only a complete verified new installation is a successful retry.
        try:
            verify(dest, new_sha, new_data)
        except (RuntimeError, OSError):
            require(mode in ("update", "repair"), "destination already exists")
            verify_previous(dest)
        else:
            print("already installed SHA:", new_sha)
            sys.exit(0)
    else:
        require(mode != "update", "destination missing; inspect backup and recover")
        if mode in ("recover", "repair"):
            require(bool(recovery), "missing backup for recovery")
            src = Path(recovery)
            require(src.is_absolute() and src.parent.parent == parent and
                    src.parent.name.startswith(".dev-workflow-p17-before.") and
                    src.name == "previous", "invalid backup path")
            check_dir(src.parent, private=True)
            verify_previous(src)

    # Both stage and backup live below the very same parent filesystem.
    stage = Path(tempfile.mkdtemp(prefix=".dev-workflow-p17-stage.", dir=parent))
    (stage / "tools").mkdir(mode=0o700)
    write_file(stage / rel, new_data)
    write_file(stage / marker, (new_sha + "\n").encode())
    verify(stage, new_sha, new_data)
    subprocess.run(["/usr/bin/python3", "-I", "-B", str(stage / rel), "--help"],
                   check=True, stdout=subprocess.DEVNULL)
    verify(stage, new_sha, new_data)
    sync_dir(stage / "tools")
    sync_dir(stage)
    sync_dir(parent)
    print("stage:", stage, flush=True)

    if mode in ("update", "repair") and present(dest):
        verify_previous(dest)
        saved = Path(tempfile.mkdtemp(prefix=".dev-workflow-p17-before.", dir=parent)) / "previous"
        print("backup:", saved, flush=True)
        sync_dir(parent)
        os.rename(dest, saved)
        sync_dir(saved.parent)
        sync_dir(parent)
        verify_previous(saved)
    require(not present(dest), "destination appeared during replacement")
    os.rename(stage, dest)
    sync_dir(parent)
    verify(dest, new_sha, new_data)
    print("installed SHA:", new_sha)
except Exception as exc:
    # When the first rename succeeded but the second did not, restore the
    # complete verified old bundle, not just one of its files.
    if saved is not None and present(saved) and not present(dest):
        try:
            verify_previous(saved)
            os.rename(saved, dest)
            sync_dir(saved.parent)
            sync_dir(parent)
            verify_previous(dest)
            print("old placement restored (repair may still be required)", file=sys.stderr)
        except Exception:
            print("restore failed; keep backup and inspect before recovery", file=sys.stderr)
    # Leave stage and backup available for diagnosis; never remove unknown paths.
    print("installation stopped:", exc, file=sys.stderr)
    if saved is not None:
        print("backup:", saved, file=sys.stderr)
    if stage is not None:
        print("stage:", stage, file=sys.stderr)
    sys.exit(1)
finally:
    if lock is not None:
        os.close(lock)
PY
BASH
```

この手順は旧本体とSHA記録（ある場合）を全体で検証し、新本体と新SHA記録を同じstageへ作成してからディレクトリ単位で置換します。新配置はディレクトリ0700、ファイル0600。旧配布に限り本人所有で安全な読取権限（ディレクトリ0700/0750/0755、実行ファイル0600/0640/0644）も許容しますが、SHA記録は0600、symlink・複数hardlink・未知ファイル・書込可能な他者権限は拒否します。以前の手順の `tools/.p17-before.*` 等が残る場合も通常更新では黙って除外しません。本人が内容と由来を確認し、別の安全な場所に退避してからやり直してください（不要と断定して削除しない）。Git管理外の版記録だけを例外として認めます。P10/P12/P13等の別配置・状態・資格情報には触れません。

### 過去手順による本体とSHA記録の不整合（R11）の修復

過去の手順が正常終了しても本体だけ新版、記録は旧版になっていた場合があります。通常更新で旧SHAを都合よく変更したり、記録だけを上書きしたりしないでください。本人が両版を独立レビュー済みで、古い記録と実ファイルの両方の版が判明している場合だけ、次の指定で上の一括手順を実行します。

- `mode=repair`、`old_sha/old_tree` は現在の古い記録の版、`new_sha/new_tree` は実ファイルが既に属している承認済み版（異なる本体であることも確認）。
- 以前の更新手順が作成した単一の `tools/.p17-before.XXXXXX` が残っていれば、実在する名前だけを `legacy_backup` に記入します（例：`.p17-before.A1B2C3`）。そのファイルは古い記録の版と完全一致し、本人所有・安全な権限・通常ファイルでなければなりません。名前なしの場合は追加ファイルを一切認めません。複数の過去backupや版不明のファイルは本人が確認して別途保全してください。
- 古いSHA記録・現在の本体・明示した過去backup・ファイル集合をすべて照合し、旧配置全体を別のbackupに退避してから正規の新本体と記録の組へ置換します。修復は本体の版を変更する操作ではありません。古い記録や本体の版が不明・改変・不一致なら停止します。
- repair途中で固定パスが消失した場合、同じ `repair` の旧/新SHA/treeとlegacy_backup指定を維持し、表示された `backup/previous` の絶対パスを `backup` に追加して再実行できます。退避元を全照合し、正しい記録の配置を復元します。既存の固定パスがある状態でbackupを指定する復元は拒否します。

### 更新途中の停止・復旧

置換は同じfilesystemでの2回のrenameです（各renameは一体であり、本体と記録を別々に更新しません）。2回の間は固定パスが一時的にないため、全体の無停止・電源断完全耐性は保証しません。通常の例外、Ctrl+C/SIGTERMによる中断で旧版退避後・新版配置前なら旧版全体の復元を試みます。強制終了・電源断後は自動成功と扱わず、表示されたstage/backupを保全し、次の順に確認してください（repairの場合は前節の同じrepair指定で判断します）。

1. 固定パスがある場合は、同じ承認済み旧/新SHA/treeで `update` を再実行します。旧版が正しければ更新、新版と記録が正しければ再実行成功、それ以外は停止します。表示されたbackupは削除しません。
2. 固定パスがない場合は、親ディレクトリ内の `.dev-workflow-p17-before.*/previous` を確認し、実際に今回表示されたbackupを選択します。上記手順で `mode=recover`、旧・新双方のSHA/treeを復旧する承認済み旧版に設定し、`backup` にその絶対パスを指定します。backup全体を照合してから、Gitから同じ旧版と正しいSHA記録を新stageに作って固定パスへ復元します。backup自体は保全されます。初回導入途中で固定パスがなく旧版もない場合は `install` を再実行します。
3. 固定パスがあるのに本体・記録・権限・未知ファイルが不一致なら、記録を書き換えて成功扱いにしません。CLIを起動せず、既存配置・stage・backupを保全して本人が照合・復旧方法を判断します。失敗したrenameや電源断でbackupも確認不能なら、自動復元は行いません。
4. 正常終了後は新SHAとファイル内容・権限が照合済みです。対象ショートカットを通常モードで起動し、必要時のみ詳細モードを実行します。観測上限等の終了コード1は実環境の設定変更・再実行を促す根拠ではありません。

## 表示の読み方

- 最終定期run生成：最新のscheduleイベント由来runの作成時刻と公開run状態、対象job（P9はprocess、P6はreconcile）の観測状態。
- 最終定期処理成功：対象jobの成功が検証できたschedule run。確認したjobのうち最新の終了時刻（同値の場合はrun作成時刻とIDで順序付け）を表示します。作成順と終了順は異なり得ます。古いrunの遅延完了は簡易表示で網羅しません。
- 最新の任意起動run、最終正常処理：同じworkflowのmainで観測したschedule以外も含む起動と、そのうち確認できた対象jobの成功。受付の走査・整合性検査が成功したことと個別要求の成功は独立です。
- queued / waiting / pending / in_progress、skipped / cancelled / failure / successを区別します。runが成功でも対象jobが失敗・SKIP・未確認なら、そのrunの対象job成功と表示しません。対象jobが明示成功していれば、run状態が別の結果でも区別して表示します。
- run ID・run_attempt・対象job名を一致確認し、rerunは元のattemptと別の観測です。現行の認可済みworkerはrun_attempt=1を要求します。このCLIは認可検証そのものではありません。
- workflowが公開API上 `active` であっても定期実行許可Variableがtrueとは断定しません。公開workflow状態として明示無効（手動無効・無活動など）と、run未観測を区別します。API取得に失敗した場合は履歴なしとは表示しません。
- API障害、対象job未確認、取得上限、取得中の履歴変化等は未確認・一部観測として表示します。詳細統計ではrunの観測件数、run状態別件数、確認できた対象job成功数・未確認数、最大観測間隔を表示します。run履歴が不完全な場合の件数は観測下限であり、最大間隔は不明とします。job確認が不足する場合も成功数は下限であり、run成功数から補完しません。
- 簡易・詳細の途中で履歴の矛盾を検出した場合（R8）、取得したrun/対象jobは観測候補として残しますが、最新性・観測間隔は確定せず不明とし、JSONでも両簡易履歴のcompleteと成功候補のexhaustiveをfalse、newer_unconfirmedをtrueにします。詳細件数は観測候補のみ、完全統計や最大観測間隔は表示しません。partial=true、終了コード1となります。
- JSTを標準とし日付・秒とUTCを併記します。JSONの時刻はUTCです。
- 観測基準時刻はrun作成時刻の固定cutoff。jobの結果はそれ以降に変化した可能性もあり、分散snapshotではありません。

### 暫定閾値（最終定期run生成からの経過）

| Workflow | 観測間隔内 | 注意 | 長い空白 | 緊急確認 |
|---|---:|---:|---:|---:|
| P9（15分予定） | 1時間未満 | 1時間以上 | 6時間以上 | 18時間以上 |
| P6（60分予定） | 3時間未満 | 3時間以上 | 12時間以上 | 24時間以上 |

「緊急確認」は観測間隔の確認を促すだけで、個別要求の失敗やcron設定異常の断定ではありません。閾値境界は以上（inclusive）です。明示無効、履歴なし、取得不完全は別状態。7日以上観測してから再評価します。

## API予算と安全性

固定公開管理repo `dj-kata/dev-workflow` のmain、次のworkflow IDのみ対象です。

- 470595085：project-requests.yml
- 470555616：project-reconcile.yml

GitHub公開RESTのGETのみ。固定workflow metadata、runs一覧、特定run/attemptのjobsを利用し、ログ・artifact・Private repo・Project APIは取得しません。任意のリポジトリ・URL・tokenを入力する引数はありません。外部redirectを拒否し、Linkのnextは固定ホスト・固定path（既知repo数値ID形式含む）・元と同じquery・次のpage番号と一致した場合だけ認め、URL自体を追跡せず固定endpointから再構築します。API生応答・任意名・エラー本文は表示しません。

| 項目 | 簡易 | 詳細 `--days N` |
|---|---|---|
| run検索期間 | 過去30日、scheduleと任意起動の各最新20件 | 簡易に追加して1〜30日のschedule |
| GET上限 | 1 workflowあたり13、合計26 | 1 workflowあたり25、合計50（うち成功探索は最大17、残り8以上を詳細履歴・job用に確保） |
| job照合 | 最新run→有望候補→未確認の新しいrun、同じrun/attemptの結果を共有 | 同じ探索、残予算で対象jobを照合 |
| 詳細runページ | 取得しない | UTC日次窓、1ページmax100、workflowごと最大12ページ（再取得も含む） |
| 時間予算 | 180秒 | 300秒 |

通常は各workflow metadata 1、schedule一覧1、任意一覧1、必要なjob 1〜2の計4〜5GET、双方8〜10GETを目安とします。対象job未確認等がある場合は上限まで増えます。R9では連続SKIP時の探索を改善しました。両履歴の最新runの対象jobを確認した後、run全体のconclusion=successを候補選択のヒントとして各履歴最大2件を交互に照会し、候補までの新しいrunの対象jobも結論に関係なく作成順で交互に確認します。同じrun ID/attemptの照会を共有します。成功・非成功・未確認は実際の対象job応答から判断し、runのSKIP・failure・cancelled等を成功なしと推定しません。成功候補を発見しても、実際に表示する最新終了候補より新しい作成時刻のrunと同じ作成秒のrunを全て確認できない場合は `newer_unconfirmed=true`（より新しいrun等が未確認）、部分観測・exit1のままです（R10）。候補が遅延完了した古いrunへ変わった場合も確認範囲を再判定し、予算内で未照会jobを確認します。20件境界と候補が同じ作成秒で一覧が不完全なら、未取得の同秒runもあり得るため最新性は未確認とします。実際に取得失敗したHTTP/通信/時刻/identity等の固定診断は、別の成功候補を選び直しても消しません。エラーが候補より古いrunのものなら新しいrunの未確認とは区別しますが、診断とpartial/exit1は保持します。最新20件の外にある成功は追加探索せず未観測とします。 `newer_unconfirmed=false` は表示候補の作成秒以降を観測できた範囲の確認であり、より古い未照会jobが遅延完了している可能性までは排除しません。 `exhaustive=true` は同じ簡易30日観測期間の一覧が完全で、全対象jobが確認済みであることを示すだけです。既存JSONキー・診断コードは維持します。

8件連続SKIPの本人報告相当では、定期・任意一覧・metadata 3GET、定期最新job 1GET、連続SKIPのjob 8GET、直前成功のjob 1GETが必要（P9計13GET）。従来の9GETでは全件証明できません。R10でも正常8連続SKIPの実行相当の合成消費は通常17GET・7日詳細25GET（P6含む）を維持。途中に成功jobがあり、古い候補が遅延完了する条件では確認を途中で打ち切らず、必要な範囲の追加照会を行います。通常探索上限は9→13（両workflow最大26GET）、詳細は成功探索9→17、詳細全体25/50GETを維持しました。通信が遅い環境でも追加の照合を試みられるよう時間予算を通常120→180秒、詳細240→300秒に変更しました。成功候補だけを取得した場合や異常結論の複数runからなる履歴で追加のjob取得を要する場合も、縮約推論で未確認を消さず停止します。個々の通信timeoutは15秒または残予算の小さい方。全体時間予算は各GET開始前・応答後に確認します（OS/ネットワークの処理による終了遅延はあり得ます）。同一呼出しで自動再試行・待機・dispatchはしません。

詳細取得で同じ簡易run ID/attemptのjob確認が増え、履歴に矛盾がない場合はcacheを用いて最新終了候補・未確認判定を再計算し、必要な照会は既存の成功探索上限内で行います。詳細統計のための観測runを簡易一覧に追加することはありません。矛盾を検出した場合はR8に従い別取得時点のrunを合成せず、簡易段階の候補を未確定表示に保全します。

詳細統計では、簡易のschedule一覧が過去30日の固定cutoff内で全件取得済み・診断なしの場合に限り、同じ観測集合を指定期間で絞り込みます。この場合はrunを再取得しないので、その後のrun追加や変更は観測しません。同じcutoffのschedule/任意一覧の共通範囲に矛盾を検出した場合は追加読取で矛盾を隠さず、取得済みの部分件数だけを表示します。追加の詳細履歴を取得した場合も両簡易一覧と双方向比較します。同一IDの属性差、完全取得した共通期間からの欠落、または不完全一覧で観測した最古runの作成秒より新しいrunの欠落を検出します。20件目と同じ作成秒で片側が不完全な場合はAPIの秒内順序を仮定せず、欠落と断定しません。詳細期間より古いrunや簡易観測範囲より古い詳細runの追加は矛盾ではありません。この比較のためのGETは追加しません。対象jobは同じrun/attemptを個別確認し、取得できなければ不完全のままです。それ以外の場合は非重複のUTC日付窓を使い、固定cutoff内でAPIが返した観測runを集計します。1000件検索上限、ページ数・呼出数・時間・応答サイズ上限、件数不一致、run ID重複/attempt変化、作成順・窓不一致、ページ移動又は不正Linkの検出時は完全統計を出しません。複数ページ窓では最初のページを再取得し変化を検知します。APIに原子的snapshotの保証はなく、一度も観測できなかった削除・追加等を完全検出する方式ではありません。高頻度の履歴で1〜30日の全jobを確認すると無認証REST枠を超え得るため、初期版は小さい予算を守り、不完全を明示します。run生成自体がなかったか、設定で無効だったか、削除・その他の観測漏れかは公開履歴から断定しません。

### P19 PR1：予算情報と観測結果を分離

通常のGET応答ヘッダーから匿名API残量、Limit、リセット予定（UTC/JST）、
今回のGET試行数と内部上限を表示します。ヘッダーの欠落・不正・古さは残量不明とし、
CLI内予算・GitHub側primary/secondaryレート制限とは別に扱います。
直近の残量は他のプロセスとも共有され、予約されたAPI枠ではありません。
長時間処理の進捗は出力しますが、`--json` の標準出力は従来どおりJSONのみです。
UTCとJSTの両方で表示可能な時刻のみを予算情報に採用します。範囲外の時刻は固定診断・残量不明とし、
UTCで有効な停止期限は表示不能でも内部のserver fenceとして維持します。
他のヘッダーが不正でも、有効な残量0・Retry-Afterによる停止を解除しません。
P19 R8/R9では共通予算観測のJSONに固定の `rate_observation.reason` を追加します。
既存診断コード・フィールドは維持し、未観測、古さ、リセット経過、時計変化、
ヘッダー欠落・不正、resource不一致を区別します。P17の通常テキストは元から
制限種別やRetry-Afterの不明表示を省略するため変更しません。追加GETは行いません。
診断用の `GET /rate_limit`、自動再試行、新たな資格情報の探索・切替はありません。

予算残量が少ないこと、最後の必要GETで残量が0になったこと、残量情報が欠落したことは
それ自体で観測失敗を意味しません。必要な観測がすべて完了していればexit 0を維持します。
逆に残量/制限/時間不足等で必要なrun・jobの観測ができない場合は未確認、partial、exit 1。
既存の履歴照合・最新性・取得失敗の判定は緩和しません。Ctrl+Cはexit 130。
GitHub APIの枠内に収まるための情報であり、個別要求の成功やProjectの状態を証明しません。

「CLI内API呼出上限（GitHub側レート制限とは別）」はこのCLIの予算、対して「GitHub側レート制限等で停止」は外部APIの制限応答等です。429、rate limitを示す403、Retry-Afterのあるエラー、応答残枠0では以後のGETを止め、未確認の必須照会があれば取得済みの結果を部分表示。Retry-Afterを秒にできる場合は表示し、自動再試行はしません。通常403/404、5xx、timeout・通信失敗、不正JSON/時刻も固定診断で停止または観測不能とします。匿名RESTはIP単位の共有枠（60件/時）なので、詳細統計は繰り返し実行しないでください。別ツール・他者との共有IPで枠を使い切ったり、通信障害が発生しても処理を推測しません。

根拠：[GitHub Actions schedule](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)、[workflow runs](https://docs.github.com/en/rest/actions/workflow-runs)、[workflow jobs](https://docs.github.com/en/rest/actions/workflow-jobs)、[job条件](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-jobs-with-conditions)、[job依存関係](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-jobs)、[REST rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)。定期起動は高負荷等により遅延・欠落し得ます。生成されないscheduler自身に依存する監視は常時通知を保証できません。

## 観測が不十分な場合

1. 最新runの状態・attempt・対象jobを確認します。公開Actionsが成功しても、個別要求のreceiptとProject現在値は従来の本人読取手順で別確認します。
2. 定期許可の設定を確認する必要がある場合のみ本人のGitHub設定で確認します。CLIは設定を読み取り・変更しません。
3. 元要求が未確定なら再投稿・再承認しません。必要に応じて本人が既存の手動再スキャン経路を判断します。新規の手動wakeを使う場合でも受付済みの有効要求を確認するためのもので、古いrunのRe-runを代替としません。
4. 受付の24時間TTL・認可期限経過やglobal hold・競合は現行仕様で停止し、元要求の個別結果・最新状態・本人権限を確認後に判断します。CLIは解除、再処理、設定再有効化を行いません。

C-PR1の停止・切り戻しはCLIを利用しないだけで構いません。Project、台帳、認証、workflow、設定は変更されません。
