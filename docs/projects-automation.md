# GitHub Projects 自動化の設計と導入手順（レビュー用）

対象は管理者が指定する個人所有の Projects と、明示的に許可された公開リポジトリ。Issue・PRを正本として、Projectsには管理に必要な状態だけを反映する。どの項目を管理対象にするか、本人の優先順位、実際の完了判断は本人に属する。

この文書は公開可能な設計・設定例であり、非公開Projectの実フィールドID、実項目、実際の運用値、認証情報は含まない。実スキーマ・既存Project Workflow・実書込み・実dispatchは認証設定と試験用項目への明示許可の後に検証する（未検証を成功扱いしない）。

## 構成と登録基準

- 管理元にAPI/CLIとGitHub Actionsを集約する。各導入先は共通規約に従い、資格情報やスクリプトをコピーしない。
- 主要な親Issue、本人の対応が必要な個別Issue・PRは登録候補。既に登録済みなら更新候補にできる。AI内で完結する細かい作業は原則Issue・PR内で管理し、全件を自動登録しない。同じ作業のIssueとPRの二重登録を避ける。曖昧な候補は手動判定。
- 登録は明示したテーマまたは本人対応を要する個別項目に限る。内容の種別・親子関係・既存状態を検証してから追加する。親Issueと子Issue、関連PRの完了は独立して判断する。
- 更新はリポジトリ・項目番号・Issue/PRの種別・公開ライフサイクル操作コードを入力とし、GitHub APIで実IDを解決する。フィールド/選択肢のIDは固定にせず、実名・型・選択肢を照合して未取得/重複/不明は停止する。
- 自動化が利用できない場合は、既存の手動更新依頼・引き継ぎルールを使い、本来の開発作業を止めない。

### フィールド

| フィールド（概念） | 方針 |
|---|---|
| Title / Assignees / Linked pull requests / Sub-issues progress | GitHubの既存情報を参照。独自のコピー、割当変更、リンク・親子関係変更はしない |
| Status | Todo / In Progress / Done。DoneはCompletedで閉じたIssueまたはマージ済みPRの条件を満たす場合だけ |
| 対象（今 / 候補） | 本人の管理項目。変更・解除しない |
| 種別（テーマ / 個別作業） | 明示登録時のルールまたは許可された変更のみ |
| 本人の対応（レビュー / 実機確認 / 判断 / 設定） | 当該対応を本当に必要とする場合だけ設定し、解消を明示確認できた場合だけ解除 |
| 次の一手 | 公開環境では承認済み短文プリセットのみ。任意の自由文・非公開の具体的な内容は私有環境または本人の手動操作 |
| 作業担当 | 必要なら Codex / Dot / 本人 / 未定の新規フィールドを別途提案。実フィールドを読み、既存Assignees等との重複・表示方法を確認するまでは追加しない |

現Projectの実際の名前、型、選択肢およびIDが未取得なら、上表の仮定で書き込まない。CLIは既存の構成が期待と一致しない場合は失敗として停止する。フィールドの削除・改名・型変更や選択肢追加は本人承認後に行う。

### 状態の遷移

| 公開操作コード | Status | 本人の対応 | 次の一手 |
|---|---|---|---|
| candidate | Todo | 未解決対応を勝手に解除しない | 着手候補 |
| working | In Progress | 未解決対応を維持 | 作業中 |
| review | In Progress | レビュー | レビュー依頼 |
| verification | In Progress | 実機確認 | 確認依頼 |
| decision | In Progress | 判断 | 判断待ち |
| setup | In Progress | 設定 | 設定待ち |
| resume | In Progress | 明示の対応解消に基づく解除のみ | 修正再開 |
| handoff | In Progress | 未解決対応を維持 | 引き継ぎ |
| complete | Done | 完了確認に基づき解消済みの値のみ解除 | 同様に解消済みの値のみ解除 |

未指定のフィールドと明示解除は異なる。新規の自動登録や状態変更は公開済みであることと各条件を検証する。別の未解決の本人対応や人が編集した不明な項目を上書きしてはならない。

操作コードに加え、公開Issue/PRの `updatedAt` および変更しようとする項目の期待コードを保持し、適用直前・各変更後に再照合する。未知の現在値や完了からの古い遷移は拒否し、再読込と新しい判断を要求する。GitHub APIにはここで使うProjects更新の全フィールドを一括でcompare-and-swapする機能がない。再取得による楽観的照合は短い競合窓を小さくするが、同時に外部から行われる操作まで完全に防げない。Projectsの手動編集とは並行させないこと。途中失敗を成功扱いにしない。

## 標準Projects Workflowとの調整（本人による確認）

[公式の組み込み自動化](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-built-in-automations) を参照し、Project右上のメニューから **Workflows** を開く。実設定は現在未確認。開いて実態を確認してから本人が判断する。

- PRがマージされたときだけDoneにする組み込み規則は利用候補。ただし独自処理の期待値照合と競合した場合は再読込し、無理に上書きしない。
- Issue/PRが閉じただけでDoneにする規則は、Completed/Not plannedやMerged/未マージCloseを区別できない場合は無効化を推奨。独自処理の確認付き完了判定に任せる。
- ProjectのStatus変更からIssueを閉じる規則、Issue statusの双方向同期は自動化と競合しうるため、初期導入では無効化を推奨。親Issueが完了候補でも自動Closeしない。
- 自動追加は広範囲の全Issue/PRを登録しない。既存ルールは登録基準に合うものだけ維持する。初期検証中は標準Workflowが追加・更新を競合させない設定にするか、テスト専用項目を使う。アーカイブ・削除に関する変更は別判断。
- 現在有効なルールや実フィールド/選択肢は私有環境内で記録し、公開Issue・実行ログへ転記しない。

## 認証方式・本人の設定

[公式のProjects APIガイド](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects)、
[ActionsによるProjects自動化](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/automating-projects-using-actions)、
[PATとfine-grainedの制約](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) を確認した。

個人所有Projectでは、現時点でclassic PATの `project` scopeを第一候補にする（読専なら `read:project`）。個人所有Projectsへのfine-grained PATの対応には制約がある。必要な公開Issue/PR読み取りが最小scopeで満たない場合は、実際のエラーに応じて `public_repo` 等の追加権限を別途判断する。最初から広範囲の `repo` 権限を付けない。将来非公開リポジトリを許可対象にする場合は改めて権限・実行環境・情報公開範囲を設計する。リポジトリの `GITHUB_TOKEN` だけでは個人Projectに直接アクセスできない。

本人の設定手順（今回は操作しない）:

1. GitHubアカウントの **Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate new token (classic)** を開く。期限を設定し、上記の最小権限から開始する。トークンをチャット・Issue・PR、他リポジトリや開発エージェントへ渡さない。
2. 管理リポジトリの **Settings → Environments → New environment** で `project-automation` を作成する。
3. **Deployment branches and tags → Selected branches and tags** で `main` ブランチだけを許可する。タグやPR、任意ブランチは許可しない。必要なら本人のRequired reviewersを設定する。環境制限を必ず先に設定し、信頼済みmainのレビュー・保護・権限管理も確認する。
4. 環境の **Environment secrets → Add secret** に名前 `PROJECT_TOKEN` で保存する。値は本人のみが入力する。SecretをRepository Secretsや他リポジトリに複製しない。
5. **Settings → Secrets and variables → Actions → Variables** を開く。最初は実行・書込みの両方が無効なまま（未設定/false）にする。関連Draftの独立レビュー・統合と環境確認後、テスト専用項目の読取dry-runを許可するときだけ `PROJECT_AUTOMATION_ENABLED=true`。書込を承認するまで `PROJECT_AUTOMATION_APPLY_ENABLED` を trueにしない。適用後も定期巡回は別の許可が必要。
6. 最初に非公開の信頼できる方法でProjectの実スキーマ・標準Workflow・最小権限を読取確認する。操作対象が承認済みのテスト項目かつ予想と一致する場合だけdry-runと書込の差分確認を実施する。

[Environment設定の公式ガイド](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) 参照。環境制限を外すことは禁止。期限切れ・権限不足・Secret未設定時は失敗、ログに認証値を出さない。認証は交換・期限管理・失効時の停止を前提とする。

## 共通workflow_dispatchの呼び出し

`project-update.yml` は信頼済みmainに入り、本人が環境と有効化を設定して初めて利用する。PR上の検証はモックのみ。呼出しトークンとProject操作トークンは分離する。

**公開入力の注意:** public Actionsのイベント入力、実行名、ログや履歴にPrivate Projectの非公開情報を含めてはならない。次の例の番号は本人が公開してよい試験専用Issue/PR、revisionはその公開Issue/PRの更新時刻。Private Projectでだけ知り得た値を転記しない。期待値のコードは、以前の公開可能な操作要求から本人が確認したもののみを使う。任意の次の一手（自由文）や実フィールド値を投げない。

### GitHub CLI（試験専用公開Issue、dry-run）

```bash
# number と revision は許可された公開試験項目の数字と公開updatedAtから指定する。
gh workflow run project-update.yml \
  --repo dj-kata/dev-workflow --ref main \
  -f repository=dj-kata/dev-workflow -f number="$number" -f kind=issue \
  -f event=review -f next_step_code=review \
  -f expected_revision="$revision" \
  -f expected_status=in_progress -f expected_action=clear \
  -f expected_next_step_code=working \
  -f apply=false
```

上の例は状態確認済み項目のレビュー移行で、既存作業項目に無条件に用いる手順ではない。新規登録は `register=theme` または `owner_action` を明示し、実際の対象条件を検証する。書込は本人許可の後だけ `apply=true` とし、必要な期待値を指定する。既に一部実行された結果を検査してから再送する場合は、元の期待値を保持し明示的な `retry_partial=true` を使う。dry-runでも同じ再試行条件を検査し、実適用直前に再照合する。失敗・不明時に自動で書き込みを再試行しない。

### GitHub REST

[Create a workflow dispatch event](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) を使う。管理元のActions writeを持つfine-grained PAT/GitHub Appトークンなど、起動用資格情報で `POST /repos/dj-kata/dev-workflow/actions/workflows/project-update.yml/dispatches` のJSON `ref=main` と上記の公開安全な入力を送る。Project PATはこの呼出しに用いない。最新REST仕様（API version 2026-03-10）は成功時のrun ID/URL応答を提供する。使用中のAPI版でrun IDが返ることを確認し、古い204応答などで一意に特定できなければ未確認とする。起動要求が受け付けられただけでは反映成功と報告しない。対応run ID、公開安全な要求コード、期待revisionを保持し、完了状態とguard付きjobの実行を確認する。dry-run成功は書込み完了ではない。

現時点のDotの連携ではPrivate Project読取・新規dispatch起動は未対応、Actions実行結果の取得は可能。Codex/他の環境では `gh auth status` と管理元へのActions write権限を別途確認する。Project PATをエージェントへ渡して解消しない。

### Issue/PR更新権限だけの場合

初期実装は#24の手動更新依頼を使用する。公開コメントの文字列を秘密付きworkflowに無条件で入力する仕組みは作らない。将来、管理元の専用の固定Issueに対してのみ、本人の作成コメント・owner確認・厳密な公開コード型・有効化の承認・main限定・同様の期待値照合を備えた入口を別レビューで検討できる。しかし同一ユーザー名義のエージェント間の区別や公開入力の漏洩、再送/編集・削除時の扱いを先に検証する必要があるため、別P9の[受付実装ガイド](project-request-ingress.md)に分離（初期無効、実Project未検証）。

自由文の次の一手やPrivate Projectの詳細なdiffをエージェント間で扱う必要がある場合は、実行部分だけをPrivateリポジトリ/信頼済みの非公開ランナーに移す選択肢を推奨する。管理元の公開コードをレビュー済み固定SHAで利用し、秘密と詳細結果はそこでのみ管理する。生のProjectフィールド値を公開実行へ移さない。

## ワークフローの安全境界・定期検査

- main・管理元の固定repository・承認された実行者のみ、初期無効、実行環境を固定、`permissions: contents: read`、公式Actionの固定SHA、checkoutの資格情報を残さない。外部PR/任意ref/公開コメントから実行しない。
- 許可リポジトリは管理元とsdvx_helperの公開項目から限定開始。リポジトリ、Issue/PR種別、番号、操作・短文コード、公開revisionなどを検証。値をshellへ埋め込まない。
- publicのrun-nameは固定、子CLIの標準出力・標準エラーは破棄する。手動更新では固定の粗い失敗分類（下記）だけを追加し、巡回・P9受付の汎用メッセージは変更しない。Private情報を含み得る件数、diff、ID、APIエラー詳細やトークンをログ、summary、artifactに出さない。詳細検査は本人のPrivate環境で行う。
- 手動更新の診断分類（実行結果はいずれも失敗）:
  - `INPUT_OR_CONFIGURATION_INVALID`: 指定・構成を確認する。
  - `PUBLIC_REVISION_RECHECK`: 公開Issue/PRのrevisionを再取得し、要求の妥当性を再判断する。
  - `STATE_OR_UNCERTAIN_RECHECK`: 期待条件、競合、応答不明等。Private環境で現状態を再確認する。
  - `API_OR_ACCESS_RECHECK`: API/アクセス等の失敗。権限・一時障害等を再確認する。
  - `UNKNOWN_RECHECK` または汎用失敗: 実行基盤・状況が不明。再確認する。
  APIから受け取った文字列で分類名を生成せず、子プロセスの固定終了番号の許可表を使う。
  書込み試行後の失敗は理由にかかわらず `STATE_OR_UNCERTAIN_RECHECK` にまとめる。これとは事前の状態不整合も同じ分類とし、項目の有無、書込みが試行・反映されたか、どの段階まで進んだか、フィールド、値、ID、件数を表示しない。公開revision・API/アクセスの分類は書込み試行前の判定に限定する。
  いずれも未適用を保証せず、同一runの再実行や盲目的再送を行わない。
- 共通の固定concurrency group `project-automation`（管理元repo内で共通）、`queue: max` / `cancel-in-progress: false` で更新と巡回を直列化する。公式[concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)・[上限](https://docs.github.com/en/actions/reference/limits)によると旧既定singleでは待ち行列1件を新要求で置換、maxでは最大100件のpendingを保持する。超過は新規要求が取消される。スケジュール/手動、同一・別項目、別導入先の要求も同じキューで共存する。FIFOは待ち始め順でありdispatch順を保証しない。手動・標準Workflowなど外部更新とのcompare-and-swapはない。
- 定期整合性検査（P6）は独立のCLI/Workflow。初期は読取/dry-runのみ、本人が許可した後に限定修復を有効化。CompletedのIssue・Merged PR等の確実な完了情報だけを扱い、非完了Close・親全子完了・停滞・次の一手不足・登録漏れ候補・不明フィールドは検出・判断依頼にとどめる。Issue/PRのClose/Merge、アーカイブ/削除は行わない。公開環境でPrivateな検出詳細を出さない。

### 整合性検査の起動・詳細確認

- 手動の `project-reconcile.yml` は `apply=false` が既定。管理元main・本人・環境制限・有効化が必須で、P4と同一のconcurrency group / queue:maxを使う。
- 定期実行イベントは公式のcron値を検証し、固定runnerのrepo数値IDとRESTで管理repoの実identity/mainを再照合する（repository webhook本文が無いscheduleにも対応）。定期実行は `PROJECT_RECONCILE_SCHEDULE_ENABLED=true` を本人が設定した場合のみ（毎時17分の予定。実行時刻は保証されない）。自動修復にはさらに `PROJECT_RECONCILE_AUTO_APPLY=true` と共通の `PROJECT_AUTOMATION_APPLY_ENABLED=true` が必要。初期はいずれも未設定とする。
- 公開Actionsは実Projectの検出件数や項目単位の詳細を公開しない。そのため定期実行の成功表示だけから、差分なし・修復済み・検出のみを区別しない。詳細は本人の信頼済み非公開端末から、環境変数 `PROJECT_TOKEN` を安全に用意した上で `python tools/project_reconcile.py --private-report` を実行する。これはlocal-onlyの読取dry-runであり、CI環境・applyとの併用は禁止。許可公開Issue/PR参照、定型検出コード、修正候補だけを表示し、生のProjectフィールド・内部IDを表示しない。別途非公開ランナーの導入も選択肢。
- 全件読取完了前の修復は禁止。未解決の本人対応・未知の手動文言は検出のみ。登録漏れ候補は登録済み子Issueからたどれる未登録親に限定し、全リポジトリの網羅的な候補探索は行わない。自動登録、親IssueのClose、アーカイブ/削除は実行しない。
- 修復候補は適用直前のProject item revision、公開Issue/PR revision、期待値と照合。途中不明・競合・失敗で停止し、本人が再読取して判断する。完了・再開を裏付けるリモート状態が検証できない場合は書き込まない。

### キューと未反映要求の復旧

- 更新要求ごとに、機密情報を含めない申請内容・公開Issue/PR revision・期待値・返却run ID/URLを依頼元の信頼済み記録で保持する。100件超の取消、トリガ上限、管理者取消、schedule遅延/欠落、失敗、応答不明、guard job skip、workflow無効などをゼロにできる永続キューではない。
- 待ち行列で処理中または一意のrun IDが取得できない状態は「未確認」。Cancelled / skipped / timed_out / failure を成功扱いしない。成功でも対象がdry-runなら書込未反映、applyならP3が要求結果を再読込し検証した成功のみ反映済み。複数要求の状態確認は個別run IDで行う。
- 取消/失敗/不明時は、実Projectの状態を本人の信頼済み非公開環境で再読込し、現在の公開revision・期待値・操作意図を照合する。既に適用済みなら再送しない。未処理が確認でき、依然必要で新しい状態に合致する要求だけを再送する。部分実行はP3の明示再試行ガードを使い、元の期待値と照合しない盲目的な再送は禁止。旧要求が後から到着しても、P3の本体ガードに従い逆転を拒否する。
- 定期巡回の次回実行は限定的な不整合の検出に役立つが、個々のreview/handoff等の取消された意思までは復元できない。手動fallbackで未反映記録を残す。常時稼働の永続的受付・追跡・再処理はP9で別途設計する。
- queue:maxはGitHub.comの現在の公式構文であり、このPRの試験はYAML契約と公式キューモデルの合成テスト。実Actionsでの複数dispatch、同一項目の古いrevision、schedule競合はP7で試験用項目に限定して検証する。秘密を使う実workflowをレビュー前に起動しない。

## 未確認の事項・次の検証

Project実スキーマ、標準Workflow設定、実Actor/認証scope、Codex/Dot起動可否、実Project更新の反映、競合時の実動作は本人設定・承認後に分けて検証する。レビュー前に環境を設定して実Secretを使わない。検証専用項目の承認→Privateでdry-runの詳細確認→許可された書込み→再取得→再実行・異常系の確認→段階展開判断の順。実作業項目を無断でテストに使わない。
