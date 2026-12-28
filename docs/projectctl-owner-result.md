# P10-1a 本人用の個別結果確認（独立レビュー候補）

親 #25 / 設計 #41 / P12 #52・#53、P12投稿確認・Windows UX改善 #54。
**P12 R5〜R8を先にレビュー・マージし、P10 PRに最新mainを通常mergeで統合・再試験してから本人導入する。** 本文はP10の合成検証段階であり、実値・実認証/実Projectを操作していない。既存P9/P11のworker、認可、Private台帳は変更しない。P10-1bの自動解除・D/EのAI照会は未実装。

## 何が変わるか

- 既存P12の承認用PATやGH_CONFIG_DIRにPrivate L/W・Projectの権限を追加しない。
- 承認後のmenuはread-only helperを別プロセスで呼び、最長120秒のlookup間隔の予算（親プロセス全体180秒のtimeout）で個別結果を待つ。次回menuでも保留中ならlookupを再開する。Ctrl+C・終了は再投稿/再承認せず保留維持。
- result（1回の照会）/wait（有限poll）は読取のみ。statusは従来どおりlocal-only。通常のapproveも設定済みなら承認後waitするが解除しない。menuの正常結果だけは既存TERMINALを提示、ownerが明示入力した後にread-only再照会と既存metadata/idleチェックを繰り返してから既存journalを解除する。不一致時は保留。HANDLEDは正規処置のためだけで通常成功の選択肢ではない。
- reserved/secret_writtenでも保存済みrequest ID/digestを利用。公開承認が見つかってもjournalをpostedへ昇格させない。grantの再設定、承認コメントの再投稿、Secret削除をしない。非postedでは旧grant期限経過/撤回と本人正規処置の上で既存HANDLEDを選ぶ。
- 25時間/7日/長期経過後も元の公開metadataとdigestを当時の作成時点で履歴として検証する。現在の認可parser/TTLは変えず、履歴用parseをclaim/approvalに使わない。元コメント編集/消失/API不能は未確認表示。L/Wのdigestのみ一致する場合も対象/revision等の裏付け不足を明示する。
- journal v1を**そのまま維持**。1aはTERMINAL/HANDLEDを本人が確認する方式のため、v2への移行・新しい自動解除の正本を作らない。v1の古いpending/attemptedを破壊せず、履歴の不足箇所は未確認にする。v2および自動解除は1bの別承認・別レビュー。

## 本人の安全条件

P12と同じowner専用OS/VM/WSL環境。AIが同じWindows主体、WSL root、ownerファイル・認証を操作できる場合は隔離を保証できない。AI開発checkoutでは起動しない。署名や固定SHAレビューは別途確認する。L/W readerは固定GET・Git fetchのみ、Project clientは固定query文書のみ。親プロセスにPrivate tokenを渡さない。Git objectはowner専用一時裸repoに取得し通常終了時消去する。OS強制終了や親timeoutで残る可能性はあり、owner管理の一時ディレクトリで稼働中のreaderがいないことを確認してから正規清掃する（共有環境に置かない）。credential/metadata/API本文/raw receipt/Private ID/Project任意テキストを公開しない。

### 追加の権限（本人がレビュー承認後に発行・設定）
1. L限定fine-grained PAT：対象L repo1つ、Contents Read、Metadata Readのみ。
2. W限定fine-grained PAT：対象W repo1つ、同じread権限、Lとは別。
3. 任意：独立classic PAT の read:project（個人ProjectのQuery用。**単一Projectにscopeを限定できない**）。実利用で最小権限を確認。L/W/P12/Project writer用PATを共用しない。この設定がない場合、終端はread-only照会できるがProject実状態は本人が手動確認する。
4. PATは期限付き、必要最小権限。ownerが各read PATのscopeを確認し、担当repo読取可・交差アクセスなし、アクセス権追加禁止。Private writeを試すための実mutationはしない。P11のwriter隔離と既存Environment/Secrets/Variables/GitHub Appは変更しない。Pro契約による追加権限を仮定しない。

## 独立配置のアップグレード（マージ後・本人だけ）

既存CLIでstatusを実行してpendingがないことを確認。**pending中にコード更新・認証変更・初期化・旧版rollbackをしない**。不明なら既存owner手順で解決する。WindowsデスクトップショートカットとP12専用state/gh認証dirはそのまま維持する。旧版ツリーとjournalは別のowner-only保存先へ保全し、認証ファイルの無用な複製/外部移動を避ける。既存Secretは変更しない。

以下はP12 R5〜R8とP10の統合後にレビュー済みのexact SHAを使う例。owner管理の公開repo checkoutで実行（AIに開放しない）。P12先行PRが新しい補助ファイルを追加した場合は統合後の配布一覧に従うこと。

~~~sh
set -eu
umask 077
# REVIEWED_SHA は独立レビューで確認した統合後の完全SHAを本人が指定
test "$(git rev-parse --verify "$REVIEWED_SHA^{commit}")" = "$REVIEWED_SHA"
base="$HOME/.local/lib"
dest="$base/dev-workflow-p12"
test -d "$dest" && test ! -L "$dest"
stage=$(mktemp -d "$base/.p10-install.XXXXXX")
git archive -o "$stage/reviewed.tar" "$REVIEWED_SHA" \
 tools/projectctl.py tools/projectctl-shortcut.ps1 \
 tools/project_result_client.py tools/project_result_reader.py \
 tools/project_request_ingress.py tools/project_update.py tools/project_api.py \
 tools/project_diagnostics.py tools/project_config.json \
 tools/project_request_ledger.py tools/project_request_witness.py tools/project_request_git.py
tar -xf "$stage/reviewed.tar" -C "$stage"
rm "$stage/reviewed.tar"
chmod -R go-rwx "$stage"
# P12 R5〜R8 統合後のレビュー済み補助ファイルも同じSHAで展開・確認。
/usr/bin/python3 -E -s -B "$stage/tools/projectctl.py" --help
# 一意の退避先。既存installを削除・上書きせず入替える。
backup="$base/dev-workflow-p12.backup-$(date -u +%Y%m%dT%H%M%SZ)"
test ! -e "$backup" && test ! -L "$backup"
mv "$dest" "$backup"
if ! mv "$stage" "$dest"; then mv "$backup" "$dest"; exit 1; fi
~~~

新規アプリを起動するのにinitializeを再実行しない。P12 journalのschema v1は不変、after_meta/attempted/pending等も引継がれる。shortcutの更新/UNC署名エラーの回避とウィンドウ保持は先行するP12 R7/R8の手順を使い、PowerShellの実行ポリシーを恒久変更しない。

## P10専用ローカル設定（資格情報は書かない）

owner WSLで一度だけ作成。P11実環境で本人が独立保管済みの固定repo ID・空root anchor・checkpoint・epochを設定する。現在のrefを信用して新anchorを採用しない。read_project任意。例のプレースホルダは本人が置換する。Projectの固定node IDは本人専用のread-only queryで取得した値（既存管理番号と照合）、不要なら null。

~~~sh
umask 077
install -d -m 700 "$HOME/.config/dev-workflow-p10"
# 既に reader.json または floor.json がある場合は上書き禁止
test ! -e "$HOME/.config/dev-workflow-p10/reader.json"
test ! -e "$HOME/.config/dev-workflow-p10/floor.json"
~~~

reader.json（600、Private 値をGit/チャット/公開ログに載せない）:
~~~json
{
 "version": 1, "mode": "free-private-witness",
 "ledger_id": 111, "ledger_anchor": "<40hex>", "ledger_checkpoint": "<40hex>",
 "witness_id": 222, "witness_anchor": "<40hex>", "witness_checkpoint": "<40hex>",
 "epoch": "<32hex>", "credential_provider": "secret-service",
 "project_id": null
}
~~~

アンカー/チェックポイントに本人が保管した値を用い、同じ設定で初回のfloor.jsonを一度だけ作る（既存fileはopen xで拒否）。これは既存の独立checkpointを複製するだけで、実L/Wアクセスや履歴検証を省略しない。以後は整合したread結果だけ前進する。floor紛失時は自動再作成しない。

~~~sh
umask 077
/usr/bin/python3 -E -s -B - <<'PY'
from pathlib import Path
import sys,json
home=Path.home()
sys.path.insert(0,str(home/".local/lib/dev-workflow-p12/tools"))
from project_result_reader import ReaderConfig, private_file
d=home/".config/dev-workflow-p10"
c=ReaderConfig.parse(private_file(d/"reader.json"))
with (d/"floor.json").open("x",encoding="utf-8") as f:
    json.dump({"version":1,"identity":c.identity(),"ledger":c.ledger_checkpoint,"witness":c.witness_checkpoint},f)
    f.flush()
    import os
    os.fsync(f.fileno())
PY
chmod 600 "$HOME/.config/dev-workflow-p10/reader.json" "$HOME/.config/dev-workflow-p10/floor.json"
~~~

### 読取専用tokenの安全な供給（選択式）

- secret-service：既に利用可能なowner専用の安全なSecret Service（secret-tool）がある場合。初期設定で ownerのcredential storeに一意のキー service=dev-workflow-p10, slot=ledger / witness / project を登録。secret-tool store --label='P10 owner ledger read' service dev-workflow-p10 slot ledger などの対話入力（PATはshell引数に置かない）。helperはslot固定lookup。利用不能なら自動平文保存へfallbackしない。
- windows-dpapi：owner専用WindowsアカウントとWSL相互運用が独立している場合だけ、Windows DPAPI CurrentUserで暗号化する方法。AIが同一Windowsユーザーとして操作可能なら採用しない。owner Windows PowerShellの対話実行（管理者・恒久実行ポリシー変更不要）で、WSLのprivate設定dir内に以下を作る。受入テストは固定command/pipelineのmockで、実際のDPAPI連携は本人pilotまで未確認。

~~~powershell
# 本人の独立Windowsアカウントのみ、reviewed版インストール後
$dir = '\\wsl.localhost\<Distribution>\home\<OwnerUser>\.config\dev-workflow-p10'
foreach ($slot in @('ledger','witness')) { # Project read用は許可した場合に 'project' を追加
  $path = Join-Path $dir ($slot + '.dpapi')
  if (Test-Path -LiteralPath $path) { throw 'Credential exists; no overwrite.' }
  $secret = Read-Host "P10 $slot read-only PAT" -AsSecureString
  $enc = ConvertFrom-SecureString $secret
  $enc | Set-Content -LiteralPath $path -Encoding Ascii
  $secret.Dispose()
  Remove-Variable enc,secret
}
~~~

WSL ownerでファイルのmodeとownerを確認し、chmod 600を行う。reader.json credential_provider は windows-dpapi。helperの固定Windows PowerShell（/mnt/c/Windows/System32/...）は暗号化blobをstdinから受け取り、復号値をread-only helper内のpipeにのみ返す。固定path・OS連携不能なら照会不能として保留。テキストのPATを通常のファイル、GH_TOKEN、shell履歴、引数、Gitに保管しない。

- prompt：OS credential store/独立DPAPIが利用できない場合の明示的fallback。owner controlling TTYで非echo入力、helperのメモリ内のみ（getpass警告時は拒否）。各lookupプロセスで入力が必要なので通常は安全なstoreを推奨。自動で他providerへ切り替えない。別slotに同じ値を設定しない。Project read設定済みでも任意scope利用不能ならL/W結果と現在値の「不明」を分けて表示する。

## 通常操作

P12のWindows shortcut（先行R7版）を起動し、APPROVEは今まで通り明示。結果待ち/確認済み/未確認を日本語で表示。旧grant期限はUTC/JST＋残り秒数、期限経過だけでは解除しない。P10で通常読取結果が成立し、posted/metadata/run/全体hold等を確認できる場合のみTERMINALを提示。任意Project readが未設定なら本人が実状態を手動確認する。再照会で変化があれば保留。成功の表示から次の自動承認は行わない。

~~~sh
# owner WSLから手動で起動する代替（reviewed installのみ）
/usr/bin/python3 -E -s -B "$HOME/.local/lib/dev-workflow-p12/tools/projectctl.py" status
/usr/bin/python3 -E -s -B "$HOME/.local/lib/dev-workflow-p12/tools/projectctl.py" result
/usr/bin/python3 -E -s -B "$HOME/.local/lib/dev-workflow-p12/tools/projectctl.py" wait
~~~

ローカルstate statusはPrivateを読まない。result/waitは現在pendingへの照会だけ。Publicの元要求が編集/削除/API取得不能ならL/Wのdigest確認は部分根拠として表示し、対象/revisionの厳密一致を推測しない。W prepareやL/W不整合、orphan、token期限/回線/上限では未確定または照会不能。整合したprepare/startedは待機時間内の読取再観測だけ可能だが、確定済みのL/W pairが得られるまで解除不可。過去receipt・現在状態・公開run成否は独立。復旧はP9/P11の本人用既存手順、result helperからrepair/承認/Project mutation不可。非postedは「直接承認を観測」と表示しても自動昇格せず、本人処置と期限/撤回の条件を満たした場合のみHANDLED。HANDLEDは正常成功の言い換えではない。ウィンドウ終了・Ctrl+C・再起動でpending解除や再承認なし。

## 有効化後の検証・rollback

- 本人設定・pilot承認後、試験用の公開要求で read-only PAT範囲、L/W整合と個別receipt、現在値（任意scope設定時）、複数target、期限後・restart、非posted・保留と解除条件を検証する。実P9/Project比較とL/W確認はowner環境だけ。P10結果表示の公開ログへの投稿は禁止。
- 問題がある場合はread専用PATを個別revoke、有効期限を更新する際もscope/identity/floorを再検証する。旧PATの値に依存しない。P12既存承認PATの変更不要。正常なread credential提供だけでP9のstanding/approval資格情報を変更しない。
- P10停止は、保留が完全に解決したことを本人確認後、reader.jsonをowner専用dir内で一意の名前へ退避（floor/認証/journalは削除なし）、従来のP12手動確認へ戻す。既存の退避したレビュー済みP12 installへ戻す場合もpendingなし・exact SHAの確認、destを別名退避してから元と入替。先行R5〜R8より古い版を無断で復元しない。P10のfloorが消失・設定不一致・L/W巻戻しを示す場合は勝手に作り直さず、独立checkpointに基づくowner正規復旧へ。P11の両repo/owner等の同時侵害と同時read raceは完全検出できない。
- 1b現状態自動解除、D/EのAI経路、P13/P14/P15は別設計。ユーザー本人入力を減らすことと本人未解決事項を無条件に消すことを混同しない。

## 読取負荷と残存リスク

P11既存の全履歴検証を再利用し、同一helper内のGit workspaceのみ再利用する。通常の1回のpairは初回L/Wそれぞれ6 REST＋Git fetch1、head不変時それぞれ4 REST・fetchなし。最大6観測（待機0/5/10/20/30/30秒、合計95秒、観測時間を含む120秒予算、なお1回のI/O時間は個別timeout、親プロセス180秒上限）。無変化最大26 REST/repo（合計52）、毎回head変化時は36 REST/repo・fetch最大6/repo。任意Project現在値を照合した場合は再pair分を加算。公開側は初回/最終の元コメント直接GET、最終の全コメントページ＋件数再確認、承認直接GET、run metadata、Secret名・日時のみ。個別TERMINAL前に再観測を行う。常時巡回や本番workflow起動は増やさない。

P10のローカルfloorは観測済みの確定したpairの下限であり、保留中のWだけを正のreceiptとして採用しない。両repoと独立floor・ownerの同時侵害、読み取り直後の外部変更、元コメントの観測不可能な編集履歴は完全には検出できない。結果確認のために公開issueへprivate結果を転記しない。実際の連携は本人の独立pilotで確認する。
