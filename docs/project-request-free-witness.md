# P11: GitHub FreeのPrivate台帳保護（設計レビュー・合成試験、実環境未有効化）

対象: #45（親 #25、P9 #38 / #40、後続 P10 #41）。[P9受付方式](project-request-ingress.md) の独立Private台帳・認可・同時実行制御を維持したまま、GitHub Free向けに異なる信頼境界を設ける。**有料プランのPrivate Rulesetと同じ保証にはならない。** 本文は設定手順案であり、実repo・Secret・権限・Project・受付コメント・運転を変更する指示ではない。実設定とpilotは本人の別途の許可後に実施する。

## 選択した構成と前提

P11では既存Private台帳 L（`dj-kata/project-request-ledger`）と別の独立Private検証台帳 W（`dj-kata/project-request-witness`）を組み合わせる。

- LはP9のanchor・全履歴・immutable record・canonical tree/blob/commit・checkpoint・replay/order fence・R6〜R8の保護を維持する。WはLの履歴の代替ではなく、検証済みLの先端の変化を独立して記録する。Wにもowner指定の空root anchor、固定Private repo ID・branch、必要に応じ独立checkpointを設定する。
- Wに許容するのは、型・epoch、順序付き操作、元run識別、Lの旧headと予定head、prepare/finalize/abortに必要な値、R6の公開comment ID由来の固定長fingerprintのみ。元の要求本文・Project実フィールド・Project内部ID・個別結果通知・秘密・自由記述は複製しない。Wの情報もPrivateとし、公開workflow出力に載せない。
- L-only方式で新規runnerが過去の正当なprefixへのrollbackを検出するのは、外部に記録した最新checkpointがなければ不可能。独立Wの照合により単独L writerの過去prefix戻しや偽appendを拒否する。
- WをPublic repoの保護branchに置く方式は採用しない。秘密鍵でコミット値を隠しても更新時刻・回数・公開申請との相関からPrivate作業を推測され得る。固定時刻のダミー更新・paddingは運用と同期処理を複雑にする。WをPrivate repoにする。
- 実ownerが独立に保管するcheckpoint/backupは補助防御。Artifact・Cache・公開コメントを永続台帳の正本にしない。両repoの管理者権限・保護Environment・実行runnerが同時に侵害された場合の完全な保護はない。

公式仕様: [GitHubプラン](https://docs.github.com/en/get-started/learning-about-github/githubs-plans)、[Rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets)、[branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)、[Rulesetのルール](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)。Freeの個人Public repoでRulesetを利用できるがFreeのPrivate repoに同じ保護を前提としない。Private repoの履歴保護は独立権限とアプリ側検証で補い、単なる保護確認フラグの省略ではない。

## モードと権限（R3）

`PROJECT_REQUEST_LEDGER_MODE`：未設定時/`ruleset` は従来モード。従来の `PROJECT_REQUEST_LEDGER_PROTECTED=true` と `PROJECT_REQUEST_LEDGER_ISOLATED=true` を維持する。`free-private-witness` は別モード。`PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED=true`、隔離確認、Wの完全な設定と検証が必要で、Private Ruleset未設定なのに `PROJECT_REQUEST_LEDGER_PROTECTED=true` と偽ってはいけない。未知のモード、矛盾する設定、欠損、不一致では停止する。既存RulesetモードとFreeモードを自動切替しない。

L/W writerは独立し、各tokenが担当するPrivate repo以外に書込権限を持たないようにする。ownerの通常運用を想定し、[fine-grained PAT](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) は各repo個別選択・期限付き・Contents read/write、Metadata readのみ。Administration、Actions、Workflows、Secrets、Projectsの権限を追加しない。Project操作用classic PAT、Public repoの `GITHUB_TOKEN`、L、Wの四資格情報を別々にする。同一文字列の拒否は補助検査であり、scope・選択repo・App除外を自動で完全証明できるわけではない。実際の権限の確認は本人が設定時に行う。Contents writeがあれば[Git ref API](https://docs.github.com/en/rest/git/refs)でrefを書き替えられるので、FreeのPrivate branchへのnon-force書込だけで別の権限保有者のforce・削除を防げるとは考えない。[repo削除](https://docs.github.com/en/rest/repos/repos#delete-a-repository)に必要なAdministration writeは付与しない。

公開管理repo `dev-workflow` のmainを別の防御境界とする。

1. FreeでもPublic repoの **Settings → Rules → Rulesets** でmainを対象にactive Ruleset、Restrict deletions、Block force pushesを設定し、信頼済みPRレビュー手順を整える。既存の通常merge commit運用を壊すRequire linear historyを必須にはしない。Actions必須チェック、管理者/bypass listを確認する。main変更は本人が信頼済みコードレビュー後に許可し、Agentへの直接main書込や保護解除権限を与えない。ひとり開発で独立reviewerを用意できない場合に機械的な自己approveを強制したり、bypassを常用したりしない。要件を満たせない場合はP9自動運用を止める。
2. `.github/workflows/project-requests.yml`、ingress、worker、台帳、P3 Project操作、復旧経路を特に信頼済みレビュー対象にする。外部Actionsはrelease tagでなく固定SHAにpinし、更新でもレビューする。未信頼コード、PR checkout、自由入力shell実行、第三者Actionへの秘密受渡し、不要な成果物出力を禁止する。
3. Public `project-requests` Environmentはmainだけに制限し、管理repo `GITHUB_TOKEN` はread-only（contents/issues/actions）を維持。workflowのmain SHA固定、資格情報の分離、既存actor/wake/revalidation、同じconcurrency groupを維持する。[Environment公式仕様](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)。公開repoのRequired reviewers/Prevent self-reviewはP9で説明した制約に従う。
4. L/WそれぞれのSettingsでActionsを無効化し、collaborator/App/Deploy key等を点検する。Dot/CodexなどAI連携Appのアクセス対象からL/Wを除外。L/Wのwriter同士・Public repo App・Project tokenの権限を独立に確認する。権限検証はレビュー後に専用合成repoで、許可されたrepoへの操作のみ成功し、他repoへの書込・Project書込・管理操作は拒否されることを確認する。実台帳で不正force/delete試験を行わない。

同じ信頼済みrunner内にはL/W/Project資格情報が揃うため、runner/コード/管理者認証の単一侵害から守れるとは主張しない。main保護と独立資格情報は別repo単独writerの事故・侵害への追加防御であり、この残存リスクの承認が運用条件。

## 追記トランザクションとR1復旧

平常時はL/Wの正当性とexact head一致を検証する。Lへ追記する新commit H1を作るが、まだL branchのrefは動かさない。Wへ旧H0→新H1のprepare（元run識別を含む）を追記し、独立readback。LがH0、Wがそのprepareの状態を再確認してのみL refをH1へnon-forceで更新し、Lのcommitとrecordを読み戻す。Wへfinalizeを追記し読み戻す。両方が一致して確定したstartedを確認し、P9の既存認可・現在状態の直前照合を通って初めてProject API操作へ進む。terminalやstale/abandonも同じ台帳保護を通る。WのfinalizeはL receiptの照合であって、それだけでProjectが成功した証拠にはならない。

L・W・Project間で原子的な分散transactionを提供するものではない。中断時は、すべての新規要求を止め、Private実状態を本人が再確認する。元runの終了はWの記述をそのまま信用せず、固定Public管理repoのActions metadataを独立GETしてworkflow・repo・main・run attempt・完了時刻を照合する。未終了、取得不能、復旧承認より後の終了などは停止。元runが本当に存在し完了したことだけではWのprepareが真正とは証明されない。

| 検証済み状態 | 復旧方針 |
|---|---|
| L=H0、W=h0 finalized、未確定startedなし | 一致。通常処理可 |
| L=H0、WのH0→H1 prepareがpending | **既定はabort**。元run終了確認と独立owner承認によりWのみにabortを追記する。Wの記録に従ってLをH1へ進めない。未実装の例外ロールフォワードを手動で補わない |
| L=H1、WがH0→H1 pending | L自身の全履歴で予定H1との完全一致・正当性が確認でき、元runが終了し、独立owner承認が成立した場合にW finalizeのみ。Projectへ再適用しない |
| L=H1、W finalized、Lにterminalなしのstarted | P9既存のglobal hold。本人が実Project状態を独立再読込し、元run終了と既存の独立abandon承認で復旧。成功receiptを捏造せず、元要求を再送しない |
| L=H1、W finalized、L terminalあり | 既存のreceipt/order fenceで確認。完了receiptに対応する要求を再適用しない |
| 計画以外のhead、欠損/偽記録、identity/epoch/anchor/checkpoint不一致 | 安全停止。保存した独立checkpoint/backup、元run、実Projectを本人が別途調査。片方を盲目的に正とせず、force・branch再初期化・偽terminal追加をしない |

復旧承認は公開コメントやW単独の証拠ではなく、保護Environmentの本人専用Secretに独立した期限付き許可を置く。epoch、対象W pending head、Lの現在head・予定commit、操作、元run等をexact bindし、別実行で検証する。W head/epochが変化した古い承認は無効。手動workflow_dispatchの復旧専用runでのみ許可し、元run IDと復旧run IDが異なることを確認する。復旧runは新規要求を一切処理しない。同じrunで復旧失敗を隠して通常処理を再開しない。R1回復経路ではprepareだけからLやProjectを前に進めない。将来例外的ロールフォワードが必要なら、予定commitの真正性をWとは別に独立検証し、ownerがexact epoch/L/W head/予定commit/operation/expiryを認可し、replay fenceを確認する別レビューが前提。今回の実装はこの例外を許可しない。



回復Secretの合成schema例（実値の例ではない。元run終了より厳密に後の `not_before` と、最大1日後までの `expires_at` を本人が設定する）:

```json
{"version":1,"epoch":"00000000000000000000000000000001","witness_head":"1111111111111111111111111111111111111111","ledger_head":"2222222222222222222222222222222222222222","planned_commit":"3333333333333333333333333333333333333333","operation":"started","origin_run_id":123,"action":"abort","not_before":"2026-01-01T00:00:00Z","expires_at":"2026-01-01T01:00:00Z"}
```

許可operationは `started|previewed|succeeded|failed|abandoned|stale`、actionは `abort|finalize` のみ。epochは32桁、各head/commitは40桁の小文字16進数。元runとの対応、現在の実時刻、L/Wのexact状態が合わなければ拒否。L未更新の場合はabortのみ、Lが予定commitに到達した場合は検証済みfinalizeのみ。元run終了の確認は復旧承認のnot_beforeより厳密に前であることを求める。本人は実行後に一回限りの復旧Secretを除去する。W-only rollbackで同じpendingが蘇る場合も、abort操作自体はWだけを更新しL/Projectへの再実行権限を持たない。R6の中止fenceが失われる別リスクと復旧後手順は下記を参照。

## 容量と失敗時の境界（R2）

Lの上限は既存通り空anchorを除く10,000 commit。Wも独立の有限上限がある。Lへ通常の1 record追記にはW prepare+finalizeの2 commitを要する。正常な新規要求の容量は、Lのstarted+terminalの2 commit、Wの4 commitだけで足りるように見える。しかしterminal prepare中断後にL未更新としてabortし、既存startedのabandonを行うケースには、Wのstarted2+terminal prepare1+abort1+abandon2=6 commitが必要。

したがって新規claim前にL2/W6の容量を要求し、stale receiptはL1/W2を要求する。正常terminal（previewed/succeeded/failed）のprepareはW4（正常完了2に加え、中断時abort後のabandon2分を含む）、abandonとstaleはW2を要求する。回復中にも記録を追加するため、容量を状態別に判定し、残reserveを他の新規要求に使わない。pendingのfinalize/abortには次の状態を安全に残すための容量が必要。繰り返す中断・abort・再復旧失敗に対して有限のreserveで無限回復を保証できない。旧headとW pending/orphanの確定読取を保ったまま、容量不足で新たなappend/Project書込みを停止する。残容量が足りないときに片方だけの履歴伸長・回復済み扱い・上限超過をしない。

詳細な境界はコード/回帰試験を正とする。ownerはL/W双方の空き容量をPrivate環境で定期確認し、L2/W6を切る前に新規applyを止める。容量切迫時は新規受付を無効化し、十分なreserveがある間に既存pending/orphanをレビュー・回復する。上限到達・繰返し回復による不足では、自動rotationや履歴切詰めで回避せず、独立checkpointと旧台帳を保全し、全receipt/order fence/未確定状態を維持できるowner承認の世代移行設計を別途レビューする。

## 保証・残存リスク

- Lだけの正当な旧commitへのrollback、偽append、ref削除、同名repo再作成は独立W/固定identity検査により停止する。Wだけの不一致も停止する。各repoのnon-force writeと読み戻しで競合を検出するが、一方向のGitHub ref APIは別repo間のCAS transactionではない。
- W-onlyでprepare→abortを記録しLが変わらない場合、その正当な過去W prefixへのrollbackや構造上正しい偽W-only recordを常に識別できるわけではない。未変更Lの既存receipt/order fenceは残るが、R6のW-only中止fenceまで巻戻ると、元の有効な承認が残っている場合にfresh runnerが旧要求を認識し得る。Wの改変自体の完全検出を保証しない。本人による独立checkpointと承認取消を併用する。
- 両writer、両repoを操作できるowner、同一runnerが侵害されると、L/W間で整合する過去prefixへのrollbackをstateless runnerだけで識別できない。独立保管checkpointより後の両履歴の共謀巻戻しも対象外。現在のref観測間に一時的に削除・再作成し同一SHAへ戻った事象を常時観測できない。
- tokenが一つ漏れるだけでも担当Private repoの内容閲覧・履歴破壊によるDoSは起こり得る。別repoへの横展開を防ぐ権限構成が必要。Public側へW/L SHA・実repo ID・epoch・operation・回復件数等を出さず、固定一般エラー文のみとする。
- 管理者による許可された操作と事故や侵害の完全な自動判別は不可能。ownerが状態を見て停止・資格情報失効・独立記録照合・復旧を決定する。Private Rulesetで強制push/削除自体を禁止できる方式とは保証が異なる。

## 本人の設定案（独立レビュー・別の実施許可後のみ）

先にP9を無効のままにし、現存Lを勝手に作り直さない。ownerの信頼済み端末でLのID/owner/full_name/Private/branch/rootと最新headを検証、独立checkpoint/backupを保管する。今回のW初期anchorとの対応は既存Lが未有効化で空rootのままの場合に限る。既に非空のRulesetモード台帳を移行する機能は今回の対象外。既存receiptとWの初期状態の対応を別設計・レビューするまで開始せず、根拠なく既存Lの記録を無視しない。

新しいWは本人がPrivate・自動初期化なしで作成し、固定branch `project-request-witness` の空root commitをownerが作成する。WとLを別々にrepo ID固定・anchor固定し、epochを本人が設定する。Wのcheckpointも信頼済みPrivateまたはoffline環境で保管・更新する。上記R3のmain保護・Environment・Private Actions無効化・App除外を先に点検した後、担当repo個別のwriterを生成する。

`project-requests` Environmentに次の設定を用意する（秘密値を公開Issue、公開PR、公開ログやAIへの指示に載せない）。既存L/Project/独立承認SecretはP9のまま。

| Environment Secret | 用途 |
|---|---|
| `PROJECT_REQUEST_WITNESS_TOKEN` | W限定fine-grained PAT |
| `PROJECT_REQUEST_WITNESS_REPOSITORY_ID` | Wの固定数値repo ID |
| `PROJECT_REQUEST_WITNESS_ANCHOR` | Wの固定空root commit SHA |
| `PROJECT_REQUEST_WITNESS_CHECKPOINT` | Wの独立保管checkpoint、必要に応じたpin |
| `PROJECT_REQUEST_WITNESS_EPOCH` | L/Wの運用世代の固定識別子（小文字16進32桁） |
| `PROJECT_REQUEST_WITNESS_RECOVERY` | 独立ownerの短期exact復旧承認。平常時は未設定 |

既存 `PROJECT_REQUEST_LEDGER_ISOLATED` はL/W/Project/Public/AIの権限分離確認後だけtrue。`PROJECT_REQUEST_LEDGER_MODE=free-private-witness` と `PROJECT_REQUEST_LEDGER_FREE_RISK_ACCEPTED=true` を本人が選択・保証差を了承した後に設定する。`PROJECT_REQUEST_LEDGER_PROTECTED` をVirtual Rulesetとして捏造せず、Freeではtrueにしない。既存P9のENV_READY/APPROVAL_READY/有効化、NOT_BEFORE、apply、個別承認、standing policyの要件を全部維持し、P9は別途のpilot許可まで無効。

本人が同意すべき点は、Private repo・PATがもう一つ必要、期限更新、独立checkpoint/backup、同一runner/owner/両writer侵害時・W-only abort監査欠落の残存リスク、容量制限と復旧時の停止。月額課金・外部有料サービスやPrivate Actions runnerには依存しない（[Actions課金仕様](https://docs.github.com/en/actions/concepts/billing-and-usage)）。実環境でcredential scope、Appアクセス、Ruleset、Environment、GitHub APIの競合・終了判定・非漏洩を確認するまでは設計と合成試験のみ。

## 独立レビューと運用前チェック

- mode既定・未知・矛盾・欠損、旧Rulesetガード不変、L/W ID/owner/Private/anchor/epoch/checkpoint、履歴canonical検証、個別token分離。
- L/W単独巻戻し・改変・枝削除・同名再作成・二重execute、R6旧要求、R7 fresh runner検証、R8 L容量、P9個別承認・standing/expiry・orphan holdを回帰。
- prepare/advance/finalizeの各中断点、元run終了拒否、fake W-only prepare、承認不一致・期限・replay、回復中断と再承認、復旧runでProject API未初期化・新規要求なし。
- L/W件数0/10/100/500/1000、idle/新規/unknown、公開受付APIとPrivate別、Git一時storage・timeout・全履歴検証を区別して評価。合成試験のAPI呼出し回数を実GitHub測定値と混同しない。
- 容量境界L/W、dangling objectとref更新の差、競合、通常完了/terminal中断→abort→abandon、反復中断と不足時の停止。履歴不足を検証不能に変えない。
- Ubuntu/Windows CI、公開出力の秘密値・Private識別子・件数・具体的な理由の非漏洩。実repo権限、実GitHub Private repo fetch/write、実Project、実Secret/受付/PATの検証は未実施。

### 実装の権限分離チェック

Free modeのworkerは平常処理・復旧の前に、L writer→W、W writer→L、PublicのActions token→L/W、Project token→L/Wの固定GitHub REST GET（計6回）を行い、非公開repoのアクセス不能を示す404以外では停止する。403やAPI通信エラーも合格扱いしない。起動段階の公開安全な診断と本人用の確認手順は[P9起動診断](project-request-ingress.md#公開安全な起動診断と再確認)を参照する。各自のrepoについては固定ID・名前・Private visibilityを肯定検証する。ただしGET試験だけでfine-grained PATの管理権限や「Public repoへの書込権限がない」ことまでは証明できないので、前記本人設定によるscope・App・workflow・Rulesets確認を必須とする。独立PATを同じ個人ownerに発行した場合でもAPI rate budgetが独立するとは仮定しない。

復旧時、本人はPrivate Wの固定branchにある最後のprepareレコードからepoch、予定commit・操作・元runを読み、L/W双方の現在headと独立保管checkpointを照合する。Publicの元Actions runを別に確認し、承認のnot_beforeより前に終了済みであることを確認してから短期復旧Secretを作成する。Lが旧headならabort、予定headならfinalizeのみ。head/epoch/operationが不明なら何も進めず保留する。Public logやAIチャットへ値を転記しない。

なおL単独の巻戻しがW pending中に旧headへ戻る場合、W/ownerの承認確認後にabort可能な状態として扱うことがある。新規startedのW finalize前なのでProjectへの実行権限は生じていない。terminalのpendingから旧headへ戻る場合は既存startedが残り、global hold・別のabandon手続きが必要。通常のProject処理ではclaim確定後、既存P9の再認可後・Project接続前、およびprivate item revision確認後・executor直前にL/Wを再照合する。最後の読み取り以降の外部操作まで原子的に防ぐものではない。

### 合成性能評価（R7継承）

`PYTHONPATH=. python tests/bench_project_request_witness.py` はL/W別々の実Git一時領域と合成REST応答を利用し、処理済み要求0・10・100・500・1000件で測る。idle/既存orphanはL 6回・W 6回、通常新規1件のclaim→直前再照合2回→terminalはL 70回・W 102回で履歴件数に依存しない。scope否定GET 6回/実行は別計上（テストによる回数確認）。idle/orphanのfetchは2回、新規1件は8回。Public受付・Project APIの呼出しはこのベンチマークの対象外。既存ruleset modeのベンチマークは変更しない。

15分のidle巡回でL/W+scope合計約72 REST/時、毎回新規1件なら約712 REST/時の見積り。コメント集中時・未処理fresh最大3件なら単純上限534 REST/実行（公開受付・Project API・失敗処理は別で、Git fetchも別）。既存R7の履歴件数に対し線形REST消費しない特性は維持するが、Free方式は二重証跡と再照合の分だけ定数コストが増える。Git転送・ローカル検証時間は履歴件数とともに増加する。合成値は実GitHubの通信遅延・quota保証ではない。低頻度pilotを維持し、rate limit、queue、timeout等の失敗は正常反映扱いせず、既存catch-upまたはownerの復旧へ回す。


### 追加レビュー R4〜R6

**R4（承認期限）**：個別/standingとも、claim後のL/W最終照合・private item revision確認の後、executor直前に現在時刻を再確認する。信頼済みworkerからP3へ内部callbackを渡し、P3の各add/field writeの直前、APIのread/checkが完了した時点で再確認する。CLI・受付JSONからcallbackを指定することはできない。これ以降はローカルのmutation引数組立て・HTTP送信だけであり、読取retry・先行GETはない。ただしネットワーク遅延・サーバ側処理時刻まで原子的に制限するものではない。初回送信前の期限切れはProject書込0・failed、既に送信した更新があれば次の期限切れによりpartial/unknown・started holdを継続。全mutationが期限内に送信され、最後の応答・照合のみ遅れた場合は既存の正確なreadbackで結果を確定する。送信済みを巻き戻さない。mutation数0のpreview/unchangedは最終観測後にも期限を確認し、期限切れの観測を成功receiptにしない。

**R5（復旧期限）**：通常の承認判定に加えて、Wのtree/commit object作成およびrepository identityのGET後、ref PATCHの実HTTP送信直前にも独立L/Wのexact head、固定main、承認期限を確認。送信前に条件が崩れればref不変・未参照objectだけが残り得る。既に送信したPATCHの応答が期限を越えて遅れた場合は既存のexact readbackで確定し、応答不明なら再試行しない。refのnon-force、同一runでの新規要求禁止、復旧でLを送信しない条件は従来どおり。

**R6（abort後の再処理）**：W schema 2には公開受付comment IDをdomain-separated SHA-256で表した固定長fingerprintを追加。元ID、body、digest、Projectの情報はWに複製しない。公開IDは推測可能でありfingerprintは匿名化や秘匿を保証しない。これは拒否専用の記録であり、Lへのreceipt追加・承認・Project操作の根拠にしない。Wのprepareとabort/finalizeのfingerprintを一致確認し、Lが実際に更新済みならLのrecord IDとも突き合わせる。

startedまたはstaleのprepareをabortした場合、同じcomment IDをfresh runner、定期巡回、個別/standingのいずれでも再claimしない。本文編集・再承認でもIDが同じなら拒否。Lに成功/失敗receiptを捏造しない。W-onlyの偽記録は拒否を招き得るがL/Projectを前進させない。terminal/abandonのabortは既存startedのholdとowner復旧経路を維持する。旧schema 1は未配備だったため移行なし・拒否。合成旧台帳があれば保管し、既存履歴の削除/再初期化で無理に有効化しない。

再開時の具体的手順：本人はP9を停止したまま、W abort後のexact L/W head対を独立checkpointとして保管・pinする。中止した旧受付について個別承認をEnvironmentから除去し、standing対象なら旧受付commentを削除（またはstandingを無効化し、古い要求を対象から外すnot_beforeへ進める）して、同じ要求を再送できないことを確認する。W-only rollbackで中止fenceが消えるリスクに対してこの独立措置が必要。旧受付がまだ候補の間はscanは正常反映扱いにならないが、他の正当な要求まで不必要にブロックしない。再処理を改めて希望する場合は実状態を再確認し、新しいcomment IDで新しい期限付き承認を取得する。実運用の設定・承認更新は今回のPRの作業対象外。
