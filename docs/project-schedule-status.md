# GitHub Projects 自動化：公開Actionsの稼働状況確認（P17 C-PR1）

本人が必要なときだけ起動する読取専用CLIです。**個別要求の処理結果やProjectへの反映は確認しません。** P9の受付要求のcatch-upとP6の整合性巡回という別々のworkflowを観測します。定期配送はbest effortであり、認可のない処理を許可する手段ではありません。

## 実行方法

承認済み版の dev-workflow のcheckoutで、Python 3.11以上を使用します。追加ライブラリ、PAT、Secret、常駐プロセス、外部scheduler・通知サービスは不要です。

WSL / Linux:

```sh
cd /path/to/dev-workflow
python3 tools/project_schedule_status.py
# 詳細なschedule統計（必要時のみ、直近7日）
python3 tools/project_schedule_status.py --days 7
# 機械処理・比較用の固定フィールド（UTC）
python3 tools/project_schedule_status.py --json
```

Windows PowerShell:

```powershell
Set-Location C:\path\to\dev-workflow
py -3.12 tools/project_schedule_status.py
py -3.12 tools/project_schedule_status.py --days 7
```

公開情報だけの確認用です。Project認証、ghログイン、P12本人用CLIの設定は不要です。通常の認証不要proxyを利用することはありますが、user/password付きproxyは採用せず、GitHubの既存token・環境変数内のtoken・資格情報ファイルを探索しません。通信に失敗しても別資格情報を要求・使用しません。

C-PR1は独立CLIだけで、P12ショートカットへの組み込み、C-PR3のcron調整、通知、外部scheduler、常駐監視は行いません。
終了コードは0=観測成功（注意表示があっても0）、1=一部観測不能・上限到達等、2=引数不正、130=中断です。いずれもProjectの処理結果を意味しません。

## 固定版の独立配置更新と切り戻し（WSL）

既存のWindowsショートカットが起動する `~/.local/lib/dev-workflow-p17/tools/project_schedule_status.py` の場所を変えず、本人が独立レビュー・承認した固定SHAの単一ファイルに更新します。Python標準ライブラリのみ（3.11以上、WSL 3.12系）。旧版へ戻すときも下記手順のSHAを既知の承認済み旧版（今回の導入元は `b08c5f4d5af749d170cf10b5f5292b52d511abad`）に替えます。レビュー未承認のDraftをそのまま導入しません。

次の例は既存の公開管理元checkoutを指定し、**40桁の承認済みコミットSHAを明示**してbashで実行します。必要に応じて先にそのcheckoutで `git fetch origin main` を行い、承認済みコミットを取得します。現在の作業ブランチは変更しません。

```bash
bash <<'BASH'
set -eu
repo="$HOME/path/to/dev-workflow"  # 自分の管理元checkoutに置換
sha='承認済み40桁のコミットSHAに置換'
dst="$HOME/.local/lib/dev-workflow-p17/tools/project_schedule_status.py"
rel=tools/project_schedule_status.py
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
test "$(git -C "$repo" rev-parse --verify "$sha^{commit}")" = "$sha"
test -f "$dst" && test ! -L "$dst"
test -O "$dst" && test -O "$(dirname "$dst")"
tmp=$(mktemp "$(dirname "$dst")/.p17-new.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
git -C "$repo" show "$sha:$rel" >"$tmp"
test "$(git hash-object "$tmp")" = "$(git -C "$repo" rev-parse "$sha:$rel")"
python3 "$tmp" --help >/dev/null  # ネットワークを使わない構文・引数確認
backup=$(mktemp "$(dirname "$dst")/.p17-before.XXXXXX")
cp --preserve=mode "$dst" "$backup"
chmod --reference="$dst" "$tmp"
mv -T -- "$tmp" "$dst"  # 同じディレクトリ内で置換
printf 'installed SHA: %s\nbackup: %s\n' "$sha" "$backup"
test "$(git hash-object "$dst")" = "$(git -C "$repo" rev-parse "$sha:$rel")"
BASH
```

旧ファイルの退避は失敗時に確認するためのもので、通常のrollbackは承認済み旧SHAで同じ操作を行います。更新前後にCLIを終了し、配置先ディレクトリは本人だけが書けることを確認してください。ショートカットを作り直す必要はありません。更新後は通常モードを起動し、必要時だけ詳細モードを実行します。観測上限等による終了コード1は実環境の設定変更・再実行を促す根拠ではありません。

## 表示の読み方

- 最終定期run生成：最新のscheduleイベント由来runの作成時刻と公開run状態、対象job（P9はprocess、P6はreconcile）の観測状態。
- 最終定期処理成功：対象jobの成功が検証できたschedule run。確認したjobのうち最新の終了時刻（同値の場合はrun作成時刻とIDで順序付け）を表示します。作成順と終了順は異なり得ます。古いrunの遅延完了は簡易表示で網羅しません。
- 最新の任意起動run、最終正常処理：同じworkflowのmainで観測したschedule以外も含む起動と、そのうち確認できた対象jobの成功。受付の走査・整合性検査が成功したことと個別要求の成功は独立です。
- queued / waiting / pending / in_progress、skipped / cancelled / failure / successを区別します。runが成功でも対象jobが失敗・SKIP・未確認なら、そのrunの対象job成功と表示しません。対象jobが明示成功していれば、run状態が別の結果でも区別して表示します。
- run ID・run_attempt・対象job名を一致確認し、rerunは元のattemptと別の観測です。現行の認可済みworkerはrun_attempt=1を要求します。このCLIは認可検証そのものではありません。
- workflowが公開API上 `active` であっても定期実行許可Variableがtrueとは断定しません。公開workflow状態として明示無効（手動無効・無活動など）と、run未観測を区別します。API取得に失敗した場合は履歴なしとは表示しません。
- API障害、対象job未確認、取得上限、取得中の履歴変化等は未確認・一部観測として表示します。詳細統計ではrunの観測件数、run状態別件数、確認できた対象job成功数・未確認数、最大観測間隔を表示します。run履歴が不完全な場合の件数は観測下限であり、最大間隔は不明とします。job確認が不足する場合も成功数は下限であり、run成功数から補完しません。
- 簡易・詳細の途中で履歴の矛盾を検出した場合（R8）、取得したrun/対象jobは観測候補として残しますが、最新性・観測間隔は確定せず不明とし、JSONでも両簡易履歴のcompleteと成功候補のexhaustiveをfalse、newer_unconfirmedをtrueにします。詳細件数は観測候補のみ、完全統計や最大観測間隔は表示しません。partial=true、終了コード1となります。
- JSTを標準とし日付・秒とUTCを併記します。JSONの時刻はUTCです。
- 観測基準時刻はrun作成時刻の固定cutoff。jobの結果はそれ以降に変化した可能性もあり、分散snapshotではありません。

### 暫定閾値（最終定期run生成からの経過）

| Workflow | 観測間隔内 | 注意 | 長い空白 | 緊急確認 |
|---|---:|---:|---:|---:|
| P9（15分予定） | 1時間未満 | 1時間以上 | 6時間以上 | 18時間以上 |
| P6（60分予定） | 3時間未満 | 3時間以上 | 12時間以上 | 24時間以上 |

「緊急確認」は観測間隔の確認を促すだけで、個別要求の失敗やcron設定異常の断定ではありません。閾値境界は以上（inclusive）です。明示無効、履歴なし、取得不完全は別状態。7日以上観測してから再評価します。

## API予算と安全性

固定公開管理repo `dj-kata/dev-workflow` のmain、次のworkflow IDのみ対象です。

- 470595085：project-requests.yml
- 470555616：project-reconcile.yml

GitHub公開RESTのGETのみ。固定workflow metadata、runs一覧、特定run/attemptのjobsを利用し、ログ・artifact・Private repo・Project APIは取得しません。任意のリポジトリ・URL・tokenを入力する引数はありません。外部redirectを拒否し、Linkのnextは固定ホスト・固定path（既知repo数値ID形式含む）・元と同じquery・次のpage番号と一致した場合だけ認め、URL自体を追跡せず固定endpointから再構築します。API生応答・任意名・エラー本文は表示しません。

| 項目 | 簡易 | 詳細 `--days N` |
|---|---|---|
| run検索期間 | 過去30日、scheduleと任意起動の各最新20件 | 簡易に追加して1〜30日のschedule |
| GET上限 | 1 workflowあたり13、合計26 | 1 workflowあたり25、合計50（うち成功探索は最大17、残り8以上を詳細履歴・job用に確保） |
| job照合 | 最新run→有望候補→未確認の新しいrun、同じrun/attemptの結果を共有 | 同じ探索、残予算で対象jobを照合 |
| 詳細runページ | 取得しない | UTC日次窓、1ページmax100、workflowごと最大12ページ（再取得も含む） |
| 時間予算 | 180秒 | 300秒 |

通常は各workflow metadata 1、schedule一覧1、任意一覧1、必要なjob 1〜2の計4〜5GET、双方8〜10GETを目安とします。対象job未確認等がある場合は上限まで増えます。R9では連続SKIP時の探索を改善しました。両履歴の最新runの対象jobを確認した後、run全体のconclusion=successを候補選択のヒントとして各履歴最大2件を交互に照会し、候補までの新しいrunの対象jobも結論に関係なく作成順で交互に確認します。同じrun ID/attemptの照会を共有します。成功・非成功・未確認は実際の対象job応答から判断し、runのSKIP・failure・cancelled等を成功なしと推定しません。成功候補を発見しても、実際に表示する最新終了候補より新しい作成時刻のrunと同じ作成秒のrunを全て確認できない場合は `newer_unconfirmed=true`（より新しいrun等が未確認）、部分観測・exit1のままです（R10）。候補が遅延完了した古いrunへ変わった場合も確認範囲を再判定し、予算内で未照会jobを確認します。20件境界と候補が同じ作成秒で一覧が不完全なら、未取得の同秒runもあり得るため最新性は未確認とします。実際に取得失敗したHTTP/通信/時刻/identity等の固定診断は、別の成功候補を選び直しても消しません。エラーが候補より古いrunのものなら新しいrunの未確認とは区別しますが、診断とpartial/exit1は保持します。最新20件の外にある成功は追加探索せず未観測とします。 `newer_unconfirmed=false` は表示候補の作成秒以降を観測できた範囲の確認であり、より古い未照会jobが遅延完了している可能性までは排除しません。 `exhaustive=true` は同じ簡易30日観測期間の一覧が完全で、全対象jobが確認済みであることを示すだけです。既存JSONキー・診断コードは維持します。

8件連続SKIPの本人報告相当では、定期・任意一覧・metadata 3GET、定期最新job 1GET、連続SKIPのjob 8GET、直前成功のjob 1GETが必要（P9計13GET）。従来の9GETでは全件証明できません。R10でも正常8連続SKIPの実行相当の合成消費は通常17GET・7日詳細25GET（P6含む）を維持。途中に成功jobがあり、古い候補が遅延完了する条件では確認を途中で打ち切らず、必要な範囲の追加照会を行います。通常探索上限は9→13（両workflow最大26GET）、詳細は成功探索9→17、詳細全体25/50GETを維持しました。通信が遅い環境でも追加の照合を試みられるよう時間予算を通常120→180秒、詳細240→300秒に変更しました。成功候補だけを取得した場合や異常結論の複数runからなる履歴で追加のjob取得を要する場合も、縮約推論で未確認を消さず停止します。個々の通信timeoutは15秒または残予算の小さい方。全体時間予算は各GET開始前・応答後に確認します（OS/ネットワークの処理による終了遅延はあり得ます）。同一呼出しで自動再試行・待機・dispatchはしません。

詳細取得で同じ簡易run ID/attemptのjob確認が増え、履歴に矛盾がない場合はcacheを用いて最新終了候補・未確認判定を再計算し、必要な照会は既存の成功探索上限内で行います。詳細統計のための観測runを簡易一覧に追加することはありません。矛盾を検出した場合はR8に従い別取得時点のrunを合成せず、簡易段階の候補を未確定表示に保全します。

詳細統計では、簡易のschedule一覧が過去30日の固定cutoff内で全件取得済み・診断なしの場合に限り、同じ観測集合を指定期間で絞り込みます。この場合はrunを再取得しないので、その後のrun追加や変更は観測しません。同じcutoffのschedule/任意一覧の共通範囲に矛盾を検出した場合は追加読取で矛盾を隠さず、取得済みの部分件数だけを表示します。追加の詳細履歴を取得した場合も両簡易一覧と双方向比較します。同一IDの属性差、完全取得した共通期間からの欠落、または不完全一覧で観測した最古runの作成秒より新しいrunの欠落を検出します。20件目と同じ作成秒で片側が不完全な場合はAPIの秒内順序を仮定せず、欠落と断定しません。詳細期間より古いrunや簡易観測範囲より古い詳細runの追加は矛盾ではありません。この比較のためのGETは追加しません。対象jobは同じrun/attemptを個別確認し、取得できなければ不完全のままです。それ以外の場合は非重複のUTC日付窓を使い、固定cutoff内でAPIが返した観測runを集計します。1000件検索上限、ページ数・呼出数・時間・応答サイズ上限、件数不一致、run ID重複/attempt変化、作成順・窓不一致、ページ移動又は不正Linkの検出時は完全統計を出しません。複数ページ窓では最初のページを再取得し変化を検知します。APIに原子的snapshotの保証はなく、一度も観測できなかった削除・追加等を完全検出する方式ではありません。高頻度の履歴で1〜30日の全jobを確認すると無認証REST枠を超え得るため、初期版は小さい予算を守り、不完全を明示します。run生成自体がなかったか、設定で無効だったか、削除・その他の観測漏れかは公開履歴から断定しません。

「CLI内API呼出上限（GitHub側レート制限とは別）」はこのCLIの予算、対して「GitHub側レート制限等で停止」は外部APIの制限応答等です。429、rate limitを示す403、Retry-Afterのあるエラー、応答残枠0では以後のGETを止め、取得済みの結果を部分表示。Retry-Afterを秒にできる場合は表示し、自動再試行はしません。通常403/404、5xx、timeout・通信失敗、不正JSON/時刻も固定診断で停止または観測不能とします。匿名RESTはIP単位の共有枠（60件/時）なので、詳細統計は繰り返し実行しないでください。別ツール・他者との共有IPで枠を使い切ったり、通信障害が発生しても処理を推測しません。

根拠：[GitHub Actions schedule](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)、[workflow runs](https://docs.github.com/en/rest/actions/workflow-runs)、[workflow jobs](https://docs.github.com/en/rest/actions/workflow-jobs)、[job条件](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-jobs-with-conditions)、[job依存関係](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-jobs)、[REST rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)。定期起動は高負荷等により遅延・欠落し得ます。生成されないscheduler自身に依存する監視は常時通知を保証できません。

## 観測が不十分な場合

1. 最新runの状態・attempt・対象jobを確認します。公開Actionsが成功しても、個別要求のreceiptとProject現在値は従来の本人読取手順で別確認します。
2. 定期許可の設定を確認する必要がある場合のみ本人のGitHub設定で確認します。CLIは設定を読み取り・変更しません。
3. 元要求が未確定なら再投稿・再承認しません。必要に応じて本人が既存の手動再スキャン経路を判断します。新規の手動wakeを使う場合でも受付済みの有効要求を確認するためのもので、古いrunのRe-runを代替としません。
4. 受付の24時間TTL・認可期限経過やglobal hold・競合は現行仕様で停止し、元要求の個別結果・最新状態・本人権限を確認後に判断します。CLIは解除、再処理、設定再有効化を行いません。

C-PR1の停止・切り戻しはCLIを利用しないだけで構いません。Project、台帳、認証、workflow、設定は変更されません。
