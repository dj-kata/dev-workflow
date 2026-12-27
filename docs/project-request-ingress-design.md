# P9: Project更新要求の受付経路（設計レビュー）

親Issue #25 / P9 #38。既存P3/P4/P6の設計・実行ガードを前提とする。
この文書は独立設計。後続の実装・設定手順は[受付実装ガイド](project-request-ingress.md)を参照。実Projectへの有効化は未実施。

## 観測済みの事実と未確認事項

- 現在のDot連携はIssue/PRコメントの作成とActions結果取得が可能だが、Private Project読取・新規workflow_dispatch起動に未対応。
- 既存の公開[PRコメント](https://github.com/dj-kata/dev-workflow/pull/35#issuecomment-8122659133)の公式RESTメタデータで、作成者は `dj-kata`（User ID 61326119、OWNER）、`performed_via_github_app` は `chatgpt-codex-connector`（App ID 1144995）であることを確認した。新しい試験コメントは作成していない。この観測は将来イベント配信・権限・すべてのDot/Codex要求の同一性を保証しない。
- GitHub CLIの別環境での認証・Actions write、コメントのイベント配信（GITHUB_TOKEN由来の抑止を含む）、実Project認証、実際の許可主体はP7で確認する。
- 個人ProjectのPATは保護された実行環境だけに置く。エージェントへPATを渡したり、公開Issueへ秘密や非公開Project値を出したりして解消しない。

## 比較と推奨

| 方式 | 利点 | 課題・判断 |
|---|---|---|
| 正式連携にworkflow_dispatch機能追加 | 既存P4の公開安全コードと実行IDをそのまま利用 | 第一候補。限定Actions権限と固定repo/workflow/ref、本人の許可を検証。他の任意Actions起動や他リポジトリへの権限波及が避けられなければ採用しない |
| 固定受付Issue＋型付きコメント | 既存連携の実際の作成能力と公開メタデータを利用 | 実現性の高い補助候補。以下の永続受付、主体/承認分離、再読込、無害なイベント入口の独立レビュー後のみ |
| issue_comment / issues / repository_dispatch / workflow_run | 低遅延の通知起動 | 通知だけで適用許可を与えない。repository_dispatchは別権限が必要。外部PR/任意branchからSecret付きコードを動かさない。GITHUB_TOKENによるイベント抑止を考慮 |
| 定期ポーリング | 失われたイベントの復旧、未処理の可視化 | 受付Issueを固定し、承認済み未処理要求を再列挙。定期実行自体の遅延・欠落にも備え、手動wakeも検討。単発イベントより遅延する |
| Private runner/Private repository | 非公開の要求・検証詳細・台帳を保護 | 信頼済み固定SHAの共通コードと専用最小権限。別repoでの永続台帳と権限分離を別レビュー。公開経路で詳細を扱う必要がある場合はこちらを優先 |
| #24/#34の手動fallback | 今日から使える。秘密を渡さずに済む | 正式な入口が未検証・停止中はこれを継続 |

**提案:** まず正規のdispatch機能の追加・最小権限を確認する。未提供の間は、固定受付Issueに厳密な非機密コードだけを申請し、`issue_comment: created` 等の通知と定期catch-upを補完的に使う設計を候補とする。通知だけで実行せず、main上のconsumerが受付内容をRESTから再取得・検証する。公開データだけの受付でも安全な主体・永続台帳を実証できない場合は本人の手動承認、またはPrivate runnerを採用する。今回はレビュー用設計のみ。

## 受付・本人承認・実行主体の分離

- 受付先は管理repoの専用固定Issue（番号・REST IDは採用時に本人確認、まだ作らない）。PRへのコメント、任意Issue/他repoのコメントは対象外。認可済みGitHub Appのメタデータを同一のRESTリソースから再取得する。owner loginだけでなく数値User ID、author association OWNER、App ID/slug、対象repo・Issue ID、コメントIDを照合する。イベントのsender/actor/triggering_actorと照合し、差異・欠落・未知Appは拒否。イベントからの自由文をshellに展開しない。
- ownerと表示されるApp経由の申請は**本人の直接承認を意味しない**。初期はdry-runのみ。適用の承認は別の本人に限定した信頼済み経路（Environment Required reviewers、信頼済み本人の直接操作等）を使い、承認対象のID・digest・期待revision・期限・操作コードと一致することを実証する。申請者の自己承認を許さない。Environment承認の機能可否・主体識別・本人の設定はP7/P9で確認する。
- **段階的な自動化:** 初期pilotは申請ごとの本人承認。成功・独立レビュー後に本人が明示した狭いstanding policyを別途承認すれば、識別済みAppから既登録・allowlist項目への公開安全な操作コード（例：作業中、レビュー/実機確認依頼）を、期限・公開revision・期待値が一致し、未解決の別本人対応を上書きしない範囲で逐次承認なしに扱う候補とする。対象repo、項目種別、許可イベント・値、期間、失効/停止方法、監査・復旧を固定し、効果を本人へ明示する。新規登録、優先対象変更、本人対応の解除、未確認の完了、自由文・認可外操作は包括許可しない。実際の解消・権限に基づく個別の明示確認を要する。本人が毎回行う手動承認を永続的な前提にせず、無権限の自動適用にも移行しない。今回はstanding policyの採用・設定・実行を行わない。
- 初期設定では入口もconsumerもapplyも無効。別Draftでレビューし、本人承認後のみ段階的に有効化。main限定Environment、既存P3/P4/P6と同じ共通キュー、固定SHAの公式Actions・最小permissions・実行スクリプトの信頼境界を維持する。

## 型付き要求と耐久受付

公開申請の例は以下の概念だけ。実際のProject値や生IDではなく、公開された作業項目と公開してよい指示を示す。具体schemaのバージョン・全フィールドは実装前にP3/P4の最新版と整合させる。

- schema版、公開allowlist repo、Issue/PR番号と種別、公開された操作/短文コード、公開content revision、既知の公開安全な期待値、dry-run/applyの明示。文字列長上限・exact enum・重複キー拒否・不明項目拒否・型/範囲・UTF-8・timestamp/期限を厳密に検証。任意の自由文、secret、URLによる任意APIアクセスは不可。
- 不変の受付コメントID＋正規化内容digestを要求識別子とする。作成日時と更新日時・元コメント内容を再取得し、編集済み/削除済み/期限切れ/認可取消/未知の主体を不採用にする。承認後にも実行直前に再照合する。作成イベントのみを入口としても、発火後の編集や削除を無視しない。
- consumerは永続処理状態（未処理、承認待ち、実行中、検証済み、失敗、不明、取消）を要求IDとdigestに紐付け、run IDを記録する。既処理要求の重複実行を防ぐ。汎用ackを書いた主体も固定された信頼済みworkflow/資格情報で検証し、ユーザーの似た文字列を正式ackと見なさない。必要な永続台帳が公開に適さなければPrivate runnerを選択する。Secretをコメントに書かない。
- イベントはwakeに過ぎない。すべてのページを取得する承認済み受付の定期catch-upと手動wakeを組み合わせ、失われた通知・キャンセルを再観測する。未処理の同一要求を同時実行せず、処理中のrun IDと結果を照合。公開ackには公開可能な要求ID・汎用結果のみ（Projectの項目存在・状態・件数・生値は不可）。dry-run成功をapply成功と区別する。
- P3の公開revision・Project revision・期待値・操作の整合を適用直前および適用後に確認する。順序逆転・旧要求・編集・未知フィールド・本人が更新した値は拒否。queue:maxでも100件超の取消、トリガ制限、schedule欠落があり、完全なFIFO・永久的な配信を保証しない。
- Project APIと台帳更新は原子的な分散トランザクションではない。実行中にクラッシュ、APIタイムアウト、ack失敗が起きた場合は「不明」のまま再取得し、既に反映済みなら再適用しない。部分実行に対して元の期待値と実状態を確認した明示再試行がない限り、盲目的に再送しない。取消も同様。公開報告に詳細を出す必要がある場合は公開安全な事実に限定する。

## 受入・不採用条件

1. 正式dispatchの最小権限・実行ID取得を確認。使える場合は正規入口を優先。使えない場合だけ受付方式の実装を次のレビューに進める。
2. 合成入力で本人/App/第三者/unknown app/同名主体、外部PR、編集・削除・期限切れ・重複・digest不一致、旧revision、逆順、取消、再起動・部分失敗、公開ログ漏洩を個別に検証。台帳の一意性と全ページ読取の停止条件を検証する。
3. 実運用前に承認済み試験用項目でAppメタデータとイベント、本人承認の独立性、最小権限、公開情報の境界、catch-up/重複回復・実Project再取得をPrivateに検証する。既存実項目は使わない。識別・秘密保護・永続性のいずれかが実証できなければapplyを有効化しない。
4. 実装はP9専用Draft PR、P7と独立した本人の明示承認を条件とする。狭いstanding policyによる自動適用案は個別承認pilot後に別レビュー・本人承認し、無効期限/取消/範囲外の反例を試験する。今回はコード、workflow、設定、認証、Project、タグ、Releaseの変更なし。

## 公式資料

- [Workflow dispatch REST API](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)
- [Events that trigger workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
- [Triggering a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
- [Control workflow concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)
- [Issue comments REST API](https://docs.github.com/en/rest/issues/comments)
- [Manage environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
