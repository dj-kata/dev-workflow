# Step 19 PR-A：本人用CLIの固定版更新（WSL）

PR-Aまでの一括移行を対象とする。PR-B1初期無効版への移行は、
[本人制御・導入](project-individual-control.md) と
[P12/P10の個別更新手順](projectctl-owner-result.md) を使用する。P13/P17は今回は据置可。

**実施は独立レビュー・本人マージ後のみ。** PR-Aは認識・履歴照会・ローカル案まで。
新2対象の受付・承認・更新は、導入順や起動版にかかわらず不可。PR-Bの許可も含まない。
設定案や過去の照会結果は認可ではない。既存2対象の運用中でも更新中は全CLIを閉じる。

## 事前照合

|配布単位|想定旧commit|対応tree|
|---|---|---|
|P12/P10|40b41a5e52f2c84ab9b6427dbfebc3c997ca0269|6f81d3c2ef7a6b367b14dbf877a17c7d7aab2c6b|
|P13|c6b4467e8f5e1089c8152f54a157b1c4faf1d078|d738827fd2c65aa2653b580d9dbf22779e400bfe|
|P17|3a1d7ded0de43efc0276a0382d9fcddd359ad1c0|000ee86b752ac861b40a51fc4f2eaaa469cd7d45|

本人管理のクリーンな管理元cloneで、実際の導入記録と上表を個別照合する。
異なる版なら上表の値を流用せず、本人の導入記録と配布物を再照合する。
NEWはレビュー対象HEADではなく、本人が確認したマージ後の完全commitと承認済みtree。
この一括事前検査は表の3版専用。#53・#55初回の版記録なしは個別のP12/P10手順でのみ扱う。
確認前に可変refを代入しない。以下はbashで実行し、1つでも失敗したら停止。

~~~bash
(
set -eu
# 値は実物から自動採用せず、表と本人の独立した導入記録を照合してから使う。
/usr/bin/python3 -I -B - <<'PY'
import os, stat, subprocess
from pathlib import Path
versions = {
    "p12": "40b41a5e52f2c84ab9b6427dbfebc3c997ca0269",
    "p13-plan": "c6b4467e8f5e1089c8152f54a157b1c4faf1d078",
    "p17": "3a1d7ded0de43efc0276a0382d9fcddd359ad1c0",
}
for unit, old in versions.items():
    root = Path.home() / ".local/lib" / ("dev-workflow-" + unit)
    file = root / "REVIEWED_SHA"
    try:
        folder = root.lstat()
        m = file.lstat()
        if (not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid()
                or not stat.S_ISREG(m.st_mode) or m.st_nlink != 1
                or m.st_uid != os.getuid() or stat.S_IMODE(m.st_mode) != 0o600
                or file.read_bytes() != (old + "\n").encode("ascii")):
            raise SystemExit("REVIEWED_SHA_INVALID: " + unit)
    except OSError:
        raise SystemExit("REVIEWED_SHA_UNAVAILABLE: " + unit) from None
    tree = subprocess.check_output(["git", "rev-parse", "--verify", old+"^{tree}"])
    print(unit, old, tree.decode("ascii").strip())
PY
read -rp '本人確認済みのマージ後commit: ' new
read -rp '本人確認済みのtree: ' tree
[[ $new =~ ^[0-9a-f]{40}$ && $tree =~ ^[0-9a-f]{40}$ ]]
test "$(git rev-parse --verify "$new^{commit}")" = "$new"
test "$(git rev-parse --verify "$new^{tree}")" = "$tree"
)
~~~

P12 statusがREADY、P10に保留なし、A1b journalなし、P13 status正常を本人確認。
未保存案は更新前に本人判断。pending・不明・使用中lock・未知ファイル・版混在・改変・
権限異常・非対応schemaでは停止。認証、DPAPI、reader設定、floor、owner.lock、
journal、stateは配布物の外に維持し、初期化・上書き・古いコピーの復元をしない。

## 個別更新と一括更新

一括でも各手順を**順番に**行う。3配置全体の原子的交換ではない。
各手順の旧SHA/treeは当該配布単位固有、新SHA/treeは共通。作業途中にCLIを通常利用しない。

1. [P12/P10更新ブロック](projectctl-owner-result.md)：bashで OLD_SHA と NEW_SHA を
   設定して実行。13ファイルを同一版で交換。READY、--help、REVIEWED_SHAを確認。
2. [P13更新ブロック](project-standing-plan.md)：MODE=update、REPOを本人管理clone、
   OLD_SHA/OLD_TREE・NEW_SHA/NEW_TREEを設定。13ファイルとも同一版にする。
   status、メニュー17・18の存在を確認して0で終了。remote観測や取込は不要。
3. [P17更新ブロック](project-schedule-status.md)：独立単一ファイルで今回は据置可。
   版をそろえる場合のみ mode=update、repo・old_sha/old_tree・new_sha/new_treeを設定。
   /usr/bin/python3 -I -B で固定先の --help を確認。通常の履歴照会は不要。

中央定義は両配布の tools/project_api.py 内。project_config.json を手編集しない。
本人の固定配置先・既存ショートカットを保持し、最終的に各マーカー、配布内容、statusを再確認する。

## 停止とrollback

- 途中失敗時は後続を実行せず、各配置の実ファイルとマーカーから交換成立分を判定。
  配置先不在・不一致なら起動せず、stageとbackupを保全して各ガイドの復旧手順を使う。
  同じ排他・状態検証・SHA照合を省略しない。backup衝突時は上書きしない。
- 交換成立分のみ逆順に、旧新版のSHA/treeを交換して実行。P17とP12/P10は更新ブロック、
  P13はMODE=rollback。戻す前にも保留なしを確認。状態ファイルは巻き戻さない。
- 新対象を含む保存済み案（v2）は旧P13非対応。交換前の移行先検査で停止する。
  案を保持するなら新版を維持。不要と本人が判断した場合だけ新版のメニュー12で保存済み案を
  破棄し、既知・本人申告記録の保持を確認してから再検査。手編集やv1への強制変換は禁止。
- 将来、新対象の履歴が発生した後は、履歴非対応版へは戻さない。実行側を停止し、
  互換readerを保持して履歴・未確定処理を本人確認する。履歴やfloorの削除は禁止。
