# Step 19 PR-B1：新2リポジトリの個別実行（初期無効）

本書は初期無効版の実装／レビュー範囲。対象の追加認識・候補案・歴史照会は実行権限ではない。新2対象には本人が別途承認した制御変更と世代受入が必要。[本人制御・停止／復旧・導入](project-individual-control.md) も参照。 standing・P4/P6・新規登録・親参照範囲・規約展開の認可を広げない。

## 認可分離

|経路|従来2repo|新2repo|
|---|---|---|
|P9 個別実行|従来のv1のみ|専用の単一要求v2のみ|
|P9 standing|従来のv1条件維持|拒否|
|P4/P6|従来の対象・認可|拒否|
|P10, P13/P21|既存の読取・案の条件|歴史照会／ローカル案のみ|

v2は別の権限ではなく、既存の共有個別grantの異なる厳格なschema。要求／承認コメント本文の形式とdigest、時刻、公開App条件、本人直接承認、履歴のキーを変更しない。新規対象は明示individual、applyと世代・段階・境界・main・grantの個別確認。dry-runでも共有L/Wへのclaimと終端記録が生じる。新しいrepo名を汎用実行設定に追加する手順はない。

共有個別grant解釈不能時は新旧の通常実行を停止する。正規で期限切れのv2が残っている場合は新規個別認可なし。既存の独立standingを無効にしたとはみなさない。新旧v1/v2の交替は、本人CLIの排他・pending解除・metadata照合と本人確認による次grant発行のみ。Secret値の以前のコピーを戻さない。復旧で同じ要求を再実行しない。

started単独の復旧は既存の**独立したexact abandon**を新対象でも使う。既存v1の decision=abandon は旧run終了・独立した本人直接承認・期限・正本の request ID/digest と完全一致した未解決記録だけに対応する。v2通常grantではabandon不可。復旧runは通常実行に戻らず、Project書込・新規通常claim 0。abandonedは成功証明ではない。Witness prepareのabort/finalizeは既存の別復旧承認。通常ゲート全体OFFからの独立復旧は未実装（R12）。復旧不能なら全体HOLDのままにする。本人の実状態確認と必要な正規処置を経ず再開しない。

## 検証点

- runtime: actor、repo、branch、workflow、attempt、mainを既存条件で照合。新対象では制御PRのmerge時刻より厳密に後に作成されたrunを要求する。job開始時刻は時間予算にのみ利用し、旧runの復活は許さない。
- 起動からclaim前に公開要求・承認の再照合、正本検証、terminal replay除外、対象の固定identity／公開revision、制御記録／PR／main／期限、予算の検査。新規対象が認可可能でも、未登録・private化・権限低下の場合は正常なProject更新をしない。
- claim後、既存P9の再照合・L/W・Project項目revisionを確認。新対象専用adapterは既存の対象1件に制限し、登録やcategory書込を許さない。各書込直前に制御と期限、残量を再照合し、statusは最後に変更。既に送信した書込は取消しできない。応答不明や部分更新、送信後の終了時再観測失敗はstartedのまま停止。
- R22: claim後でも限定adapterの送信証拠がゼロである場合のみ、Projectの予算・制御・guard等の失敗を failed で確定できる。実GraphQLではrequest構築後・transport入口直前で単調な送信開始を記録し、応答形式とIDを確認した場合に別の応答確認を記録する。その他のtransportではmutation呼出し直前から保守的に送信可能性ありとする。P3のattemptedやmutation_count、現在値不変だけを未送信の証明にしない。失敗時はadapterを閉鎖し、L/Wのterminal追記専用余力・残りjob時間・正しいclaimのfresh検証・再余力確認が必要。Project予算の欠落自体はL/Wへのfailed記録の禁則にしないが、writerヘッダー欠落・時計不連続・履歴不整合・追記失敗は全体HOLD。再送も自動abandonも行わない。
- 新対象の制御読取不能、data不整合、権限不足はclaim前なら該当候補を拒否。共有正本の不整合・prepare未解決・started未解決・部分更新は全体停止。旧2対象だけを評価する通常起動で新規制御APIを呼ばない。P9のGit checkoutは新制御の第一親履歴検証のため履歴ありとする。REST追加とは別の負荷であり、実環境測定待ち。
- workflowのGITHUB_TOKENは従来のcontents/issues/actions read。固定管理元のGet a pull requestは [公式REST権限](https://docs.github.com/en/rest/pulls/pulls?apiVersion=2022-11-28#get-a-pull-request) によりContents readが選択可能なため、独立のpull-requests readを追加しない。APIエラー時は停止し匿名や別の資格に切り替えない。実環境での権限確認は別承認。
- GitHub APIの読み取り一貫性や即時失効、複数フィールドCASを仮定しない。互いに整合した古い応答の再出現を全て識別することはできないので、制御変更時の本人受入と旧run排出が必須。

## API予算（新対象、推定と合成試験を区別）

- public ingress REST、Project GraphQL、L/W RESTの既存応答ヘッダーを別 resource ごとに記録。専用の残量照会は行わない。L/Wは同じ本人枠を共有する可能性があるため合算の保守見積り。HTTP回数とGraphQL pointは別単位。匿名APIの追加消費はない。
- claim 前には新規要求の最大3フィールド変更、受付ページ数、終端追記余裕を仮定して判定。ジョブの15分上限と短期grant・要求の期限のうち短いものを使用。未知ヘッダー、残枠不足、時刻不連続、reset境界、通信・権限失敗は新対象の認可を行わない。
- 予算は予約された枠でも処理時間保証でもない。外部クライアント消費、二次制限、pagination、通信遅延、終端追記競合はなお存在する。新対象のGraphQL読み直し自動retryを抑止し、mutation再送禁止を維持する。送信済み後の不明はHOLD。余裕不足で全フィールドを変更できない場合に成功扱いしない。
- 新対象の通常grantは1要求のみ。従来の内部 fresh 上限3を新対象の3件連投許可にしない。性能のためにfresh検査を省かない。

実環境有効化の判断は、本人更新・独立レビュー・権限の事前照合・排出手順を前提とする。CIや公開runのsuccessのみでは個別結果・Projectの現在値の一致を証明できない。
