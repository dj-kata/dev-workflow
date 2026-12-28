# P12 第一段階：本人専用の個別承認補助（レビュー候補）

親 #25 / P12 #52。**実環境では未有効化。独立レビューと本人承認後に試す手順案。** 対象は既存P9の individual approve のみ。現行worker・認可・workflow・Private L/Wの設計は変更しない。G/Fは保留、会話と独立本人証跡の連動Eは将来調査。利用者はPro、個人プランでのcustom MCP writeは未確認。

## 何が省力化されるか（R2）

一度レビュー済み版をowner専用環境へ配置した後、Windowsショートカットから起動。公開受付の候補を列挙し、厳密な型・本文digest・公開metadataを再照合する。候補が1件なら番号入力なし、対象が異なる複数件なら番号を明示選択する。同一項目への複数の有効候補が残る場合はそのグループを除外し、勝手に最新を選ばない。UIでは対象・Issue/PR種別・操作・自己申告の報告元・解消申告された対応・実更新/ドライラン・要求ID/digest・公開revision・作成時刻/要求期限を日本語で表示する。本人が表示中の対象を確認し、明示確認文字列 APPROVE を入力してから、既存形式の短期個別grantをEnvironmentに設定し、直接承認を1回だけ投稿する。手動のGitHub画面、ID/digestのコピー、Secret更新コマンド、承認コメント手入力を省略。**レビュー指摘による再開はレビュー合格・マージ許可とは別**。本人による結果確認はP10実証まで残る。

### 承認画面の更新予定（R4）

4フィールド（Status、種別、本人の対応、次の一手）を「期待値 → 更新予定」として表示する。期待値は要求本文の厳格なコードから得た値であり、現在値ではない。更新予定は既存workerの計画関数（`_desired` / `_expected`）と同じロジックをレビュー済み配布設定の選択肢名・定型文に適用したもの。現行P9の受付済み6 event（working/review/verification/decision/resume/complete）の範囲に限る。実際のProject状態・権限・状態遷移の可否はworker側で再確認する。維持は「（維持）」、空欄への指示は「（空欄にする）」と区別する。特にcompleteはnext_step_code省略でも明示clearでも本人の対応と次の一手を空欄にする（既存の対応の解消条件も必要）。working/resume等では省略時の次の一手を維持する。ドライランはこの予定を検証するがProjectを書き換えない。公開コメントの任意文字列・Issue/PRタイトル・本文は表示しない。要求期限（UTC）は受付TTLから計算、個別grant期限は承認後最長10分と要求期限の短い方。承認の明示確認 APPROVE は維持する。

現行revisionは公開Issue/PRの `updatedAt`（REST `updated_at` と照合）。PR headRefOid・レビュー世代への厳密bindingを追加したわけではない。現在値やPrivate Projectのitem revisionは既存workerが検証する。CLIはProject/Private台帳を読み取らず、公開条件一致だけで未処理/承認済み/更新済みと断定しない。「本人の対応」は未解決事項のqueueのまま、追加フィールドや自動解除を導入しない。

## R1：一件ずつの承認・永続保留

| ローカル状態 | 挙動 |
|---|---|
| 未初期化・破損・消失 | 自動でreadyにしない。ownerが旧手動grant・旧承認・未確定処理の解決と排他的管理を確認してからinitialize。既存状態上書き不可。 |
| ready | 固定受付、Secretメタデータ（名前と作成/更新日時のみ）、未完了public runを確認。候補選択・明示確認・再照合後に操作前の永続pendingを記録する。 |
| reserved | grant設定前にID/digest/期限をdurable保存。書込成功・失敗・プロセス終了が不明でも次のgrant禁止。 |
| secret_written | Secret設定後のメタデータ変化を確認。対象/条件/公開候補を再確認し、投稿直前に未完了run・期限を確認。POSTが失敗/不明でも再投稿しない。 |
| posted | 直接承認のexact ID/digest・本文・App metadataを公開APIから再取得して照合。投稿/scan成功だけでは保留を解除しない。 |
| owner resolve | 本人がPrivate正本・実Project状態を確認した終端確定、または既存手順で不明状態を明示的に処置したことを確認する。後者は旧grantの期限切れまたはowner撤回による不存在も必要。未完了runがないことを前後で再照合し、表示された対象ID/digestを本人が確認し、TERMINAL または HANDLED と明示してからlocal readyへ。Secret削除・書込・Project/台帳操作はしない。 |

local journalはgrantのID/digest/期限、stage、公開承認ID、Secretメタデータ、解決したID/digest・本人申告の処置区分/時刻を保存する。秘密値・token・Private receiptは保存しない。状態は原子的な置換、fsyncで保全し、プロセス間の非blocking lockを全操作/対話中保持。クラッシュによるkernel lock解放とjournalの保留を別扱いにする。journal破損から勝手に新規初期化しない。上限に達した履歴を自動削除しない。旧IDの再承認を拒否する。

**制約**：Environment Secretは値を再読取できない。メタデータは実値やCASの証明ではなく、同秒更新・別端末/別管理者の操作を完全には検出できない。単一owner・単一状態dir・排他的な承認設定管理を前提にする。Secretを人手や別CLIで同時変更しない。更新日時が変化しない、created_at変更などの曖昧な応答は保留。runが既にenvを取得した可能性があるので、投稿済みでも前要求の終端確認/本人処置前に上書きしない。定期wakeやrun追加の競合を完全に原子的に排除するものではない。public runのqueued/in_progress/waiting/requested/pendingを保守的に拒否するが最終照合とmutationの間の競合は既存workerの検証に委ねる。public runの成功・期限切れ・cancel単独では終端判定不可。不明なら本人が既存復旧手順でPrivate正本・実状態を確認する。旧grantの停止が必要なら既存手順のowner操作、CLIは自動削除/abandon/recoveryを行わない。復旧設定のSecretメタデータが存在する間も個別承認・保留解除を拒否し、ownerが既存復旧を完了・設定を片付けるまで停止する。

初期移行：以前の手動grantが存在していても値は読めない。既存grantが終端確定または明示処置済みで、実行中/待機runがなく、他の有効なgrantがないことをownerが確認してからinitializeを明示実行する。既に設定されたgrantを読み戻したり、CLIで勝手に上書き・撤回しない。CLIの状態dirを失った場合にも同じ独立確認を必須とし、旧IDの処理済みを推測しない。別端末の状態コピーによる並行運用は禁止。

P10導入前の確認：ショートカット再起動時の保留画面または status でrequest ID/digest・公開承認リンク・Actions一覧を確認する。本人の信頼済み非公開環境から既存P9/P11のPrivate台帳検証手順で、同じID/digestの終端記録（L/Wの整合性）および実Projectの期待値・反映結果を照合する。scan成功、Project見た目だけ、startedのみ、未確定、処理結果を取得できない場合はterminal解決を選ばない。本人が正規処置を行った場合だけhandledを選び、CLIが条件を満たすまで保留する。この確認はCLIからPrivateアクセスせず本人が行う。

## R3：公開候補の抽出と重複保護

- 管理repo/owner/固定受付の公開metadata、現在mainと既存厳格parserのApp/owner/TTL/本文digest/編集有無/型検証。設定はrepo Variablesの必要コードのみ参照し、Environmentで参照対象の上書きが存在する場合は停止する（gateとjobの評価差を推測しない）。有効化・`NOT_BEFORE`・`APPLY_NOT_BEFORE`・対象公開revision・open/Completed/Mergedを確認。個別のみ、standingは対象外。期限直前（残り60秒以下）は候補から除外。
- 既存owner承認を持つID（古い/編集済み/違うdigestなどを含む）を保守的に除外。ローカル履歴IDも除外。形式不明なowner承認は本人確認へ。第三者の承認文字列を認可にも拒否根拠にも使わない。同一本文でもrequest IDが違えば別要求。公開情報から過去の処理済みや未確定を確定できない場合は「公開条件上の候補」とだけ表示する。
- 最終選択後・grant発行前・grant発行後の投稿直前に公開metadata・本文digest・対象revision・同一item競合・設定・main・期限を再確認。古い/別対象/同一itemへの並行候補を自動で優先しない。実行中run/metadata照合ができなければ停止。公開情報から判明しない過去の適用結果は本人が確認、最終認可/順序/replay/容量/未確定holdは既存P9/P11のまま。
- POST結果が不明なら再POSTしない。exact本文が1件、返却IDと一致、direct metadata等が有効な場合しかpostedへ進まない。R1 journalの保留を維持する。二重に承認したり既存コメントを変更したりしない。scan成功は個別反映成功ではない。

## 独立配置とWindowsショートカット（本人用、レビュー・承認後のみ）

- ownerが管理する別OS認証境界（例：AIには開放しないWindowsユーザー/VM/WSL環境）でレビュー済み固定コミットのファイルをコピーする。AIが変更できる開発repoや共有書込dirをそのまま実行しない。WSLの別Linuxユーザーだけでは、AIが同じWindows管理者権限で任意のWSL root/ユーザーを起動できる場合は完全な隔離にならない。AIのPC操作・端末アクセスをこのowner専用環境に与えない。CLIのパス/TTY/0700チェックは事故防止であり、同一OS主体による改変や管理者による操作を防ぐ署名認証ではない。
- ownerのWSL/Linux（通常ユーザー、Python 3.11以上、system gh）で `~/.local/lib/dev-workflow-p12` に独立配置。固定されたreview済み **完全SHA** をownerが検証し、公開repoのowner管理checkoutから次のファイルだけをarchiveで展開。既存版への上書きは避け、前grantの終端確認・レビュー後に版を更新する。以下は承認後にownerが実行する設計例であり、今回の合成試験で実行しない。

```sh
# owner専用環境。REVIEWED_SHAは独立レビューで確認した完全SHA。
# 公開repoのowner管理checkoutで実行。未レビューのブランチを指定しない。
set -eu
umask 077
dest="$HOME/.local/lib/dev-workflow-p12"
test ! -e "$dest" && test ! -L "$dest"
test "$(git rev-parse --verify "$REVIEWED_SHA^{commit}")" = "$REVIEWED_SHA"
install -d -m 700 "$HOME/.local/lib"
stage=$(mktemp -d "$HOME/.local/lib/.p12-install.XXXXXX")
git archive -o "$stage/reviewed.tar" "$REVIEWED_SHA" tools/projectctl.py tools/project_request_ingress.py \
  tools/project_update.py tools/project_api.py tools/project_diagnostics.py tools/project_config.json
tar -x -f "$stage/reviewed.tar" -C "$stage"
rm "$stage/reviewed.tar"
mv -T "$stage" "$dest"
```

- owner独立のgh認証設定：`~/.config/dev-workflow-p12-gh`（0700）にowner自身が専用認証を用意。初回owner認証は別途自身で行う（専用GH_CONFIG_DIRを指定したgh auth status / gh auth login。必要権限はレビュー後に本人が確認し、AIに資格情報を渡さない）。GH_TOKEN/GITHUB_TOKENやAIの認証情報を渡さない。CLIは固定github.com・絶対パスのsystem gh・最小環境で呼び出す。既存Project用PAT・L/W writerは使わない。必要なGitHub権限は本人のpublic metadata/Issues read-write、Variables read、Actions run read、Environment Secret管理。Environment管理権限をSecret名単位に限定できるとは仮定しない。実権限確認まで有効化しない。 [gh secret set](https://cli.github.com/manual/gh_secret_set)、[Environment secrets API](https://docs.github.com/en/rest/actions/secrets#create-or-update-an-environment-secret)、[variables API](https://docs.github.com/en/rest/actions/variables)、[gh api](https://cli.github.com/manual/gh_api) 参照。grantはstdin（不変URL/Secret名）、承認はstdin JSON、shell=False。API応答・stderr・secretを公開ログに出さない。CLIはSecret APIのmetadataのみ参照、値は取得しない。
- 初回 `python3 -E -s -B "$HOME/.local/lib/dev-workflow-p12/tools/projectctl.py" initialize`。通常起動はactionなし（menu：未初期化ならinit明示確認、pendingならresolve選択と明示確認、readyならapprove候補表示）。`status` はlocal journalのみ、`resolve` は本人確認、`approve` は候補表示・明示承認。確認迂回オプションなし。対象ID/digestは画面に表示し、確認語は短い APPROVE / TERMINAL / HANDLED。通常はIDのコピー不要。secretやコメントを繰り返し投稿しない。
- Windowsの本人アカウントでは、レビュー済み版 `tools/projectctl-shortcut.ps1` を自身の信頼済み場所から `-Distribution Ubuntu-24.04 -OwnerUser <隔離済みWSLユーザー>` を指定して実行すれば「P12 Project approval.lnk」をDesktopへ作る。既存ショートカットは上書きしない。通常のホーム配置 `/home/<OwnerUser>` が前提。別ホームならowner自身がリンクの引数を正しく設定する。Windowsショートカットはownerだけが押すこと。Windows native上から本番CLIを直接実行しない。Windows環境の合成試験はコア/lockを検証し、実ショートカット作成とWSL/ghログイン・権限は本人の実機pilotで別確認する。
- 停止/rollback：新規承認を停止、未確定/既存grantをownerだけで確認・既存の復旧作業へ。AIからSecret/台帳を操作しない。CLI撤去時も管理journalを保持し、処理済み/不明の証拠を失わない。P9の既存手動経路を維持。P10結果照会、P13 standing管理、P14完了イベント、P15展開には着手しない。

## 合成試験

`python -m unittest discover -s tests`（CI Ubuntu/Windows）。fake gh/adapterによる実parser・状態・stdin・JSON・owner操作確認・多重起動（別プロセス）・再起動を検証。実Project/Private repo/Secret/実承認コメント/API mutation/実workflowの起動は行わない。運用証拠がない場合に未処理/反映済みとみなさない。
