# P13 A1a：standing policy の本人専用ローカル管理（未適用案）

## Step19 PR-A：ローカル案と実行権限

公開対象の読取と案作成は dj-kata の dev-workflow、sdvx_helper、stream_helper_core、inf_daken_counter_obsw。
後二者は **実行未許可**。含む場合は外側stateとdraft.policyのみversion 2、既知・適用記録やworker v1には変換しない。
既存の有効なv1は読込だけで再保存しない。旧版への切戻しは[固定版更新](step19-install.md)を参照。

P21-1のメニュー17（AI候補JSON一括ローカル取込）と権限・API予算は
[候補取込手順](project-standing-candidates.md)を参照。既存URL貼付・保存確認を維持する。

関連：#60、#25。今回の CLI は **設定案の作成・読込・確認・ローカル保存のみ**。
Environment Secret への反映・削除、停止／drain／復元、本人の認可そのもの、
Project・Private L/W の参照、P9/P11/P12/P10 の変更は実装しない。
通常の公開対象確認は匿名公開 GET のみ。資格情報の発行・探索・実設定は行わない。
A1b-1 の読取専用観測、未設定認証時の固定停止、開始境界再設定UIは
[独立ガイドと設計追補](project-standing-a1b.md) を参照。
専用認証providerの実設定・guided/autoの書込みは別レビュー・本人承認後。既存の手動運用は変わらない。

## 独立配置（本人が独立レビュー後に行う）

Windows 11 / WSL Ubuntu 24.04 / /usr/bin/python3 3.12、Windows PowerShell 5.1 を想定。
Windows native Python でローカル保存する構成は非対応。
本人のみが変更できる実行環境を使用し、AIが変更可能な checkout から日常起動しない。
別WSLユーザーだけでは、同じWindows管理者から任意のWSLユーザーで実行できる場合には隔離にならない。
CLIは同一OS主体やrootを防御する署名認証ではない。

owner専用WSLの reviewed repository checkout から、末尾の「固定SHA導入・更新・rollback」の
一括手順を使う。初回は `MODE=install`、本人が独立レビュー済みの完全SHA/treeを指定する。
基本11ファイル・その固定SHAに存在する明示追加モジュールと版記録 `REVIEWED_SHA` を一緒に配置し、固定パスで起動検査する。
このPRでは実環境へのインストールは行わない。

現行 `StandingPolicy.parse` と event/allowlist/timestamp の検証を再利用するため
上記の管理元モジュールを独立配置に含める。それらの worker/ledger 実行関数には到達しない。
Python 標準ライブラリのみ。A1aはPAT、gh、専用GH_CONFIG_DIR、P12のjournal/lock、P10のreader/floorを使用しない。
A1b-1観測だけは既存P12 owner.lockとpending状態を読取・排他確認する（新規作成/変更なし）。
実credential providerの登録は未実装、初期状態では認証不明のまま0GETで停止する。
状態は owner の WSL home 内の `~/.local/state/dev-workflow-p13-plan/state.json`、
専用の `owner.lock` のみ。P13専用dirを 0700、ファイルを0600で新規作成する。
symlink、hardlink、owner/permission不一致、破損、別プロセスlockを拒否する。
ローカルファイルにpolicy案と公開数値identityを含むので、スクリーンログやGit、公開Issue等へ転記しない。
保存は同一dirの一時ファイルを同期→原子的置換→dir同期。保存応答不明の場合は停止し、
次回CLIで再読込・差分の再確認を行う。破損したファイルを自動初期化しない。

### Windowsの専用ショートカット

上記配置後に、レビュー済み `tools/project-standing-plan-shortcut.ps1` を本人の安全なローカル
ディレクトリへコピーしてから Windows PowerShell 5.1 で実行する（管理者権限不要）。
UNCパス経由で実行ポリシー／署名エラーの場合は、レビュー済みスクリプトをテキストとして
開いて確認し、本人がPowerShellへ処理を貼付する方法も可。実行ポリシーの恒久変更や
無条件バイパスは不要。本人以外に実行させない。

```powershell
# <OwnerUser> は本人専用WSLユーザー名へ置換
.\project-standing-plan-shortcut.ps1 -Distribution Ubuntu-24.04 -OwnerUser <OwnerUser>
```

Desktop に **P13 Standing policy plan.lnk** を一つ作成する。
既存リンクを上書きしない。既存P12ショートカットには触れない。
リンクは固定WSL/Python/独立配置のmenuを `--hold-on-exit` 付きで起動する。
通常のhome配置 `/home/<OwnerUser>` が前提。別homeの場合は本人がリンク引数を確認する。
対話TTYで正常・取消・停止後にEnterまで結果保持。Python/WSL起動自体の失敗や電源断までは
保持できない。直接CLI実行は保持しない。

## 操作例（値は合成、実policyを意味しない）

```
GitHub Projects 自動更新管理（A1a・ローカル案のみ）
対象: 5件 / 2リポジトリ
期限: 2027-01-05 18:00 JST（残り6日）
状態: 未保存・GitHub未反映（remote未確認）
1. 対象一覧（公開再確認）    2. 対象一括追加
3. 対象一括削除    4. 許可イベント変更
5. 有効期限変更案    6. 完了済み整理候補
7. 差分確認    8. 設定案保存
9. 既知policy明示import    10. 新規空案
11. 未保存変更破棄    12. ローカル案破棄
13. 本人適用記録表示    14. 直前失敗入力の再試行
15. 安全上の注意・ヘルプ    16. 前回観測一覧（API使用なし）
17. AI候補JSON一括取込（ローカル案のみ）
18. 本人用remote状態観測（読取のみ）
0. 終了
```

- 初回は remote 状態を確認できないため「既知policyなし」「本人適用記録なし」と表示する。
  詳細状態は15（安全上の注意）または1で確認できる。
  以前の本人保全済み v1 JSON を 9 で明示 import する場合、`IMPORT` は既知コピー、
  `APPLIED` は本人が別途確認した適用記録の申告。Secretの値をAPIで読み戻す操作ではない。
  表示される公開identityは現在の観測だけであり、過去の同一性や実際の認可は証明しない。
  既知ファイルの provenance が不明なら適用済みと申告しない。
- 未設定の新規案は10で期限プリセットまたは日時を明示選択。JST/UTCの案を確認して `SET`。開始境界は現在UTCより十分未来
  （現在秒の切捨て＋5分＋1秒）。0件のローカル空案は worker v1 policy ではない。
  全削除しても Secret 削除、停止は行わない。旧期限切れ案からの部分追加・編集は
  有効な共通期限を明示変更してから行う。全削除だけなら更新期限を作らずに空案を保存できる。
- 日常は2に正規URLを複数行貼付、空行確定、共通プリセットを明示選択。例：
  `https://github.com/dj-kata/dev-workflow/issues/1`、`https://github.com/dj-kata/sdvx_helper/pull/2`。
  同一targetの重複はまとめ、既存イベントは保持する。同じ番号でも別repoなら別対象。
  IssueとPRの同repo同番号の混同は拒否する。
- AI候補は17でJSONを一括貼付し、画面に表示された一時END文字列を本人が入力する。選択・差分確認・
  IMPORT_CANDIDATES後のfresh再取得までローカル案のみ。18は本人用の専用読取adapterで独立観測し、
  認証未設定なら0GET停止。17→18→7（差分）→8（SAVE）→0（終了）の順でもローカル案のみ保存する。
  [候補取込手順](project-standing-candidates.md)／[remote観測手順](project-standing-a1b.md)。
- 16は同一セッション内の前回の公開観測をAPI呼出しなしで表示する。追加成功直後に
  一覧を開く場合にも16を使用できる。観測時刻・経過・取得不能・期限切れを区別し、
  現在の公開情報や認可の証拠とは見なさない。1は従来どおり公開情報をfresh再取得する。
- 1でrepo別の対象/型/番号・許可event、identity一致した公開タイトルとOpen／Closed／Merged、
  公開revisionを表示する。取得不能やidentity変更は理由コードを示し、旧対象に新identityを
  自動で結び直さない。既知・適用申告・保存案間の数値identityとrepo IDの矛盾を拒否し、
  同一セッション内の削除再追加でも既に観測したIDを保持する。タイトルの制御文字は置換する。3/4で番号を複数選択、削除は `REMOVE`。
  6の整理候補は確認できたCompleted/Mergedのみ選択可能で不明は候補扱いしない。
  Not plannedや未マージClosedを完了として扱わない。これらの公開結果はProject Doneの証明ではない。
- イベントは最小 working、作業管理 working/review/verification/decision、
  作業管理＋完了、カスタム（6種のみ）。初期選択は自動実行せず最小を明示選択。
  resumeで未解決本人対応を解除することはstanding不可。completeも既存workerの
  公開状態・期待値・認可・revision・未解決対応保護をすべて満たす必要がある。
- 5の共通期限はJST/UTC併記。残日・残時間、切れ、開始待ちを表示。新対象は既定で旧期限を維持。
  内容変更、期限変更、明示rebase（同じ期限を指定）では、既存案・既知policyの開始時刻と
  安全な未来境界（現在秒の切捨て＋5分＋1秒）の最も遅い時刻を採用する。
  既存の未来開始時刻を自動的に前倒しせず、開始済みなら新しい未来境界を設定する。
  期限プリセットは24時間/3日/7日/14日/30日。起算点は実際に採用する共通開始境界で、
  選択時に開始と終了を一組として固定し、確認中の時刻進行で最大30日を微小に超過させない。
  未来開始境界が既に設定されている場合も前倒ししない。確認中に開始時刻に達したら
  案を変更せず再設定する。日時指定6はJST（例 `2027-01-05 18:00`、任意秒）、
  7は厳密UTC（例 `2027-01-05T09:00:00Z`）。従来のUTC直接入力も可。
  正確なJST/UTCの両方、期間、旧新開始・期限を確認して `SET` を明示入力する。
  Enterは取消。ローカル案へ入れる操作であり実認可を変更しない。
  **既存期限を自動延長しない。** 既知policyに対する延長案は保存時に既存対象も含む
  差分を改めて表示して `EXTEND` を明示入力する。
  期限が開始以下、または最大30日を超える場合は `WINDOW_INVALID` で保留し、期限の本人判断を促す。
  全削除のローカル空案のみ旧期限切れwindowを保全できるが、worker用policyではなく、期限切れから
  対象追加するには明示期限変更が必要。時刻同期が不正なら利用しない。開始の意図的な前倒し機能は含めない。
- 7で既知policyと案の全体差分・各target・共通境界を確認し、8で `SAVE`。変更案は保存時に
  公開identityを再照会する。取得不完全なら保留し、本人が `SAVE_UNVERIFIED` を明示したときのみ
  未確認の**ローカル案**を保全する。新しい認可や許可拡大・延長を確定する操作ではない。
  これは匿名GETの上限等で100件すべてを同時に再照会できない場合にも案を保全するため。
  開始境界が保存前に失効した場合は停止し、5で明示的に未来境界を再設定する。
  既知コピーそのものの保存は過去windowでも可。再起動後は保存した案を再読込する。
  旧版の既知policyより早い開始時刻を持つ保存案も読込・表示できるが、変更案の保存は
  `BOUNDARY_BEFORE_KNOWN` で拒否する。案を破棄するか5で明示的に再設定する。
  既に保存済みの案を自動書換え・再適用しない。
- 11で未保存変更を破棄、12で既知・最後の本人申告記録を残してローカル案だけを破棄。
  13で最後の本人申告記録を確認する。案と既知policy・本人適用記録を混同しない。
  Ctrl+C/EOF時は未保存変更を反映しない。保存済みの案は remote 未確認・未変更のまま。

### 認可境界に関する注意

v1（1〜100件、16KiB、共通 not_before/expires_at、最大30日）を変更しない。
新境界前に到着した既存の未確認要求も失効し得る。旧要求が終端確定した証拠も、
旧runがEnvironment Secretを既に取得したかも、このCLIでは取得できない。
本人が既存の正本確認と安全な停止・drainを行い、待てなければ旧要求全体失効を明示承認してから
将来のA1b手順へ進む。CLIは再送、認可期限緩和、自動renew、有効化、停止をしない。
ローカル保存データをそのまま実適用用Secretとして貼り付けない。policyはローカルstate内の
案であり、現時点では適用用エクスポートもない。

## 公開観測・API消費量・性能

固定 `api.github.com` の許可repo・公開issue/PR GETのみ、repo名/visibility/id、URL/id/number/kind、
公開revisionの照合。redirect・任意URL・query・credential・proxyの自動探索なし。
時系列の正本やPrivate情報の証明、Project登録確認ではない。各操作でrepoメタデータはrepo毎1回、
公開対象毎1回、同じbatchの重複GETなし。上限104 GET、単一GET timeout最大10秒、
観測のsoft budget120秒（OS/DNS/レスポンス読み込みの遅延で実時間超過あり）。
応答上限4MiB、redirect、認可拒否、レート制限、取得失敗は不明として扱い、retryを行わない。
接続・ヘッダ・本文途中切断（IncompleteRead、BadStatusLine、RemoteDisconnected等）、timeoutは
互換コード `PUBLIC_UNAVAILABLE` に加え、R11の固定詳細診断を表示する。
不完全JSONは既存 `JSON_INVALID` と詳細 `PUBLIC_RESPONSE` で観測未確認とする。
メニューを継続し、取得不能を完了・削除と解釈せず、未保存編集と既存適用申告を保持する。
保存直前の未確認は従来どおり明示 `SAVE_UNVERIFIED` でローカル案の保全のみ可。
応答本文・例外全文の表示や自動再送はしない。Ctrl+C/EOFは既存の中断処理に従う。
匿名GitHubの通常枠は60 requests/hour ([公式](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api))。
100件の実観測が常に成立するとは約束しない。rate limit時は操作を控え、
必要なら対象追加を分割し、未確認案のまま保全する。追加認証は要求しない。

合成GET回数（2repoの場合）：10件12回、100件102回。import・一覧再確認・追加・保存再照会は
別観測で、全対象が同じ10/100件の追加＋保存ではそれぞれ24/204 GET（失敗時は短絡）。
既存のworker、P12/P10、実設定への呼出0。合成2repo/10件・100件の時間測定も回帰報告に併記する（ネットワーク遅延を含まない）。
Windows CIでは PowerShell AST による構文検査を行う（リンク作成・WSL起動は行わない）。
匿名API実地測定・実Windowsショートカット作成は
未実施で、本人の独立レビュー後の実機操作性確認事項。

## 更新・アンインストール・旧版復旧（本人のみ）

別ウィンドウを閉じ、未保存案の処置と `status` を確認してから操作する。
state dirを移動・初期化して稼働中のlockを回避しない。既知policy・本人申告・案は
owner管理の暗号化されたバックアップへ保全する。旧実行dirはただちに削除せず、
新しくレビューした完全SHAを確認し、旧dirを別名へ退避して上記の独立配置を行う。
切戻し先で現stateを読める場合のみ実行dirを戻す。v2案は旧版非対応。
起動して `status` で案・記録が保たれることを確認する。
既存ショートカットの固定パスは同じなので変更不要。リンクに変更が必要なら本人が
名前・TargetPath・Argumentsを確認してP13リンクだけを退避し、再作成する。

アンインストールはCLIを終了し、本人がP13のショートカットと独立実行dirのみ外す。
state・適用申告記録を不用意に削除しない。不要になった保存データの削除は本人が別途判断する。
ローカル撤去も既存のremote認可を停止する操作ではない。P12/P10/Secret/Private状態は保全する。

## R11：公開情報の取得診断と一括追加の再試行

一括追加は原子操作のままです。取得済みの行を含め、全targetの確認が
揃わなければ設定案を変更しません。失敗画面には入力数・重複/既存除外数、
確認済み（未追加）・取得失敗・未照会の件数、target別の固定診断を表示します。
repository GETの失敗は代表targetの取得失敗、同repoの次のtargetや制限後の
GET省略は未照会として明示します。過去の固定コード
`PUBLIC_TARGET_RECHECK`、`PUBLIC_UNAVAILABLE`、`PUBLIC_BUDGET` 等は維持し、
新しい内訳（`PUBLIC_TIMEOUT`、`PUBLIC_INTERRUPTED`、`PUBLIC_CONNECTION`、
`PUBLIC_ACCESS_DENIED`、`PUBLIC_NOT_FOUND`、`PUBLIC_CALL_LIMIT`、
`PUBLIC_TIME_BUDGET`、repository/content identity、種別、redirect、応答形式・上限等）
で原因を区別します。404から「削除済み」と断定しません。

通常GETの応答ヘッダーだけを利用し、Limit/Remaining/Reset/Retry-Afterが
妥当な場合には残量・JST/UTC・再試行までの時間を表示します。
欠落・不正は不明。残量0はprimary枯渇、正の残量とRetry-Afterを伴う
403/429はsecondaryの可能性、証拠が不十分な429等は種類不明です。
403のみではレート制限を確定しません。本文・例外全文・秘密は表示しません。
診断用のrate_limit GETは行いません。成功応答で残量0を観測しても以降の
不要GETを抑止し、同一セッション中の妥当なReset/Retry-After前の再試行も
抑止します。時刻不明の制限時は当該batchを停止し、本人が回復を確認するまで
操作を控えてください。自動再試行・待機はありません。

メニュー14「直前失敗入力の再試行」は同一実行中に原子的な追加が
取得/identity確認で失敗した場合だけ利用できます。入力済みの正規URLと
イベントを表示し、明示 `RETRY` で現在の案・公開情報を再検証します。
再入力時にも通常の検証を通し、既存イベントを暗黙拡張しません。
失敗入力をstateに保存しないため、終了・再起動後は再入力してください。
保存時の再照合が不完全な場合も従来の明示 SAVE_UNVERIFIED による
未確認ローカル案の保全のみであり、remoteを変更しません。

## P19 PR1：表示キャッシュとAPI予算（方式A）

初回・再起動直後に以前の公開観測は引き継ぎません。16の表示専用キャッシュは
セッション内だけで管理し、期限は10分です。未取得・期限切れ・時計矛盾・取得失敗は
最新情報が確認できていないと表示します。行ごとの最終観測時刻を表示するため、
異なる取得時点の値を一つの現在snapshotと解釈しないでください。追加・再取得失敗の後に
以前の観測が残っていても、それは今回の成功を意味しません。
取得元のidentity/visibilityの矛盾も新しい成功として取り込みません。

追加、既知policy import、一覧1、整理6、変更案の保存前照合8等の認可に関係する確認は
必ず今回のfresh GETによる観測です。16の表示だけで完了・整理候補を確定したり、
残量不足により今回のGETが0件の操作を成功と扱ったりしません。
`SAVE_UNVERIFIED` は従来の未確認ローカル案保全のみであり、認可・適用の証明ではありません。

操作前に必要なGET数の見積り、今回のGET試行数・内部上限、
匿名API残量、リセット予定（UTC/JST）を表示します。通常GETの応答ヘッダーのみ使用し、
5分以内の妥当な観測を見積りに利用します。古い値・時計矛盾・残量不明は現在値とみなさず、
残量枯渇/Retry-Afterによる停止を早めません。匿名残量5件の余裕は見積り目安で、
共有枠の予約ではありません。不足時は不要なGETを抑制し、期限経過後等の再取得は
本人の明示操作によります。認証へfallbackしません。
進捗表示、固定診断のために追加GETは行いません。
R8では見積り開始時に残量・上限と最終観測からの経過秒数を併記し、確定残量ではないと明示します。
不明時には従来の `QUOTA_*` 診断に加え、未観測、5分超過、リセット予定経過、
時計変化、ヘッダー欠落・不正、resource不一致を固定文言で区別します。
スリープ等によるwall clockとmonotonicの不整合は安全側の不明扱いとし、
次の正常な必須GETで改めて観測します（server fenceは解除しません）。
通常時は制限種別・Retry-After・再試行時刻の不明表示を省略し、残量、観測時刻、
リセット予定、取得量を表示します。制限・異常時の診断は維持します。
同一セッションの見積り不足時の0GET停止、RECHECKの明示確認、保存時のfresh確認は変更しません。
UTCとJSTの両方で表示可能な時刻のみを予算情報に採用します。範囲外の時刻は固定診断・残量不明とし、
UTCで有効な停止期限は表示不能でも内部のserver fenceとして維持します。
他のヘッダーが不正でも、有効な残量0・Retry-Afterによる停止を解除しません。

合成比較（5対象、2repo、重複URL1件、P17の8連続SKIP条件）は、
追加・明示再一覧・保存の各7GET＋P17簡易17/詳細25＝63GET。
追加直後の再一覧を16にした場合だけ7GETを削減して56GET、
さらにP17詳細が簡易内容も含むため同目的の二重起動を避ければ39GETです。
後者の17GETは操作の重複回避であり通信のキャッシュ削減ではありません。
同じすべてのfresh操作の必要数63GETを変えず、GitHubの実残量によっては完遂できません。

## R12：期限と日常操作

通常の新規案は **10→プリセット3（7日間）→SET、2→複数URL貼付＋空行→イベント選択、7→8→SAVE**。
主操作は新規案作成、期限の明示確定、一括対象追加、イベント選択、差分確認、ローカル保存の6段階。
キー入力数はこれより多く、操作性は本人実機で要評価。重要な期限延長確認 `EXTEND`、
未確認案保存の `SAVE_UNVERIFIED` などは省略しない。
一覧再確認（1）は任意であり、候補を追加してから保存するだけなら独立した一覧GETは不要。
メニュー概要、差分、日時、取消、local-onlyの表示ではGETしない。
追加・保存時のfresh確認は維持する。5件2repoなら追加7GET、保存前確認7GET、通常の一括追加＋保存14GET。
明示一覧は別途7GET。残量0観測後は抑止、診断用GETは0。
メニュー17は初回全候補・選択対象の再確認・8の保存の3回の独立したfresh観測。
空案5件2repoを全選択なら7+7+7=21匿名GET。18は未設定0GET、合成専用認証で最小9 GET（最大32）。
両認証の予算は別表示し、18の観測で17/8の公開freshを代替しない。
既存開始時刻の保護、期限切れ、期限延長は長い注意を常時繰り返さず、差分・期限案確認・
安全上の注意（15）に残す。長文URL貼付は最初に説明を表示し、各行の `> ` プロンプトを省略する。
空行・CANCEL・EOF・Ctrl+Cの扱いは維持。全操作後に日本語の結果・対象件数を表示し、
エラーによる原子操作失敗は案を保持した旨を明示する。GitHub実反映とはしない。

## 固定SHA導入・更新・rollback（本人のみ、R13）

既存のP13ウィンドウをすべて閉じ、未保存変更の処置を完了する。検査・置換中は
ショートカットやCLIを新たに起動しない。管理元の公開checkoutを準備し、そのrepo内で
下記を **zshからそのままbash heredocとして実行** する。先頭6項目だけ変更する。
P19 PR1の旧版として#68の本人承認済み固定版を例にしている。実際の旧版の照合には、
以下のうち本人の導入済み・承認済みの組を使用する。NEW_SHA/NEW_TREEは
独立レビュー・本人承認により別途確認した完全40桁を指定する（短縮SHA、main、HEAD不可）。
REPOには承認済みcommitを持つローカルrepoの絶対パスを指定する（任意のcwdから実行可能）。
checkoutに未取得のcommitは先に公開repoから取得する。読み取り専用の既存checkoutでも、
一時bare repoでもよい。手順自身はbranch/checkoutを変更せず、networkや追加認証は不要。
記録単独では真正性を保証しない。

| 確認済みの候補 | コミットSHA | tree SHA |
|---|---|---|
| #68 独立レビュー版 | `43e401b8df10cf351e83e697158e74fe86ad0ff2` | `0530d3f10ade4f7bf5e18aade5c862b8e32a6750` |
| #67/#68 マージ後の統合版 | `c72eb61ee51433dfaeebf51cfba9e3b5c28d0c8f` | `723a30e17d85278de5d5b2dad4a18b5163b6ac1c` |
| P19導入版 | `3a1d7ded0de43efc0276a0382d9fcddd359ad1c0` | `000ee86b752ac861b40a51fc4f2eaaa469cd7d45` |
| #77単独レビュー版 | `f41fc14fa82dd3d35f9f9b536c4538dd5898fe02` | `f519321129bdf0fa2295700476c6510e42e30288` |
| #77マージ後main | `3ecbb0dffed30da0ae852f27177ad5bed2780a06` | `f519321129bdf0fa2295700476c6510e42e30288` |
| #76単独レビュー版 | `f0997462695514d872ae9ab495ea486f74c77e84` | `d1855c83c3e97ffdf7e60e75667c92a1ec82d7e9` |

P19 PR1ではP17と共有する予算・時刻・ヘッダー検証コードを開発時の同一生成範囲として
両CLIへ組み込み、回帰試験で一致を確認する。実行時に新たな共通helperをimportする方式より、
P13の基本11ファイル＋版ごとの明示追加モジュール・P17の単一ファイル、固定パス、既存起動引数、別版の独立配置、
旧版切り戻しを小さな変更で維持できる。既存P13の実行引数 `-E -s -B` は変えない。
インストーラ本体の標準入力コードだけは `-I -B` で起動し、cwdやPYTHONPATHを隔離する。
既存の検証済みディレクトリからのみ明示的に旧LocalStoreを読み込み、
実行時の新helper不足や版不一致を生じない構成とする。未知・欠落・改変ファイルは
従来の固定SHA照合で停止し、別の場所から読み込むfallbackはない。

- 初回：MODE=install、OLD_SHA/OLD_TREEは使用しない。
  既存配置も専用stateディレクトリも存在しない場合だけ初回処理する。
- 更新：MODE=update、OLD_*は実際の承認済み旧版、NEW_*は承認済み新版。
  旧版の版記録あり・なし両方に対応し、全配布ファイルの内容は常に照合する。
- rollback：MODE=rollback、OLD_*に現在の新版、NEW_*に戻す承認済み旧版を指定。
  置換前に保存した同一SHAのbackupを全照合し、同じ方式で新しい旧版stageを生成する。
  バージョン遡行が状態schemaと安全性の面で許容されることを本人が先に判断する。
  R13とP19 PR1間のstate schema v1は変更なし。
- 同じSHAへの再実行：現在版を全照合して正常終了する（既存の正しいmarkerが必要）。
  更新・rollback・初回とも同名backupを上書きしない。

既存の実行ディレクトリ・ファイルが本人所有、0700/0600、通常ファイル（単一リンク）で
あることを要求する。未知ファイル（`__pycache__` を含む）や内容差分、壊れたmarker、
symlink、hardlink、不正owner/permissionは停止理由であり、除外や一括chmodで回避しない。
確認用の旧SHA/archiveに対し、markerが存在する場合だけ完全SHA＋末尾LFを正確に要求する。
旧版の従来手順によりmarkerがない場合も配布ファイル全体の照合は省略しない。

```bash
bash <<'P13_INSTALL'
set -euo pipefail
umask 077
MODE=update
REPO="$HOME/path/to/reviewed/dev-workflow"
OLD_SHA=43e401b8df10cf351e83e697158e74fe86ad0ff2
OLD_TREE=0530d3f10ade4f7bf5e18aade5c862b8e32a6750
NEW_SHA=REPLACE_WITH_REVIEWED_FULL_SHA
NEW_TREE=REPLACE_WITH_REVIEWED_FULL_TREE
/usr/bin/python3 -I -B - "$MODE" "$REPO" "$OLD_SHA" "$OLD_TREE" "$NEW_SHA" "$NEW_TREE" <<'PYUPDATE' || exit $?
import io, os, re, stat, subprocess, sys, tarfile, tempfile
from pathlib import Path

mode, repo, old, oldtree, new, newtree = sys.argv[1:]
files = (
    "tools/project_standing_plan.py", "tools/project-standing-plan-shortcut.ps1",
    "tools/project_config.json", "tools/project_api.py", "tools/project_update.py",
    "tools/project_diagnostics.py", "tools/project_request_ingress.py",
    "tools/project_request_worker.py", "tools/project_request_ledger.py",
    "tools/project_request_git.py", "tools/project_request_witness.py",
)
optional_files = ("tools/project_standing_remote.py", "tools/project_standing_candidates.py")
home = Path.home()
lib = home / ".local/lib"
dest = lib / "dev-workflow-p13-plan"
state = home / ".local/state/dev-workflow-p13-plan"

def require(ok, label):
    if not ok:
        raise RuntimeError(label)

def exists(path):
    return os.path.lexists(path)

def check_dir(path, *, exact=True):
    info = path.lstat()
    bits = stat.S_IMODE(info.st_mode)
    require(stat.S_ISDIR(info.st_mode), "DIRECTORY_UNSAFE")
    if exact:
        require(info.st_uid == os.getuid() and bits == 0o700, "DIRECTORY_PERMISSIONS")
    else:
        require(info.st_uid in (0, os.getuid()) and
                (not bits & 0o022 or info.st_uid == 0 and bits & stat.S_ISVTX),
                "ANCESTOR_PERMISSIONS")

def check_file(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
            stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
            "FILE_UNSAFE_OR_PERMISSIONS")

def parents(path, *, create=False):
    require(path.is_absolute() and ".." not in path.parts, "PATH_UNSAFE")
    for part in reversed((path, *path.parents)):
        if create and not exists(part):
            part.mkdir(mode=0o700)
        check_dir(part, exact=False)

def git(*args):
    return subprocess.check_output(["git", "-C", repo, *args], stdin=subprocess.DEVNULL)

def pinned(sha, tree):
    for value in (sha, tree):
        require(re.fullmatch(r"[0-9a-f]{40}", value), "FULL_SHA_REQUIRED")
    require(git("rev-parse", "--verify", sha + "^{commit}").strip() == sha.encode(),
            "COMMIT_MISMATCH")
    require(git("rev-parse", sha + "^{tree}").strip() == tree.encode(),
            "TREE_MISMATCH")

def archive(sha):
    # Do not extract arbitrary member paths or links. Materialize only the
    # exact reviewed distribution from git archive into private stages.
    # Old approved versions do not have the A1b module; only explicitly
    # named additions are allowed for a pinned tree. No directory glob.
    present = set(git("ls-tree", "--name-only", sha, "--", *optional_files).decode("ascii").splitlines())
    require(present <= set(optional_files), "ARCHIVE_UNSAFE")
    wanted = files + tuple(name for name in optional_files if name in present)
    result = {}
    with tarfile.open(fileobj=io.BytesIO(git("archive", sha, *wanted)), mode="r:") as tar:
        for member in tar:
            if member.name == "tools" and member.isdir():
                continue
            require(member.name in wanted and member.isfile() and member.name not in result,
                    "ARCHIVE_UNSAFE")
            result[member.name] = tar.extractfile(member).read()
    require(set(result) == set(wanted), "ARCHIVE_INCOMPLETE")
    return result

def verify(path, content, sha, *, legacy=False):
    check_dir(path)
    check_dir(path / "tools")
    root_expected = {"tools", "REVIEWED_SHA"}
    entries = {entry.name for entry in path.iterdir()}
    require(entries == root_expected or legacy and entries == {"tools"}, "UNKNOWN_FILE")
    require({entry.name for entry in (path / "tools").iterdir()} ==
            {Path(name).name for name in content}, "UNKNOWN_FILE")
    for name, expected in content.items():
        f = path / name
        check_file(f)
        require(f.read_bytes() == expected, "REVIEWED_FILE_MISMATCH")
    if "REVIEWED_SHA" in entries:
        marker = path / "REVIEWED_SHA"
        check_file(marker)
        require(marker.read_bytes() == (sha + "\n").encode("ascii"), "MARKER_MISMATCH")

def stage_for(content, sha):
    stage = Path(tempfile.mkdtemp(prefix=".p13-stage.", dir=lib))
    (stage / "tools").mkdir(mode=0o700)
    for name, data in content.items():
        (stage / name).write_bytes(data)
    (stage / "REVIEWED_SHA").write_bytes((sha + "\n").encode("ascii"))
    verify(stage, content, sha)
    return stage

def sync_lib():
    fd = os.open(lib, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

require(mode in ("install", "update", "rollback", "recover"), "MODE_INVALID")
pinned(new, newtree)
newcontent = archive(new)
parents(lib, create=(mode == "install"))
if mode == "install":
    require(not exists(dest) and not exists(state), "EXISTING_INSTALL_OR_STATE")
    stage = stage_for(newcontent, new)
    os.rename(stage, dest)
    sync_lib()
    verify(dest, newcontent, new)
elif mode == "recover":
    # A missing active directory after interruption. Keep the verified backup.
    require(not exists(dest), "ACTIVE_DIRECTORY_EXISTS")
    recovery = lib / ("dev-workflow-p13-plan.previous-" + new)
    verify(recovery, newcontent, new, legacy=True)
    parents(state)
    check_dir(state)
    check_file(state / "owner.lock")
    lock_before = (state / "owner.lock").stat()
    sys.path.insert(0, str(recovery / "tools"))
    from project_standing_plan import LocalStore
    with LocalStore(state) as store:
        store.load()
        require(not exists(state / "a1b-transaction.json"), "A1B_JOURNAL_HOLD")
        store.check_lock()
        lock_after = os.fstat(store.lock)
        require((lock_before.st_dev, lock_before.st_ino) ==
                (lock_after.st_dev, lock_after.st_ino), "LOCK_CHANGED")
        require(not exists(dest), "ACTIVE_DIRECTORY_EXISTS")
        verify(recovery, newcontent, new, legacy=True)
        stage = stage_for(newcontent, new)
        store.check_lock()
        os.rename(stage, dest)
        sync_lib()
        verify(dest, newcontent, new)
else:
    pinned(old, oldtree)
    oldcontent = archive(old)
    parents(state)
    check_dir(state)
    check_file(state / "owner.lock")
    lock_before = (state / "owner.lock").stat()
    verify(dest, oldcontent, old, legacy=(old != new))
    backup = lib / ("dev-workflow-p13-plan.previous-" + old)
    if mode == "rollback" and old != new:
        verify(lib / ("dev-workflow-p13-plan.previous-" + new),
               newcontent, new, legacy=True)
    # Only import the already matched owner-controlled old executable.
    sys.path.insert(0, str(dest / "tools"))
    from project_standing_plan import LocalStore
    with LocalStore(state) as store:
        current = store.load()  # validates old state without any save
        require(not exists(state / "a1b-transaction.json"), "A1B_JOURNAL_HOLD")
        store.check_lock()
        lock_after = os.fstat(store.lock)
        require((lock_before.st_dev, lock_before.st_ino) ==
                (lock_after.st_dev, lock_after.st_ino), "LOCK_CHANGED")
        verify(dest, oldcontent, old, legacy=(old != new))
        if old != new:
            require(not exists(backup), "BACKUP_EXISTS")
            stage = stage_for(newcontent, new)
            # 交換前に移行先でも現stateを読めることを確認（v2案→旧CLIは拒否）。
            import json
            probe = subprocess.run(
                ["/usr/bin/python3", "-I", "-B", "-c",
                 "import sys; sys.path.insert(0,sys.argv[1]); "
                 "from project_standing_plan import State; State.parse(sys.stdin.read())",
                 str(stage / "tools")],
                input=json.dumps(current.payload(), ensure_ascii=False).encode("utf-8"),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            require(probe.returncode == 0, "STATE_TARGET_INCOMPATIBLE")
            require(store.load() == current, "STATE_CHANGED")
            store.check_lock()
            try:
                os.rename(dest, backup)
                sync_lib()
                os.rename(stage, dest)
                verify(dest, newcontent, new)
                sync_lib()
            except BaseException:
                # Keep both old and staged trees, never touch state.
                if exists(backup):
                    if exists(dest) and not exists(stage):
                        os.rename(dest, stage)
                    if not exists(dest):
                        os.rename(backup, dest)
                        sync_lib()
                raise
        else:
            verify(dest, newcontent, new)
# Verify again from the fixed path; no menu/save until independent status passes.
verify(dest, newcontent, new)
print("P13 VERIFIED_SHA=" + new)
PYUPDATE
usr="$HOME/.local/lib/dev-workflow-p13-plan/tools/project_standing_plan.py"
/usr/bin/python3 -E -s -B "$usr" --help || exit $?
/usr/bin/python3 -E -s -B "$usr" status || exit $?
P13_INSTALL
```

正常終了は完全SHAの表示とhelp/statusの成功を確認する。初回statusだけは専用state dirと
owner.lockを新規作成し得る。更新・rollbackはそれらを既存のまま利用し、`state.json` が
未作成なら未作成のまま。保存済み案・既知policy・本人申告済み適用記録は変更しない。
将来の取引journal名が存在する場合は更新/rollback/recoverを停止する（A1b-1は作成しない）。
P10/P12、DPAPI、reader、journal、floor、認可設定には触れない。既存Windowsショートカット
（固定パス、引数、Enter終了待ち）は変更不要。本人がmenuと従来の状態の再読込を確認する。

### 停止・中断からの復旧

SHA/tree不一致、変更・余分なファイル、権限、破損state、別プロセスlock、同名backupが
ある場合は停止。破損stateを初期化しない。stage/backupは本人による確認が済むまで保全する。
更新中の通常エラー・Ctrl+Cは置換を巻き戻す。強制終了・電源断・復旧rename自体の失敗は
自動復旧を保証しない。状態と実行ディレクトリは別なのでstateを上書きしない。
destが消えた場合も空dirやmarkerを手作りせず、すべてのP13プロセスを終了し、
上記と同じheredocで MODE=recover、NEW_* にbackupの本人承認済み完全SHA/treeを指定する
（OLD_*は使用しない）。旧版backupを配布ファイル全体・marker（従来版はなし）・権限まで全照合し、
検証済みbackupのCLIで既存LocalStore lockを取得してstateを検証する。新規stageを同一filesystemで
destにrenameし、backup自体は保全する。検証・復旧が不能なら保全したまま停止する。
destが存在する場合も版と全配布ファイルを照合し、不明な状態を正常扱いしない。
help/status失敗後は保全した旧版へ上記rollbackを行える（状態互換性の本人確認が必要）。
再度の更新で同名backupが残る場合、本人が完全照合した上で別名の保全場所へ移動する。
自動削除や上書きはしない。
