# P13 A1b-1：本人の読取確認と安全な設定反映の設計追補

関連：[#74](https://github.com/dj-kata/dev-workflow/issues/74)、[#60](https://github.com/dj-kata/dev-workflow/issues/60)、[#25](https://github.com/dj-kata/dev-workflow/issues/25)、P21。基準は #72/#73 マージ後の公開 main、P19方式A・Step 17完了。Step 14の限定pilotは本人が後片付けまで完了。ここで説明する設定例・API応答は合成例であり、実際の設定・認証・台帳を示さない。

## 今回の実装と使い方

既存のP13 A1aにメニュー18を追加。旧1〜16と既存ショートカットは不変。P21統合版では17（AI候補取込）も維持し、18と独立して動作する。remote adapterとローカル排他/分類を独立した `project_standing_remote.py` に実装。認証インターフェースは専用providerを受けるだけ。**本人用の実credential providerは未設定**。取得・登録・既存資格情報の探索・入力プロンプト・認証のfallbackはいずれも今回追加しない。実アカウントで使うための登録方式は独立レビュー・本人承認後に別途実装。menu18の合成経路は本物と同じadapter、GET固定endpoint、分類、ローカル排他を検証する。

通常版のmenu18：
```text
18. 本人用remote状態観測（読取のみ）
本人用remote観測（読取のみ・認証は別途承認、実値や旧処理終了を証明しない）。
停止: REMOTE_AUTH_NOT_CONFIGURED / remote未確認、反映準備未確認。
専用読取 GET試行: 0 / 上限 32。
匿名一覧キャッシュ・ローカル案・本人申告の記録は変更しません。
```

専用providerを模擬したStep 14-8相当の初期状態は次のように分類する。

```text
観測分類: INITIAL_DISABLED_ENV_ABSENT_OBSERVED（反映準備・旧処理終了・承認を示しません）
remote standing flag: false（取得時点の変数のみ）
Environment policy metadata: 一覧完全取得上なし
Secret実値・repo/組織側の代替Secret・旧runのsnapshotは未確認。
個別承認: 関連有効化flag観測 / grant metadata なし（Environment一覧のみ）
workflow: active観測（旧run、未処理、個別結果は未確認）
ローカル案: なし / 既知コピー: なし / 本人適用記録: なし
三者は独立。remote値との一致を証明しません。実設定変更なし。
専用読取認証 GET試行 9/32 / 応答 ...
```

- standing=trueは `HOLD_ACTIVE_OR_INCONSISTENT`、明示falseでEnvironment policy metadataがあるなら `DISABLED_POLICY_METADATA_ONLY`。falseでローカル記録/準備flag/workflowの条件が異なれば `DISABLED_LOCAL_OR_REMOTE_RECHECK`。値不明・recovery metadata存在なら `HOLD_REMOTE_UNVERIFIED`。
- 取得失敗、権限不足、404、ページ途中/件数不一致、重複名、不正型、redirect、repo/owner/main/Environment/workflow不一致、Environment変数shadowは固定診断で停止。404だけでSecret不存在としない。完全なEnvironment metadata一覧の「なし」はEnvironment内のみ。repo/組織側の代替Secretがないこと、既存grantが無効なこと、旧処理終了や実際のworker適用は証明しない。将来の実反映では追加の明示的証拠が必要。
- api.github.comの固定GETのみ。host/path/query固定、scope/owner/repoの照合、main SHAを前後照合。レスポンス4MiB/GET、32GET、120秒soft budget（通信中の最大10秒timeoutとは別、OS/socketにより物理時間は保証しない）、各一覧最大5ページ。variablesはper_page=30、secret metadataは100。任意入力のURL、redirect、proxy、書込み、再送・自動fallbackなし。既存P19予算クラスを専用読取分に再利用し、匿名観測と混同しない。レスポンス本文・任意変数名/値、Secret値、tokenは表示・保存しない。
- P13のstate/既知コピー/本人適用記録は変えず、remote snapshotはメモリ上の観測結果だけ。正常/異常の固定診断、件数、取得量、観測残量のみ表示。観測は原子的ではないので別端末の競合や同秒ABAを検出し切れない。表示を反映許可や永続的な証拠にしない。

開始境界を直すには既存menu5の選択8「終了期限維持・開始境界再設定」を使用。現行案および既知記録の開始時刻を前倒しせず、現在から5分の未来境界を超える整数秒を選ぶ。終了時刻・対象・events・identityは保持。プレビュー後に `SET` が必要、取消・残時間不足・プレビュー期限切れでは既存案を保持。延長を勝手に行わず、必要なら別の明示期限変更。menu7は比較根拠（本人の既知コピー/申告、remote未照合）と追加/削除・イベント増減件数・全対象の期限変化を表示する。既存の保存前freshと `SAVE_UNVERIFIED` の意味は変えない。

操作例（必要な安全確認を施した将来の通常経路、現時点では実適用未実装）：

| 対象件数 | 旧：個別URL収集の手作業＋通常CLI主要操作 | P21方式D＋A1b通常目標 | guidedの追加作業 |
|---:|---|---|---|
| 1 | URL探し1回＋5〜6 | 1回貼付を含む5〜6 | 停止/復帰・本人正本確認3〜6以上 |
| 10 | URL探し10回＋5〜6 | 同5〜6 | 同上 |
| 30 | URL探し30回＋5〜6 | 同5〜6 | 同上 |

実測値ではなく主要操作数の見積り（候補取込を1つの主要操作として数える）。起動→候補一括取込→対象選択→イベント/期限確認→差分→本人明示承認。P21 D方式の実装では候補貼付の安全な終端に画面のnonce入力が別途必要（上表の主要操作に加えて明示操作1回）。選択後の明示承認・fresh再取得も省略しない。選択/警告/再確認が必要なら増える。対象ごとの権限変更を暗黙に承認しない。

## R1：A1b-2以降の停止、旧要求、競合（設計のみ）

既存workerの `not_before <= created_at <= now < expires_at` は同秒を許す。次の案の開始境界 S は `max(旧開始、global開始、floor(now+安全余裕)+1秒、最後に観測した旧要求の厳密な次秒、停止観測の厳密な次秒)` 以上、かつ終了期限より厳密に前・最大30日とする。これは同秒の要求を旧扱いとするための境界であって送信者時刻を偽る手段ではない。停止中に追加された旧候補も境界前は失効し、必要なら本人が新境界後の別要求を判断する。global開始を変更して個別承認を巻き込まない。旧policy実値不明は推測復元禁止、本人の停止・旧候補失効への明示同意が必要。

| 段階 | 要件・異常分岐 |
|---|---|
| LOCAL_PLAN / PUBLIC_FRESH / DIFF | 固定対象＋numeric identity/revision、本人の正本、旧設定は未読値を推定しない。公開cache不可。認可差分・開始/終了・旧要求失効を表示。取消は0 write。 |
| OWNER_CONFIRM / RESERVED | 承認対象に対象集合/イベント/期限/境界、観測版・main・環境、旧状態と予定副作用を束縛。二重端末・別主体の操作を避ける。明示承認前に実設定変更しない。 |
| QUIESCING / DRAIN | guidedは本人操作でstanding停止、固定workflow停止を明示確認する。自動停止は別承認後のみ。旧runがSecret snapshot取得済、停止直前に起動、遅延起動、待機/queue残存を検出。workflow disableは新規トリガー抑止であり、実行中run取消ではない。個別承認も起動経路共有ゆえ停止中は影響あり、既存grant/pendingの処置を先に本人確認する。 |
| FINAL_RECHECK | readback、全走査、P12 pending、remote/公開identity/revision/main、関係、時刻・残予算再確認。新run発見・別端末再有効化・状態の矛盾・承認後の対象/main変更・同秒更新・開始期限の進行で停止/差分再提示。 |
| PUT_PREPARED / ACK_META | 実装前にjournalと外部状態の照合契約を独立レビュー。Secret PUTは最大HTTP 1回、201/204とmetadataの明確な進行を別々に記録。喪失/不明/同秒更新/部分成功ならHOLD。metadataだけでは送信完了・値一致・受理を認定しない。暗黙の再送・rollback・復元禁止。 |
| RESTORE_PREPARED / CONFIG_OBSERVED | 本人が承認した場合だけ復帰候補。元から停止したものを有効化しない。開始境界Sが復帰前も未来であること（安全余裕）を確認。応答不明や境界経過はHOLD、2回目PUTによる自動延長禁止。外部変更発見時は本人が状態を再観測・新transaction判断。 |
| HOLD / OWNER_RECOVERY | 追加副作用なし。別途本人判断による独立した処置・新規確認。自動再送・自動復旧・自動再開禁止。旧値が知られていても新境界とfresh照合が必要。 |

最終走査→次の操作はREST上の原子同期でない。旧runのSecret読込、遅延イベント、ページ間状態変化、同秒更新/ABA、外部管理者、別端末の競合を数学的に排除できない。#48への投稿やworkflow手動起動による確認、既存認可/worker変更、ledger/Project確認はこの設計の範囲外。P9全体の受理/個別結果は本人の既存承認手順の別証拠。安全性が立証できないまま「見込み」で再開しない。

[GitHub Secret読込時点](https://docs.github.com/en/actions/reference/security/secrets#when-github-actions-reads-secrets)、[workflow無効化](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows) を参照。

## R2：旧処理終了の走査契約（未実装）

1. 固定P9 workflow ID/path・main・停止観測を記録。active状態列挙はqueued/in_progress/waiting/requested/pendingを個別に全ページ照合し、filter結果/total_count/次ページ/一意run ID/attempt/repo/workflowを検証する。途中ページ、欠落、1000件境界到達、timeout、通信/API失敗・rate stop、未知status、状態変化の矛盾はHOLD。取得不能を0件としない。曖昧な検索分割で重複欠落を推定しない。
2. 停止前から既知のrun ID/attemptの集合を蓄積する。各run/attemptを個別GETし終端と対象jobの終端を照合、rerun・attempt差・別workflow拒否。一覧から消えるだけでは終端としない。runのsuccessだけで個別要求成功とは判断しない。
3. 未知status/遅延起動を見落とさないため、追加のunfiltered走査と停止前後のwatermarkを確認。対象となる時系列を完全に照合できない（上限/既知終端の欠如を含む）場合はHOLD。既知でない古いrunの有無を時刻だけで除外しない。
4. 少なくとも2回の独立全走査と停止readback、間隔後の再走査、最終確認で新しいrunが現れれば再評価。完全性・全終端が立証できない場合はHOLD。待機時間上限・全体予算を定め、無限poll・制限を回避する再試行は禁止。停止前に復旧用予算も確保。
5. APIには全runのatomic snapshot/CASはない。複数走査の一致は観測上の停止であり、遅延した新規実行があり得る。設定に依存する旧snapshotを完全に除去した保証ではない。主体分離・単一owner操作・明示停止の維持を前提としても、不明はHOLD。保証できない事故への処置は独立レビュー・本人判断で残す。

[workflow runs REST](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow) のstatus別検索は1,000件上限。上限とは取得完了の証拠ではない。

## R3：権限、初回移行、journalと排他

[認証ユーザー](https://docs.github.com/en/rest/users/users#get-the-authenticated-user)、[repo metadata](https://docs.github.com/en/rest/repos/repos#get-a-repository)、[ref](https://docs.github.com/en/rest/git/refs#get-a-reference)、[Environment GET](https://docs.github.com/en/rest/deployments/environments#get-an-environment)、[Environment Secret API](https://docs.github.com/en/rest/actions/secrets)、[Variables](https://docs.github.com/en/rest/actions/variables)、[Workflow API](https://docs.github.com/en/rest/actions/workflows) のendpoint別fine-grained権限（実装時点の公式記載、実tokenでの権限行使なし）。下表は許可候補であり現時点の権限発行・接続指示ではない。管理repoのみの専用fine-grained PATを候補とし、各用途で分離する。

| endpoint（固定管理repoの該当箇所のみ） | fine-grained権限 | 段階 |
|---|---|---|
| GET /user | 追加権限なし | A1b-1 |
| GET /repos/{owner}/{repo} | Metadata read | A1b-1 |
| GET /repos/{owner}/{repo}/git/ref/heads/main | Contents read | A1b-1 |
| GET /repos/{owner}/{repo}/actions/workflows/{workflow} | Actions read | A1b-1 |
| GET /repos/{owner}/{repo}/environments/{environment} | **Actions read**（Environment作成/変更とは別） | A1b-1 |
| GET /repos/{owner}/{repo}/actions/variables | Variables read | A1b-1 |
| GET /repos/{owner}/{repo}/environments/{environment}/variables | Environments read | A1b-1 |
| GET /repos/{owner}/{repo}/environments/{environment}/secrets | Environments read（metadataのみ） | A1b-1 |
| GET workflow runs/run/attempt/jobs | Actions read | 将来の完全走査 |
| GET Environment公開鍵 / PUT Environment単一Secret | Environments read / write | guided（追加承認） |
| PATCH repository standing flag | Variables write | autoのみ、別承認 |
| PUT 固定workflow disable/enable | Actions write | autoのみ、別承認 |

Environmentの新規作成/更新にはAdministration writeが必要だが本設計では対象外。repo Secret/Project/Private台帳/Issues/Contentsのwrite、他repo権限は不要・禁止。Environment Secret値の読み戻し不可。Environment metadataが存在しないことだけではrepo/組織同名Secret fallbackの有無が未確認で、repo Secret metadata GETには別のSecrets readが必要。現時点で追加権限を割り当てない。将来は本人の独立した現状確認を前提とし、証拠不十分ならHOLD。

名前単位のACLはGitHub側で保証されない。readでも同一repoの他変数/metadataを読める能力が残るため、CLIの固定GET・出力制限を権限分離そのものと混同しない。guidedはSecrets書込みを別承認された専用資格に限定し、autoは追加権限。既存P12/P10/P19/Project/Private用資格、ambient token/gh、AIから見える資格の流用禁止。同じWindows/WSL OS主体のAIやroot/adminによるDPAPI等への到達を完全に防げず、owner-only OS環境と実行主体分離が成立しないなら採用を見送る。A1b-1のインターフェースには保存/登録経路がない。

### ローカル排他・将来journal契約

A1b-1の観測では既存P13 `owner.lock` を持った後、P12の既存lockを非blockingで取得する。新規作成、権限変更、書込みなし。固定dirの0600 regular state/lock、0700 owner dir、symlink/他リンク/不明schema/未初期化を拒否。P12 v1 stateが有効でpendingがnullの場合だけGETを実行し、前後でlock inode/state inode/内容を比較。P13で将来の取引journal名 `a1b-transaction.json` が既に存在すれば観測もHOLD。P12の個別承認・既存操作/認可は今回変更しない。

将来書込みを実装する前に、次の双方向guardを実装・独立レビューすることが**必須条件**（今回未実装）：
- 両CLIが共通のP13→P12非blocking lock順とpersistent holdを理解し、副作用前に両方の固定状態と未確定記録を照合。P12個別承認の開始前にもA1b journalを必ず確認し、プロセス終了後の `reserved` 以降、未確定/HOLD/不明version/破損/IO不明状態でgrantを発行しない。read-only statusと本人処置は別の安全経路。通常の単一lockや消えたPIDだけでは解決しない。
- A1bの別versionのjournalは既存state.jsonと独立。想定schema: version、操作ID、stage、対象集合/期限/差分・確認のlocal digest、固定管理対象/mainの識別、旧新metadata/flag/workflowの観測、前後時刻/step-intent/固定診断のみ。Secret/token/任意API本文やPrivate情報を記録しない。0600 atomic fsync、書込前intent・応答後確定を別記し、kill/timeout/応答喪失から旧認可を推測復元しない。完全な認可判定とterminal確定を実装するまではjournalを作らない。
- 未対応旧版P12/P13・rollbackがpersistent holdを無視しないよう、将来A1b-2の導入時は両CLIの互換・固定版起動fenceを一緒にレビューする。既存credential/owner.lock/state保全。未確定中の更新/rollbackは拒否し、手動でjournal/lockを消す運用は禁止。P20完成は必須依存にしない。A1b-1は書込み・journal作成なしなので旧版への固定SHA rollbackが可能。

## R6：認可同一性を混同しない

P21-1の実候補は本人選択のローカル案のみ。イベント追加/削除、期限の延長/短縮、対象削除/追加、将来の関係による拡大は独立した差分として本人が選ぶ。未選択・候補外・過去の完了候補で既存対象を消さない。P9 v1はrepo文字列・number・kind・イベント・共通時間/個別認可等をworkerで確認するが、P13の反映前numeric repo/content identityやrevision fenceと完全同等ではない。repoの移管/削除/再作成/同名復活、別revisionへの変化を反映前のfreshで拒否しても、反映後実行時のidentity同一性を数学的に保証しない。workerの追加fenceは別設計・別承認（今回は変更なし）。

## R7：API予算と停止前計画

P19既存の匿名公開照会はC=N+R GET（N対象、R repo）。P21 D方式は初回全候補のfreshに加え、明示承認後の選択対象のfreshを必須とする。全件選択なら取込は2C。保存fresh=C、将来A1b反映前後の公開fresh=2Cを分離して見積もる。下表は全件選択時のモデルで、実測ではない。選択によって対象数が減る場合は再計算する。現allowlistは2repo、N=100も仮想・匿名で実行可能とはしない。

| 対象N / repo R | P21取込 2C | 保存fresh C | 将来A1b公開fresh 2C | 匿名合計 5C | A1b専用読取（下記の将来モデル） |
|---:|---:|---:|---:|---:|---:|
| 1/1 | 4 | 2 | 4 | 10 | 53＋増分＋復旧reserve |
| 5/2 | 14 | 7 | 14 | 35 | 同上 |
| 10/2 | 24 | 12 | 24 | 60 | 同上 |
| 30/2 | 64 | 32 | 64 | 160 | 同上 |
| 100/2 | 204 | 102 | 204 | 510 | 同上 |

P21資料の最小モデル（将来A1b公開freshを1回と仮定）では2C+C+C=4C、上記の対象件数順に8/28/48/128/408 GETとなる。A1b側の反映前後2回モデル5Cとは確認回数が異なるため、合算・混同しない。両モデルとも成功時の最小fresh照会数を示し、警告・再確認・失敗・ページ増加等は別途必要。

A1b-1はfixed GET5、一覧3、main再照合1＝最小9 GET（追加ページあり）、既知不足は0GET、取得途中不足・fenceは停止する。P19の匿名合成比較63→56→39、本人前半実測39・推定32、後半実測6とは条件が違う。
将来の暫定下限モデル：4回のowner snapshot各9＝36、active statusの最小5×2＝10、unfiltered各1×2＝2、readback4、公開鍵1＝53 GET、最大5 write候補（guidedでは本人手動停止/復帰）。別に3回のsnapshot/再確認/手動復旧等に必要な予算を具体化して予約の目安にする（例追加9＋5＋1＝15 GET以上）。ページ増加、run/attempt/job個別照合、再走査、main/対象変化、失敗復旧で増える。最終設計では実装前に上限と実際の復旧経路を固定する。残量目安は確定予約ではない。

匿名とowner認証の消費主体を別表示。GitHubユーザー単位の認証レート枠は他のtokenとも共有し得る。匿名通常60/h、認証通常5000/h等の制約（[rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)）を、別資格で独立枠になる保証としない。必要なら対象を絞り、明示fresh・停止/終端・復旧予算を満たさない場合は着手しない。停止後の不足はHOLD、取得を省略しない。display cacheは認可/freshに転用せず、残量専用GETは追加しない。

## 受入・段階範囲

A1b-1：read-only snapshot合成、初回状態/未知/404/403/429・identity/shadow/完全ページ・GET制限・P12 lock/pending・未来journal・境界保持・差分・固定版配布/rollback。実認証provider未設定を既定とし、実設定や実環境操作なし。A1b-2設計のR1/R2/R3は上記、R4/R6/R7はUX/差分/予算、R5は独立P21-1で確認。A1b-2のguided write・journal・停止drain/復旧は未実装。auto-maintenance、追加資格の実発行、P21の他方式、P19 PR2以降、P9/P10/P11/P12認可変更、実開発pilotは別承認。

v1.2.0の安全な実運用pilotに必要な先行機能を優先する。A1b-2以降の設計・独立レビュー、本人権限/実環境検証は別判断。専用公開候補受付・更なる自律化・正式展開はv1.3.0候補。P7/P8等の残条件は変えない。
