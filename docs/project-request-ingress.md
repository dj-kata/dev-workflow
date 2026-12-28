# P9: Project更新要求の受付実装（未有効化）

対象は #25 / #38。正規の [workflow_dispatch](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) が利用できるエージェントは従来のP4を優先する。現在のDot連携には新規起動ツールがなく、実行結果取得・Issue/PRコメント操作だけが確認済み。別の権限やユーザーのPATをエージェントに渡して迂回しない。本実装はその補助経路であり、すべて合成試験済みの段階、実コメント投稿・Secret・実Projectアクセス・実workflow起動なし。

設計の比較・脅威モデルは[独立設計](project-request-ingress-design.md)（#39）。本人の確認・レビューまでは全有効化変数を未設定/falseとし、以下の設定操作は**実施しない**。

## 経路と安全境界

- 固定の公開管理repo・専用公開Issueにだけ、厳密なJSONの定義済みコードをコメントとして申請する。受付Issueの実番号/REST数値IDは本人設定まで未定。
- `issue_comment: created` は通知のwakeに過ぎない。イベント本文を信用/シェル展開せず、許可されたowner/固定Issueのwakeを先に確認。PR・他Issue・外部Actor・非main・rerunは秘密なしで拒否またはskip。定期catch-upと本人の手動wakeも同じconsumerで処理し、イベント欠落に依存しない。scheduleはdocumented cron値を検証し、repository webhook本文がない場合も固定runner identityとREST照合を維持する。定期実行は15分ごとの予定（7/22/37/52分、GitHubの遅延・欠落あり）。
- consumerはREST GETで管理repo数値ID・owner・公開状態、専用Issueの番号と数値ID/Open/非PRを再照合。全ページの重複・公式コメント件数の前後一致を確認し、対象コメントを直接GETして再確認する。許可されたApp経由ownerコメントの数値ID、App ID、名前、OWNER、作成/更新時刻、本文SHA-256を検証。データはshellではなくP3型付きRequestへ変換。実際のAppのイベント/REST配信、権限はpilotで確認が必要。
- 本人申請/承認とApp名義が同じownerでも、別物。AppのID/slugは認可を受けた申請経路の証拠であり、自由入力された `reported_agent` は自己申告で認証には使わない。本人の個別承認は別の保護されたowner認証経路から、要求IDとdigestを明示したコメントのみ（RESTに明示された `performed_via_github_app: null` が必須）。これは**人間であることの完全な証明ではない**。本人の直接認証情報をAgentに渡さない。Appの自己承認は不可。metadata欠落・不一致はfail closed。さらに直接owner承認コメントだけでは実行権限にならない。ownerの管理者用認証で保護Environmentに設定した独立のID+digest+decision短期許可を必ず照合する。Appが同一ownerの直接コメントを編集し、REST App metadataや秒精度時刻に変更が表れない可能性も考慮し、コメントを独立認可の唯一の証拠にしない。
- P3の実Project操作は既存登録済み項目だけ。許可イベント working/review/verification/decision/resume/complete、公開revisionと期待状態を必須とし、登録・category変更・対象/優先順位変更・削除・blind partial retry・任意文言なし。Completed/Mergedの実状態、保護された本人対応、実フィールド、読み戻しの厳密検証はP3を再利用。
- P4/P6と同一の `project-automation` group / `queue:max`（最大100 pending）で秘密付きjobを直列化。無関係な公開コメントはキューに入れない。待機開始順でdispatch順を保証しない。定期catch-upが未処理の有効期限内要求を再発見するが、全件配信・永久キューではない。
- ワークフローは `project-requests` Environment、main限定。管理repo側 `GITHUB_TOKEN` は contents/issues/actions readのみ、書込禁止。受付・結果確認、Project PAT、private ledger tokenは別々。ログ/summary/artifactにProject値、実項目、ID、件数、入力・API例外・秘密は出さない。
- 実行イベントの固定main SHAが現在のdefault mainと一致することをclaim前/実行直前に読み直し、古いコードでの待機要求を拒否。外部手動更新や設定変更、コメント変化、Project APIとの間に完全な分散トランザクションはない。作成/更新時刻が同じ秒の編集、件数が同時に相殺される変化、最終GET後の変更を完全には検出できない。個別承認の本文digest・直接再取得、期限、期待値、台帳で防御を重ねる。イベント通知だけで反映済みと報告しない。

## 永続受付台帳の選定

GitHub FreeでPrivate Rulesetを利用できない個人環境向けには、独立Private witnessを用いる別モードを[P11の設計・設定手順](project-request-free-witness.md)に記載する。以下の従来方式の`PROTECTED=true`は実際のRuleset保護がある場合にのみ適用する。Freeで値を偽って有効化しない。P9のその他の認可・隔離・未確定hold・順序保護は両方式で維持する。実設定と運転は別途の本人許可が必要。

| 方式 | 評価 |
|---|---|
| 公開Issueへの返信コメント | 簡単だが消去/編集、同一owner/Appによる偽応答や履歴欠落、権限共有、個別Project成否の公開推測を防げない。正式台帳に不採用 |
| 公開管理repo内の専用branch | 追記・非force更新で競合を検知できるが、管理repoの同じ書込App/他workflowの `GITHUB_TOKEN` からの構造的に正しい偽追記を排除できない。正式台帳に不採用 |
| 分離したprivate repoの専用branch | **採用**。固定 `dj-kata/project-request-ledger`、数値repo IDとPrivate状態を各API時に照合。専用のledger tokenのみに技術的な書込経路を限定、ownerの設定/認可が必須。管理repo/連携Appにはprivate repoアクセスを与えない |
| Artifact/cache/runnerのローカルファイル | 有効期限・欠落・キャッシュ失効/再起動で耐久性なし。台帳として使わない |

private ledgerの `project-request-ledger` branchは空treeのroot commitをownerが用意し、その固定SHAをanchorに設定する。各要求について `requests/<comment-id>/started.json`、その後の `terminal.json` を1ファイル1commitの線形履歴に追記。schema 2では要求comment ID、本文digest、run ID、定型状態（および放棄した場合の回復run ID）に、privateなcanonical target key（公開repo/kind/numberの組のSHA-256）、実コメント作成UTC時刻（固定小数6桁）、apply/preview区分を加える。Projectの実フィールド・内部ID、要求本文や生targetは保存しない。target key・時刻・receiptはprivateだけに置き、公開入力/ログへ出さない。未有効化のschema 1は対象順序の証拠を持たないため、既存recordがあればfail closed。今回の前提は既存空台帳（実台帳未作成）であり、既存履歴を勝手に初期化・移行・消去しない。既存recordの変更/削除/duplicate、foreign path、非線形親、tree不一致、破損、履歴欠落、repo identity/Private不一致を停止条件にする。

claimのcommitをvalidな親に対してnon-force ref updateし、読み戻しを検証してからProject処理する。同じID/違うdigest、同時競合、過去の処理済み要求は再実行しない。1つでも未確定のstartedがあれば、別要求も含めて全体を停止する。terminalは `previewed`（read-only検査）、`succeeded`（実apply後P3が最終状態検証）、`failed`（Project mutation前または確実な拒否）、`abandoned`（本人再確認後の未確定処理放棄）、`stale`（順序上の旧要求拒否）のみ。staleは実行権限を作らず単独terminalを追記するため、Project APIは初期化も呼出しもしない。部分書込み/秘密通信エラー/中断/ack保存失敗など結果不明をterminal成功/失敗で埋めず、startedのまま停止する。dry-runでも耐久receiptを書込むが、Projectへの書込はゼロ。

**信頼境界:** private repoに連携App/第三者workflowを入れず、専用writer資格情報を保護Environmentだけに保存し、branchの強制push・削除を許さず管理者bypassを含めた保護を本人が確認する。Git commit author文字列やhash-chainだけでは、書込権限を持つ攻撃者の偽appendを防げない。owner自身または専用tokenを保有する者は信頼主体。コードは設定のowner attestationと固定private repo IDを要求するが、実際のtoken scope/Ruleset/bypass/connector未導入を低権限tokenで完全証明できないためpilotで確認する。古い正当なprefixへのforce-resetは前回の独立checkpointを持たないstateless runnerだけでは検出できない。保護が必須、重要な節目の信頼済みhead SHAを別途ownerが保存しcheckpointに設定する。保護解除・repo公開・token漏洩疑いでは停止、資格情報失効、owner再監査、機械的な履歴修復/再送禁止。

R7ではfresh runnerの全履歴を固定private repo/branchからread-only Git fetchし、一時bare repository内で全commit/parent/各世代のcanonical tree・blob hash・immutable record/anchor/checkpointを検証する。REST headとrepo identityは毎回確認し、同じ実行内の検証済み不変headのみ再fetch不要。変更headは同じ一時bare repositoryへnon-force fetchして再検証する。実ledgerの伸長はREST normal non-force appendと読み戻しで確認する。cross-run cache/Artifactや要約を信頼せず、資格情報をGit config/URL/argv/ログへ置かない。最大時間/一時Git storage/履歴上限を超えたらfail closed、正常/例外終了で一時workspaceをcloseする（runner強制終了時はephemeral環境の隔離）。REST/ネットワーク・実GitHubのレート/実時間は未検証。

確定済み要求の再走査は検証済みreceiptを先に照合し、同じID/digest/target/order/modeなら公開コメントの全ページ再取得を繰り返さない。digest/metadata違いは拒否。新規候補だけを再検証し、**1 wake最大3件のfresh attempts**（既確定replayはカウントしない）で未claimの残りを次回catch-upに残す。完了していない要求を成功扱いせず、24時間の受付期限内に処理できなければ再確認して新規要求を作る。burst・他wake・レート制限・schedule欠落を完全に回避する保証はない。100ページの受付上限、台帳最大履歴、API/権限/レート/時間超過はfail closed。台帳の切詰め/削除、自動rotation、blind retryなし。詳細なモック前後比較と運用見積りは[R7性能検証](project-request-performance.md)を参照。

**R8 容量の事前確保:** 台帳の固定上限は空anchorを除く10,000 commit（要求件数ではない）。新規claimは `started` と将来の `terminal`（通常完了・失敗・preview・owner承認済みabandonのいずれか）の計2 commitを予約できる場合に限る。古い順序の拒否receiptは1 commit。各appendは同じ検証済みCAS親で、tree/commit/ref作成より前に必要容量を確認する。残り1なら新規claim不可、既存orphanのterminalまたはstale receiptには使用可能（orphanがある場合はstaleも不可）。残り0では新規appendは全て不可だが、検証済み履歴の読取・確定済みreplay照合は可能。容量不足でProject APIへ進まず、Git writeも行わない。競合で古い十分な容量の親から未参照Git objectが作られ得るが、non-force CASでref更新に失敗しProjectは実行しない。再走査は最新親で再判定し、blind retryしない。

上限接近時はownerがprivateな読取でanchor以降のcommit数・未確定receiptを確認し、受付量と残容量を管理すること。遅くとも残り2件分のcommit容量を切る前に新規applyを停止し、orphanがあれば承認済み回復を優先する。上限に達した旧実装由来のorphanは読取可能だがterminalを追加できないため、新規処理を停止して別途設計レビューする。上限値の変更、履歴削除・初期化・自動rotation・generation切替はR8の対象外。世代跨ぎのreplay/order fenceを維持する別設計が必要であり、旧台帳をそのまま捨てない。公開ログは中立的な失敗文と[起動段階の固定診断分類](#公開安全な起動診断と再確認)のみ。容量不足や個別要求の状態を識別する出力は行わず、ownerがprivate台帳を確認する。


## 同じ項目の要求順序（R6）

同じcanonical targetに対して認証済みのコメント作成UTC時刻、同値の場合は数値comment IDの昇順を要求順序とする。承認の時刻・scanで発見した順・workflow runの順、公開Issue/PRのupdatedAtや人間が戻したフィールド値そのものを要求順序として使わない。

- 最新の実apply（P3のUPDATEDまたは読み戻し確認済みUNCHANGED）を適用済みwatermarkとし、同じtargetのそれ以前の要求は拒否する。後で旧承認が届いた/定期catch-upで発見した場合も異なるrunnerから台帳全履歴を検証して拒否する。同じ秒はcomment IDの大小で判定。別repo/kind/numberの項目には影響しない。
- Previewed・確実な失敗は適用済み順序を進めない。不明なstartedは全体hold。本人が再確認したabandoned applyは「成功」ではないが、部分変更の可能性があるため別の安全fenceとしてそれより古い同じtargetの要求を拒否する。abandoned previewはProject書込が無いのでfenceを進めない。
- 先着の旧要求を後から遅れて承認して、ユーザーが一時的に元のProject状態へ戻した後でもobsoleteな指示を発動させない。意図的に同じ操作を再度行いたい場合は現在状態を確認し、別の新しいコメント/認可を作る。新規claim（watermark通過後）の実行直前はPrivateなProjectV2Item.updatedAtを読取し、要求の作成時刻以上なら拒否する。秒精度で同時刻の場合も後から手動編集された可能性を否定できないので保守的に拒否する。状態を確認した後、必要なら1秒以上経過して新しい要求を作る。読み取った正確なprivate item revisionをP3の既存expected_item_revisionへメモリ内で設定し、その後の変更も拒否する。公開入力・台帳・ログにprivate revisionを追加しない。watermarkとprivate revisionは異なるガードであり、実GitHubのtimestamp粒度・イベント網羅性・P3のcompare-before-writeを超える分散CASまで保証するものではない。
- 順序検証・既存ID/digest/metadataの確認は同じ検証済みheadで行い、通常のnon-force追記/CAS/readbackに失敗したら実行しない。誤ったstale receipt・target/時刻/apply modeの変更等も台帳再読取時に拒否する。確定済みの同一receiptは検証済みin-process snapshotで判別して公開コメントを毎回全ページ再取得しないが、これは再実行権限ではない。未知の新規claimは引き続き公開情報の直前再読取・head検証・CASを行う。

## 本人の設定（レビュー・正式許可後）

以下のPrivate Rulesetの手順は従来`ruleset`モード用。FreeでのPrivate台帳準備・W・mode・残存リスクの本人承認は[P11専用設定案](project-request-free-witness.md#本人の設定案独立レビュー別の実施許可後のみ)を参照し、実設定未承認の段階ではどちらの経路も有効化しない。

1. 必要であれば従来P4の認証と実Project schemaをP7で先に確認する。専用公開受付Issueを本人が作り、Openのままにし、通常の進捗IssueやPRと混用しない。Issue numberとREST GETの数値 `id` は公開情報のみ。
2. GitHubでprivate repo `dj-kata/project-request-ledger` を空の状態で作る（README/license/gitignore自動初期化なし）。**連携Appにアクセス権を与えない。** 独立した空ディレクトリから次を実施する想定（今は実行しない）。
   ```powershell
   git init --initial-branch=project-request-ledger
   git commit --allow-empty -m "Initialize empty Project request ledger"
   git rev-parse HEAD
   git remote add origin https://github.com/dj-kata/project-request-ledger.git
   git push -u origin project-request-ledger
   ```
   root commitのSHAを保管。GitHub repo **Settings → Rules → Rulesets** でこのbranchにactive ruleset、Restrict deletions、Block force pushes、Require linear historyを設定しbypassを設定しない。[公式ルール](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)。owner専用writerだけが操作可能なprivate repoとし、追加のcollaborator/App/自動workflowを置かない。normal appendの許可と不正force/deleteの拒否は後日試験専用の台帳で検証する。
3. ledger専用fine-grained PAT（期限付き、対象はこのprivate repoのみ、Contents read/writeとMetadata read）を本人が生成。Project操作用classic PAT（個人Project `project`、必要最小scope）とは別のもの。管理repo `GITHUB_TOKEN` も別。送信者に共有しない。
4. 管理repo **Settings → Environments → New environment** で `project-requests` を作り、Deployment branches and tags → Selected branches and tags → mainだけを先に許可する。環境Secret名：

   | Environment secret | 用途 |
   |---|---|
   | `PROJECT_TOKEN` | Project専用の最小scope PAT |
   | `PROJECT_REQUEST_LEDGER_TOKEN` | private ledger専用資格情報 |
   | `PROJECT_REQUEST_LEDGER_REPOSITORY_ID` | private repo数値ID（公開ログへ出さない） |
   | `PROJECT_REQUEST_LEDGER_ANCHOR` | 空root commitの40桁SHA |
   | `PROJECT_REQUEST_LEDGER_CHECKPOINT` | 任意、独立保管した検証済み先端SHA |
   | `PROJECT_REQUEST_INDIVIDUAL_APPROVALS` | 本人の独立した短期の要求ID/digest/decision許可。初期は未設定 |
   | `PROJECT_REQUEST_STANDING_POLICY` | 承認済みの狭いstanding policy。初期は未設定 |

   [Environment公式仕様](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)では公開repoのRequired reviewersを利用できる。Prevent self-reviewを有効にするとworkflowを起動したユーザーが自分のdeploymentを承認できない。実際のApp経由イベントはowner名義になる可能性があり、同一ownerだけをreviewerにした構成では起動/承認が詰まる可能性がある（実actor未検証）。これを人間確認の証明に使わない。別の信頼済みreviewerが参加できるなら追加の防御として利用する。同一ownerのみの場合は別途保護した本人認証経路からのID+digest承認コメントに加え、Environment secretへの同一ID+digest+decision短期許可を必須にし、Environmentのbranch制限を維持する。ownerが独立した管理者認証でsecretを変更できること、App/Agentにsecret変更権限がないことをpilotで確認する。自身のtriggerを承認できない設定を迂回しない。実際の必要reviewer/自分の起動権限/保護の兼ね合いをpilotで確認し、この方式の独立認可が実証できなければapplyしない。standing運用では同じ限定Environmentを維持し、1要求ごとのreviewerを必須にするかは別途本人判断、他workflowの保護を弱めない。
5. **Settings → Secrets and variables → Actions → Variables** に公開安全な設定を登録。初期状態はすべて無効とし、次の順序を踏む。

   - `PROJECT_REQUEST_ISSUE_NUMBER` / `PROJECT_REQUEST_ISSUE_ID`：固定公開受付Issueの数値。
   - `PROJECT_REQUEST_LEDGER_ISOLATED=true` / `PROJECT_REQUEST_LEDGER_PROTECTED=true`：private repo・writer分離と保護を本人が検証した後の承認。値だけで実設定が証明されたとはみなさない。
   - `PROJECT_REQUESTS_ENV_READY=true`：main限定の環境、認証、Event/actor、台帳の条件を確認後のみ。
   - `PROJECT_REQUESTS_APPROVAL_READY=true`：ownerの管理者認証とApp/Agentの権限分離、保護Environment secretの独立承認経路を本人が検証した後のみ。これらの変数はowner attestationであり実権限を証明するものではない。
   - `PROJECT_AUTOMATION_ENABLED=true` と `PROJECT_REQUESTS_ENABLED=true`：独立レビュー後の承認済み試験でのみ。UTCの `PROJECT_REQUESTS_NOT_BEFORE` を有効化境界として設定し、それ以前のコメントは対象外。
   - 書込試験を本人が許可した場合のみ `PROJECT_AUTOMATION_APPLY_ENABLED=true` **かつ** `PROJECT_REQUESTS_APPLY_ENABLED=true`、別のUTC `PROJECT_REQUESTS_APPLY_NOT_BEFORE` を設定。初期のdry-run要求を暗黙にapplyに変換しない。境界より古いapply要求は無効。新規の正しい要求を作る。
   - `PROJECT_REQUESTS_SCHEDULE_ENABLED=true` は定期補完を別途許可後。未有効でも承認済みwake/手動起動を設計上利用可。
   - `PROJECT_REQUESTS_STANDING_ENABLED=true` は後述の限定policyを別レビュー・本人承認し、個別pilotが成功した後の別設定。初期不可。

この設定値・Secret・repo・branch・受付Issueを今回のPRでは作成も変更もしない。

## 申請・承認・個別pilot

公開可能な値だけを使用する。Private Projectからだけ知り得た実値・自由文を転記しない。以下は合成例であり、そのまま実作業項目に送らないこと。

```
project-request/v1
{"repository":"dj-kata/sdvx_helper","number":1,"kind":"issue","event":"review","expected_revision":"2026-01-01T00:00:00Z","expected_status":"in_progress","expected_action":"clear","expected_next_step_code":"working","expected_category":"task","next_step_code":"review","apply":false,"authorization":"individual","reported_agent":"dot"}
```

要求は最大4096byte、重複/未知キーなし、明示型と固定値域、24時間以内、編集不可。公開revisionは実際の対象Issue/PRのupdatedAt（公開された最新の秒）を使う。expected各値は公開安全な前提として本人が確認できる場合のみ指定。解消済み本人対応を明示する `resolved_action` を含める場合は本人が実際の解消を確認して個別承認する。完了時もP3のCompleted/Merged確認が必要。実際のGUIDや非公開値は不可。

本人は内容と公開revision、前提、操作の妥当性、実験用項目を確認し、直接owner認証環境から未編集の要求本文UTF-8（prefixと改行を含む）のSHA-256、comment IDを取得した上で別コメントを承認する。

```
project-approve/v1
{"request_id":123,"digest":"<要求コメント本文の64桁小文字SHA-256>"}
```

併せて本人だけが設定できる保護Environment secret `PROJECT_REQUEST_INDIVIDUAL_APPROVALS` に次のschemaで同じID/digest/decisionを短期間だけ許可する（期間は最大24h、最大100件）。自然文やProject値を含めず、承認コメントの時刻が許可期間内であることを確認する。これはP7の個別pilotおよび例外操作の独立認可であり、Appがコメントを編集できたとしてもsecretとの一致なしで実行できない。

```json
{"version":1,"not_before":"2026-01-01T00:00:00Z","expires_at":"2026-01-01T06:00:00Z","approvals":[{"request_id":123,"digest":"<元の64桁SHA-256>","decision":"approve"}]}
```

同じApp経由、metadata欠落、digest違い、複数の矛盾する承認、編集、期限切れ、独立許可不一致は拒否。明示 `authorization=individual`（省略時もindividual）の要求をstanding policyで代替承認しない。applyを試すときは別の新規要求に `apply:true` を指定し個別承認する。

受信側はwake成功、job終了、Projectの反映を別々に扱う。公開Actionsの成功メッセージはスキャン完了だけで、申請成功ではない。本人はprivate ledger branchのstarted/terminalを確認し、`previewed` はProject未変更、`succeeded` は実applyの読み戻し済み、`failed` は拒否、terminalなしは未確定、記録なしは未処理/無効/未承認のいずれかとして扱う。必要なら本人のPrivate環境で実状態を再読込する。機密値やprivate receiptを公開連携や公開コメントへ貼らない。

## 中断・競合・削除の回復

- イベント欠落は新しいscheduleまたは本人手動wakeで全件再列挙する。処理済みIDは再適用しない。旧要求・期限切れ・最新状態との不一致は新しい要求を作る。未確定runは結果確認まで反映済みと報告しない。
- 台帳のstartedが残った場合は全体停止。元の受付コメントが消えていても台帳が残る。実際のProjectを本人がPrivateに再読込し、元runの完了/取消と現状態を調べる。旧runの終了時刻より後に、別の直接owner認証から以下の放棄承認コメントを投稿する。consumerは元runの固定workflow/path/repo/main/attemptと完了時刻をRESTで検証し、未完了・古い承認を拒否する。
  ```
  project-recover/v1
  {"request_id":123,"digest":"<元の要求digest>","decision":"abandon"}
  ```
  独立した `PROJECT_REQUEST_INDIVIDUAL_APPROVALS` の同じrequest_id/digestで `decision:"abandon"` を設定する（approveとは別。元run完了後の本人再確認が必須）。直接コメントだけでは放棄できない。
  これは未確定な旧要求をabandonedと追記するだけ。成功扱いせず、Projectに再適用しない。回復runは新しいProject操作を行わず終了する。次のwakeで独立した現在条件の必要な新規要求を処理する。元要求の再送・履歴書換え・terminalの手動追記は禁止。
- 既存台帳の削除・改変・force reset疑い、private repo認証異常は停止。最新の独立checkpoint、branch保護、実Project状態と元runをownerが照合し、認可を復旧してから再開する。履歴を新しいbranchに置換して失敗を隠さない。

## 将来の狭いstanding policy（別承認、初期無効）

個別pilotの成功後、必ず本人が設定する別の有効化と、Environment secretの以下のschemaで自動化範囲を限定する。1〜100の公開可能な既登録対象をrepo/番号/種別ごとに列挙、許可event、UTC not_before・expires_atを固定（最大30日）。本人が明示した期間/対象/操作範囲内だけを逐次手動承認なしで扱う。例は合成のため実際の値を設定しない。

```json
{"version":1,"not_before":"2026-01-01T00:00:00Z","expires_at":"2026-01-05T00:00:00Z","items":[{"repository":"dj-kata/sdvx_helper","number":1,"kind":"issue","events":["working","review","verification","decision","resume","complete"]}]}
```

明示 `authorization:"standing"` の要求だけが候補。本人の優先対象変更、新規登録、削除、未解決対応の解除/置換、resolved_actionの自己申告、自由文、その他の包括許可なし。完了時の既存のowner向け案内も曖昧なら個別承認が必要。既存の別の本人対応が残っている場合は新しい要求だけで解消しない。P3の期待値と実状態検証を維持し、未知の状態なら停止。期限経過・範囲外を拒否。実行中の分散的取消を完全保証できないため停止時はstanding/共通/個別apply変数をfalseにし、workflow無効化・実行中/待機job取消、必要に応じtoken失効、private ledgerと実Projectをownerが再確認する。既存個別承認と違う許可モードへ自動fallbackしない。

P7/P9の実試験では本人が承認したテスト用項目/台帳だけを使用し、実App・直接owner metadata、同一ownerのAppが承認コメントを編集した場合のmetadata/時刻、独立Environment secretの権限分離、event/actor、Environment保護、repoのscope/isolation、private ledger実non-force CAS、run取消・API部分失敗・復旧と公開ログ非漏洩を確認する。現段階のモック試験は実Project操作成功ではない。


## 公開安全な起動診断と再確認

worker は失敗時に従来の exit 1 と中立的な失敗文を維持し、末尾に固定分類を1つだけ出力する。成功時の exit 0 とメッセージも従来どおりで、個別要求の反映成功を表すものではない。追加のAPI照会・書込・公開Artifactは行わず、既存の検証位置で分類する。

| 分類 | 本人が非公開で確認する項目 |
|---|---|
| `WORKFLOW_CONTEXT_INVALID` | mainからの新規手動実行か、run attempt=1、固定workflow/owner/repository、event payload・入力なし・受付IDの対応を確認。イベント全文や環境変数を公開しない。 |
| `CONFIGURATION_INVALID` | Environmentの名称・main制限、必須設定、数値ID・小文字40桁SHA・epoch・UTC日時（末尾Z）・任意の承認設定の形式を既存手順と照合。資格情報は空白を含まず互いに異なること。具体的な値・どのSecretが不正かは出力しない。 |
| `CREDENTIAL_SEPARATION_RECHECK` | Free modeの分離確認を完了できない。各専用資格情報の選択repo、期限、scope、隔離を本人が再確認。どのPrivate側・資格情報で失敗したか、HTTP状態やアクセス可否は公開しない。 |
| `AUTOMATIC_TOKEN_AUTHENTICATION_RECHECK` | 自動tokenの分離照会で認証エラー（401）。GitHubが付与するtokenと実行コンテキストを確認。PATへの置換は禁止。 |
| `AUTOMATIC_TOKEN_FORBIDDEN_RECHECK` | 自動tokenの分離照会で403。権限不足・レート制限等を区別できないため安全停止。403を正常、隔離成功とは扱わない。 |
| `AUTOMATIC_TOKEN_TRANSPORT_RECHECK` | 自動tokenの分離照会で通信・リクエスト生成等の失敗。障害/レート制限等を確認するが、認可は緩和しない。 |
| `AUTOMATIC_TOKEN_SCOPE_RECHECK` | 上記以外の自動tokenの分離照会が未確認。アクセス可能・その他HTTP応答を区別して公開しない。 |
| `PRIVATE_STORAGE_ACCESS_RECHECK` | 起動時のPrivate storage REST/Git取得・ローカルGit処理の失敗。本人が許可された環境で各専用資格情報、通信、固定repo/branchと検証用Git fetchを確認。 |
| `PRIVATE_STORAGE_VALIDATION_RECHECK` | 起動時のPrivate storage検証に失敗。identity、visibility、anchor、checkpoint、ref、履歴とL/W整合性、安全停止条件等を本人が非公開で確認。具体的な台帳・履歴・状態を出力しない。 |
| `PUBLIC_INGRESS_RECHECK` | mainの現在head、固定受付のrepo/Issue ID・Open状態、REST読取とページング整合性を再確認。 |
| `UNKNOWN_RECHECK` | その他の失敗、要求の処理・復旧や終了時の異常を含む。公開ログだけで個別の結果を判定せず、本人がprivateな正本を再確認。 |

分離照会での404のみを従来どおり否定確認として扱う。404だけでtokenの真正性や全権限を証明するものではなく、既存の肯定的identity/visibility確認や本人によるscope確認を必須のまま維持する。403、401、通信失敗、redirectやその他応答はすべてfail closed。自動tokenだけ大分類を分けるのは、Actions固有の認証/通信差と本人管理の資格情報を切り分けるためであり、対象Private repoやレスポンス本文・ヘッダーを示さない。[RESTのトラブルシューティング](https://docs.github.com/en/rest/using-the-rest-api/troubleshooting-the-rest-api)、[既定のActions環境変数](https://docs.github.com/en/actions/reference/workflows-and-actions/variables)、[workflow_dispatch payload](https://docs.github.com/en/webhooks/webhook-events-and-payloads#workflow_dispatch)参照。

### 要求0件の実環境再検証（独立レビュー・本人によるマージ後）

- 既存の正常な認可・隔離の設定を維持し、apply、standing、scheduleを無効のまま、個別承認・復旧許可が未設定で、固定受付IssueがOpen・要求なしであることを本人が確認する。既存台帳に未確定処理がないことは本人が非公開で確認。既存状態を初期化・削除して合わせない。
- GitHub Actionsの **Project request processing → Run workflow → main** で新規手動起動（旧runのRe-runはrun attempt制約により不可）。gate、process、最終exitと固定分類だけを確認する。未承認の実Project操作、Secretや環境ダンプ、API本文、tracebackの取得・共有を行わない。
- 失敗時はrun URLと固定診断分類のみを共有する。401/403や通信エラーを許可扱いにする変更、PROTECTEDの偽申告、権限の拡張・tokenの使い回しを行わない。正常時もこの試験は空受付の読取成功で、個別更新・実apply成功ではない。実機での再確認は別途本人が行う。
