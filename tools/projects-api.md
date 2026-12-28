# Projects API / CLI（P3、試験段階）

実行環境（CLI / API）は Python 3.12、標準ライブラリのみ。テストのみ固定した graphql-core を使用。設定・ツールは管理リポジトリの
信頼済みブランチにだけ置く。管理対象は中央の `project_config.json` で固定した
ユーザー Project 2 と先行対象2リポジトリの公開Issue/PR。フィールドの名前・型と
選択肢は実行のたびに照合する。ここにある名前は依頼時の仕様であり、Private Project
に実際に存在することは未確認である。不一致や権限不足は処理を拒否する。

認証は [GitHub公式のProjects API](https://docs.github.com/ja/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects)
のGraphQLを使用。個人所有Projectへの書き込みには所定権限と本人による認証設定が必要。
`PROJECT_TOKEN` は管理元の信頼済み実行環境のみに供給する。エージェントや導入先に
配布しない。CLI引数、ログ、公開コメント、dispatch入力に秘密・非公開情報を含めない。
本PRはライブラリと模擬試験だけで、Secret設定、実Projectの読み書き、運用開始は行わない。

## 入力

`repository`、`number`、`kind`（`issue` / `pr`）、`event` は必須。
種別・状態・親子関係は呼び出し元の自己申告ではなく公式APIから取得する。
CLIは既定でdry-run。変更は明示的な `--apply` があるときだけ試みる。

| イベント | Status | 本人対応 |
|---|---|---|
| candidate | Todo | 解消が確認された場合のみクリア |
| working, resume, handoff | In Progress | 未指定なら保持 |
| review / verification / decision / setup | In Progress | 対応する本人対応 |
| complete | Done | 解消済みのみクリア |
| reopen | In Progress | 再Openの証拠と空欄を確認 |

`complete` は実際にCompletedのIssueまたはMergedのPRに限る。未マージでClose、
Not planned、親の子Issue全件完了などは完了根拠にしない。旧要求によってDoneを
通常のIn Progressへ戻さない。再Openは最新ReopenedEventの実時刻がProject項目の更新時刻より
厳密に新しく、本人対応・次の一手が空欄のときだけ（同秒は保留）。

- 未登録項目は既定で追加しない。 `--register theme` は親を持たない公開Issueをチームが
  主要テーマと明示選択した場合、`--register owner_action` は実在の子IssueまたはPRで
  本人対応が必要なイベントの場合のみ。登録時に種別を設定する。一般的な登録候補の一括追加はしない。
- `--category theme|task` は種別の明示変更。実際の親/子/PRの条件と照合。
- `--next-step-code` は中央設定の公開用定型文コードのみ。省略は保持、`clear` または
  `--clear-next-step` は明示クリア。自由文、環境変数からの文言注入、任意Project ID指定は禁止。
- `--resolved-action` は解消した本人対応コードを指定する。未解消・未知の別対応を上書きしない。
  次の一手のない本人対応を新たに作らない。本人対応イベントの明示コードは同じコードに限定し、
  既存の矛盾した定型文も拒否する。一致する本人対応を保持する場合の既存手入力文は変更しない。完了時の次の一手は原則クリアするが、未知の
  手入力値は期待値が照合できないので手動判断へ戻す。
- `--expected-revision` は対象公開Issue/PRのAPI `updatedAt` のUTC値。
  dry-run と apply のいずれにも必須。実際に確認した時刻を用いる。
- 未登録行への新規登録は、dry-run / apply とも `--resolved-action`、`--retry-partial`、
  `--expected-item-revision` を指定しない。既登録行の解消・部分更新・復旧を新規登録として
  扱わない。初期状態の期待値は省略または `clear`（Statusのみ標準WorkflowのTodoも許容）。
  既存値を想定する他の期待コードは登録前に拒否する。新規登録に必要な本人対応の
  定型文コードも登録前に確認する。
- 既登録行への変更には、dry-run / apply とも更新対象全フィールドの変更前期待コードを指定する。
  `--expected-status`、`--expected-action`、`--expected-next-step-code`、`--expected-category`。
  `clear` は空欄。期待値は公開済みの作業記録から分かるコードに限定し、
  非公開Projectから任意の文字列や状態をコピーして公開dispatchに載せない。
- `対象`（本人の着手優先度）への更新機能は設けない。その他の未指定項目も書き換えない。

以下は構文例（番号・更新時刻は架空、実行しない）。公開済み状態から期待コードを確認できた場合のみ
使用する。実値を知らない項目を推測で補完しない。

```bash
python tools/project_update.py --repository dj-kata/sdvx_helper --number 12345 \
  --kind issue --event review --next-step-code review \
  --expected-revision 2026-01-01T00:00:00Z \
  --expected-status in_progress --expected-action clear --expected-next-step-code working
```

## 検証・失敗・再実行

全操作は対象の状態、フィールド定義と項目を確認してから開始し、書込み直前に再取得。
各更新成功後にも対象と全管理項目を読み直し、他の値が変化していないことを比較する。
完了Statusは最後に書く。更新不要な項目を書き込まず、既存項目を重複登録しない。
読取り一時障害のみ上限付きに再試行し、サーバ指定待機時間を短縮しない。
未確認の書込みは自動で再試行しない。

GitHub GraphQLにはこの処理全体を一括実行するトランザクション/比較交換（CAS）がない。
事前読み取りと書込みの間に同じ列への手動編集が入る競合や、同じ値への復帰は
完全には検出できない。Actionsで自動更新を直列化し、競合する手動編集を避ける。
検出した不整合では追加書込みを中止する。書込み失敗や応答不明時には
`PARTIAL_OR_UNCERTAIN_UPDATE_RECHECK`（exit 5）を返す。再取得し、元の全期待値か
要求した値かが照合でき、同じ要求を再開してよい場合にだけ `--retry-partial` を明示する。
部分更新の再試行には登録済み項目の実在が必須。項目が手動で削除された場合などは、
旧登録要求を再利用して登録しない。新規登録には本人の改めての確認・明示選択が必要。
未登録の場合は対象Issue/PRの追加・削除イベント（Projects v2）も全ページ確認し、
固定Project IDの登録履歴がある場合、参照先がnull・不明、取得不完全または不整合な場合は
dry-run/applyとも追加せず、本人による手動再登録に戻す。書込み直前にも再確認する。
別Projectの履歴は固定IDと異なることを確認できた場合のみ許容する。P3は実行をまたぐ
要求履歴を保持しない。APIで見えない履歴や権限・保持期間による欠落は識別できないため、
実Projectでの履歴可視性・実際の追加/削除イベント発生確認をP7の運用開始条件とする。
登録直後にTodo/空欄以外の管理対象値を観測した場合は、要求値との一致にかかわらず
外部変更として停止する（手動の優先度「対象」は変更しない）。
不明な手編集は上書きせず手動で確認する。失敗時の自動ロールバックは行わない。
GitHub標準WorkflowやProject反映が原因でIssue/PRの `updatedAt` が変わった場合も停止する。

CLI出力は公開ログ向け固定コード（dry-run完了、更新検証済み、入力/認証/衝突/一時障害/不明な部分更新）に限定。
Private Projectの登録有無、差分値、ID、エラーレスポンス、本当のタイトルや本文は表示しない。
詳細な差分を確認する場合は信頼済み非公開の運用環境が必要。
ライブラリの内部戻り値・例外コードを公開ログに展開しない。

### 初回登録後に停止した場合（P7）

空欄のStatusと、登録時点ですでにTodoになっているStatusはどちらも初期値として許容する。
ただし最初の読み取り後に標準WorkflowがTodoを設定したり、公開Issue/PRのrevisionが
登録によって変わったり、membershipが直ちに読み返せない場合は、現在の競合検出が停止する。
合成試験でこれらを再現できるが、実際の失敗がそのいずれかであったと断定できない。
公式文書では [項目追加時のStatus設定](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-built-in-automations)
と [追加と更新は別API呼び出し](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-api-to-manage-projects)
が説明されている。[Issue status同期](https://docs.github.com/en/issues/tracking-your-work-with-issues/learning-about-issues/about-issue-statuses)
が有効な場合の影響も本人の読取確認対象とする。同期・標準Workflowの実設定や実際の時系列は未確認。

復旧は本人が信頼済みPrivate環境で項目の存在・更新前期待値と公開revisionを再取得する。
存在が確認できる場合は登録済み項目として、必要に応じて手動での再確認・新しい要求とdry-runを
行う。公開入力に載せてよいコードだけを使用し、非公開値・未知の手入力は公開せず手動対応に戻す。
未確定書込みは再送せず、登録済みかどうかが不明な場合は停止する。項目を消してaddから
やり直したり、失敗時に期待revisionを自動更新したりしない。

修正案は、独立レビューと本人判断後に (1) 初回登録対象の競合する標準Workflowを調整する、
または (2) 登録とフィールド更新を明示的な別段階とし、初期値が落ち着いたことを確認してから
新しい承認済み要求で更新する。GitHub側のCASがない限界は残る。単なるsleepや新規登録後の
revision/全管理値の照合省略、追加の無条件再試行は採用しない。本変更は失敗分類の改善に
限り、競合判定そのものおよび既存のP9 worker/exit 5/台帳のuncertain処理は変えない。
手動Actionsでは [固定診断分類](../docs/projects-automation.md) を用いるが、
普通のCLIの既存終了番号・出力は維持する。公開分類だけでは実原因・実反映有無は確定できない。

## ローカル模擬確認

```bash
python -m pip install -r tests/requirements.txt
python -B -m unittest discover -s tests
```

APIの応答・権限不足・タイムアウト・並行変更・部分失敗は合成の模擬データだけでテストする。
全10 GraphQL操作は、GitHubのスキーマを固定したローカルの
[試験用フィクスチャ](../tests/fixtures/github-graphql/README.md)でオフライン検証する。
実Projectの設定照合とテスト専用項目での読み書きは本人設定・レビュー後のP7で行う。
