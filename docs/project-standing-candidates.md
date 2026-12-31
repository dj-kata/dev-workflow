# P21-1 方式D：AI候補の一括ローカル取込

PR-Aでは候補の許可先は[ローカル案の4対象](project-standing-plan.md)。JSON入力はv1のまま。
新2対象の取込はローカル案だけで、実行・承認・反映は不可。104は内部上限であり匿名枠を増やさない。

関連 [P21 #75](https://github.com/dj-kata/dev-workflow/issues/75)、
[P13 #60](https://github.com/dj-kata/dev-workflow/issues/60)、
[P19 #69](https://github.com/dj-kata/dev-workflow/issues/69)。
[P13 CLI・固定版配置/rollback](project-standing-plan.md) のメニュー17追加。
独立レビュー・本人承認済み固定版に限って使用する。P19 R7〜R9の公開予算・表示専用cache、
P13 A1aの安全条件を維持。P13 A1bの反映機能・P21方式A/B/C/E・P16の共通規約への正式展開は含まない。

## 操作と権限の境界（R4/R5/R6）

候補は未信頼データ。**AIの提案は認可ではない。** 本人はこれまでの固定ショートカットを
起動し、メニュー17で1回の貼付（本人が表示された一時END文字列を入力）、fresh公開取得結果を見て
新規候補の ALL または明示番号選択、イベント・期限の確認、差分を見て
明示的に IMPORT_CANDIDATES を入力する。
未保存ローカル案への取込後も保存は従来メニュー8の別明示操作＋全対象fresh。
実設定の反映/個別承認/Project状態の確認は含まない。Remoteは未確認・未変更。
追加資格情報不要、固定公開REST GETのみ、既存のURL一括貼付メニュー2も不変。
P13 A1bの先行read-onlyや承認済み後続の操作とは分離し、別承認まで実権限を増やさない。

| 操作 | 1件 | 10件 | 30件 |
|---|---:|---:|---:|
| 本人による対象URLの調査・収集（旧手動方式の想定、一覧が既知なら不要） | 1 | 10 | 30 |
| P21候補一括取込の主要操作 | 6 | 6 | 6 |
| P13既存の保存（別操作・メニュー8選択＋SAVE確認） | 2 | 2 | 2 |

主要操作6＝起動→17選択→貼付→対象選択→イベント/期限確認（同一入力）→差分/承認。
貼付終了の一時文字列の本人入力は既存の空行による入力確定を置き換える（1行追加の本人入力として明記、主要操作内の入力確定）。1対象ずつの確認は要求しない。候補生成はAI側で行う。
既にURL一覧をAIが生成できる場合の既存URL一括貼付の主要操作数も少ないが、今回の差別化は
構造化したイベント・期間の提案、freshした状態/種別/タイトル、明示選択、既存案との差、
Closed/Mergedの除外、候補確認時の再検証を一連の操作として行える点。
将来の実反映は別承認ありきであり、P21-1＋安全なA1b実反映までの5〜6操作達成をこのPRで
意味しない。guidedの停止・復帰・旧処理確認や例外的な処置は別計数。

### 画面例（説明用、実対象・実設定ではない）

    17. AI候補JSON一括取込（ローカル案のみ）
    AI候補JSON v1を一括貼付（ローカル案のみ・認可なし）。空行もデータです。
    貼付後、本人が END ABC12345 を1行入力（取消 CANCEL ABC12345 / Ctrl+C）。
    [例：JSONを貼付]
    END ABC12345
    候補 2件 / 重複 0件 / 初回GET見積り3
    1. 新規候補: [対象URL] / Open / [公開タイトル] / 更新 [時刻]（ALLの対象）
    2. 除外候補: [対象URL] / Completed / [公開タイトル] / 更新 [時刻]（既定未選択・番号の明示選択のみ）
    新規 2件（既定候補 1件、既定除外 1件） / 既存 0件 / 既存イベント変更候補 0件（変更しない）
    新規候補 ALL（Openのみ）または対象番号を空白区切りで指定（空欄取消）: ALL
    AI提案イベント: working, review / 日数: 7日（参考）
    イベントと日数を明示（例 SUGGESTED SUGGESTED または 1 7、空欄取消）: SUGGESTED SUGGESTED
    【取込前ローカル差分】
    ...
    承認後の選択対象fresh見積り2 GET、取込合計見積り5 GET、別操作の保存前fresh見積り2 GET。認可・設定の反映なし。
    この差分をローカル案に取込 IMPORT_CANDIDATES（その他は取消）: IMPORT_CANDIDATES
    候補をローカル案に取込: 1件。未保存・GitHub未反映。保存はメニュー8で本人確認・全件fresh。

通常端末の行入力は貼付と手入力を区別できないため、空行や固定のCANCELだけでは候補入力を終了しない。
候補入力開始後に表示するランダムな一時END/CANCEL文字列を本人が入力する。候補データ内に
空行、メニュー番号、DISCARD等の命令らしい行があっても、候補データとして読み取り、
過長・不正入力も一時文字列まで破棄して通常メニューに流入させない。AIに一時文字列を渡さない。

新規空案がない場合はイベント・日数を明示すると、取込成功時にだけ空案から新案を作る。
既存案がある場合は必ず明示 KEEP とし、既存終了期限・各既存イベントは保全。P13既存の
編集時未来開始境界が必要なら、既存全対象への影響を含め差分で提示して確認する。
既存対象へのAI提案と現在イベントの差は「変更候補（別操作で本人確認）」、日数は参考値。
期限変更（延長/短縮）、既存イベント追加/削除、対象削除は従来の独立操作と差分確認のみ。
取込対象に既存項目がなくても削除しない。既知policy/本人適用記録を上書きしない。
親のみ選択して将来追加の子や関連PRの対象を拡大しない。Closed/Mergedは既定除外、本人の
番号明示選択・差分確認を必要とし、ClosedはProject Done/承認の証拠ではない。
異なるAI提案が同じ対象を含む場合も、既存案・fresh identityに従い重複追加しない。

## 採用schema（v1）

UTF-8 16KiB以内、targets入力1〜100（重複前）。全objectの固定keys・厳密型、重複key拒否、
bool数値/float/指数表記/NaN/Infinity/不正Unicode/未知key拒否。JSONだけ貼付し、
コードフェンス・解説・URL・コマンド・script・endpoint・credential・数値内部IDは含めない。
version=整数1、repository=現行allowlist完全一致、number=整数1..2^31-1、kind=issue/pr、
relation=explicit、parent=nullのみ。異なるkindで同じrepo/番号は全体拒否、完全重複はまとめる。
suggested_eventsは現行REQUEST_EVENTSの重複なし非空配列（本人選択まで未採用）、
suggested_daysは整数1〜30。期間は既存P13窓の検証を超えない。タイトルは入力に含めず
サニタイズ済み公開GETから取得。許可されていないrepo/未実装relationは対象だけ除外して
成功した扱いにはせず、全体拒否。将来方式Bで公式の親子/関連PR関係を再検証する場合も
単なるIssue本文言及は証拠にしない。

### AI候補生成テンプレート（P21専用、P16正式展開前）

    本人が示した公開作業範囲から、standing候補として明示された
    Issue/PRだけを選ぶ。現在の認可・Project値・Private情報・内部数値IDは
    推測も取得もしない。URL収集は本人に要求せず、公開repo/番号/種別を
    確認できたものだけJSONに記載する。
    allowlistは本人の既存公開仕様に従う。親登録から将来の子/関連PRを
    自動認可しない。完了/Close/既存設定変更の判断は本人に残す。
    次の形式のJSONを1つだけ返す。候補は最大100 inputs、UTF-8 16KiB以内。
    同一repo/番号でkindが競合する候補を出さない。
    本人の一時END/CANCEL文字列をJSONに含めない。
    version=1、targetsの各要素はrepository/number/kind/relation/parentのみ、
    relation="explicit"、parent=null。
    suggested_eventsは working review verification decision resume complete
    のうち必要なものだけ（重複禁止）。suggested_daysは1..30の候補。
    推奨値は本人未承認。説明や命令・URL・内部ID・Secret・認可・
    Project状態・実行コードはJSONに追加しない。
    不明・非公開・未承認の対象、曖昧な関連は候補に混ぜない。
    本人確認・実設定反映や受付への投稿は行わない。

例（schema説明のための架空番号、実対象や実設定の提案ではない。使用時は本人指定の
allowlistと公開情報を再確認）：

    {
      "version": 1,
      "targets": [
        {"repository": "dj-kata/dev-workflow", "number": 123456,
         "kind": "issue", "relation": "explicit", "parent": null},
        {"repository": "dj-kata/sdvx_helper", "number": 123457,
         "kind": "pr", "relation": "explicit", "parent": null}
      ],
      "suggested_events": ["working", "review"],
      "suggested_days": 7
    }

## 状態遷移と再検証

    ローカル案 → 貼付スナップショット（メモリ内digest）
    → schema / allowlist / kind検証 → 全候補のfresh public GET
    → 新規/既存/重複/除外/変更候補 → 本人選択・イベント/期限指定
    → 固定差分 → IMPORT_CANDIDATES
    → 選択対象fresh再取得・identity/revision/state/表示タイトル比較
    → 選択・ローカル案・identity履歴・開始境界の再照合
    → 未保存ローカル案へatomic採用
    → 別のSAVE（全対象fresh）→ 明示されたローカル保存のみ

入力/対象集合の確定前にlocal変更なし。取消・EOF・Ctrl+C・不正入力・途中GET失敗・
不完全な結果・id/種別/移管/再作成・選択対象状態/revision/タイトル変化・境界経過・
容量上限・照合不完全で全体未取込、再試行メニュー14へ混入しない（改めて貼付から）。
以前の成功観測を認可やfreshの代用にしない。不整合の候補について古い表示cacheは失効。
保存済み/既知/本人申告記録は保全し、未保存案の破棄・ロールバックも従来仕様。
選択対象のidentity/revisionは二回の非原子的観測、元のAIメッセージの編集/削除は監視できない。
貼付スナップショットはセッション内のみ、raw候補やdigestの永続・公開投稿なし。

現行worker v1はrepo/number/kind/eventsと期限・境界・既存認可条件を評価する。
P21/P13が取得した数値repo/content identityの比較はローカルの取り込み・保存fresh段階の保護であり、
将来remoteへの反映後のworker v1やGitHub上で対象を永続的に固定する保証ではない。
移管・同名repo再作成・再利用・取得後の状態変更の残存リスクを明示する。
反映直前のfresh・旧処理停止・本人承認はA1bで別検証。worker側の追加bindingは別設計・別承認、
現行認可を弱めず本PRでは変更しない。

## API予算（R7）

P19方式Aの既存PublicMetadata/ApiBudgetを再利用。匿名GET、最大104/batch、時間予算120秒、
有効な残量観測・server fence・不足0GET停止・明示RECHECK・通信異常時のatomic拒否を維持。
追加の残量照会は0 GET。初回候補を全部fresh（N+R）、選択S件のみ承認後fresh（S+R_s）、
別の保存操作で全案M件fresh（M+R_m）。既存案との和集合になるため別表の単純モデルと
実際のMは一致しない場合がある。表示cacheは0 GETの閲覧専用。
取消・除外・重複/既存・エラー発生の段階によって必要GET数と試行数は異なる。

空案/全選択・想定repo数R=1/2/2/2/2/4の合成モデル、実測の課金を意味しない：

| N/R | 初回候補 N+R | 承認後 fresh | P21取込計 | 保存前fresh | ローカル取込+保存計 | 後続A1b最終fresh最低1回 | 計+A1b最低 |
|---|---:|---:|---:|---:|---:|---:|---:|
|1/1|2|2|4|2|6|2|8|
|5/2|7|7|14|7|21|7|28|
|10/2|12|12|24|12|36|12|48|
|30/2|32|32|64|32|96|32|128|
|100/2|102|102|204|102|306|102|408|
|100/4|104|104|208|104|312|104|416|

A1b-2以降は別設計・未実装。公開freshが2回必要なら最終列にさらにN+Rを足し、
P19先行設計の本人認証による状態snapshot/停止drain/復旧確認の費用は別計数。
停止前には必要予算と復旧余裕を確認、不足なら停止前は無操作、停止後はHOLD。
匿名枠と後続本人専用認証の消費主体を区別し、同一ユーザーの別PATでも独立rate枠を仮定しない。
公開APIの現在の確定残量や予約を主張しない。P21匿名60/hでは30対象全選択の
2回freshや100対象の初回だけでも単一windowに収まらない可能性が高い。
残量に合う小さな候補集合を本人が明示的に再指定するか、回復待ちする。
必要なfreshを省略したり、部分取得を取込済みにしたりしない。追加資格や大規模最適化はP19別承認。
参照 [GitHub REST rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)。

## 配布・更新・rollback

新規の専用モジュール project_standing_candidates.py をレビュー済みSHAの既知ファイル集合に追加。
基本11ファイル、単独版12ファイル、A1b-1統合版13ファイル（remote/candidates双方）で、
固定commit/treeごとの正規ファイル集合を確認する
[P13手順](project-standing-plan.md)。P20は必須依存ではない。state schemaは変更なし、
owner.lock/既存記録/資格情報と独立の固定パス・Windowsショートカットを保全する。
承認前の本人環境更新、実候補投稿、Project操作、設定/Secret操作なし。
