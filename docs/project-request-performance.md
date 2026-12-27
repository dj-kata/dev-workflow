# P9 R7 REST負荷・局所Git履歴検証の比較

最初の#40 HEAD `d58888e` のfresh runnerで、完了済み160要求（320 ledger record＋root）をスキャンすると、ledger操作644、各操作のrepo identity読取を含めREST **1288回**。15分間隔の巡回だけで5152回/時になり得た。さらに既処理候補ごとの公開コメント再列挙が別途発生した。

R7はauthoritativeなprivate ledgerの完全検証を維持しつつ、read-onlyの固定Git fetch＋一時bare repositoryの全履歴/全世代tree/record hashローカル検証へ置換する。同じrunで変更headがない場合だけ、既に検証済みの不変SHAに対する新fetchを省略する。更新後は同じ一時bare repositoryへのnon-force fetchで読み戻す。RESTのrepo identity・head、append・CASは従来どおり。cross-run cacheやArtifact、未検証snapshotを使用しない。

以下はすべて合成固定入力・実ローカルGit fixture/REST adapter計測で、ネットワーク・実Project・実ledgerへの呼出しはゼロ。実GitHub APIレート、回線転送、本番runnerのwall timeを測定した値ではない。

## Private ledger REST calls

nは確定済み要求件数。新規1件はclaim＋正常terminal、unknownは未確定startedを追加した状態でhold確認する。旧HEADのREST adapter実測→R7 schema2統合後の実測。

| n | 旧：idle / 新規1 / unknown | R7：idle / 新規1 / unknown |
|---:|---:|---:|
| 0 | 8 / 44 / 16 | 4 / 28 / 6 |
| 10 | 88 / 124 / 96 | 4 / 28 / 6 |
| 100 | 808 / 844 / 816 | 4 / 28 / 6 |
| 160 | 1288 / 1324 / 1296 | 4 / 28 / 6 |
| 500 | 4008 / 4044 / 4016 | 4 / 28 / 6 |
| 1000 | 8008 / 8044 / 8016 | 4 / 28 / 6 |

R7は上記とは別にそれぞれ1/3/1回のGit fetch（実ネットワークcall/RESTではない）。同一runでbare repoを再利用するため2回目以降は既存objectとの差分をfetchできる。以下はfixtureでの新規格納ファイル総量（wire bytesではない）、数値はその一実行の測定例。

| n | idle bytes | 新規1 bytes | unknown bytes | idle / 新規1 / unknown wall ms |
|---:|---:|---:|---:|---:|
| 0 | 1470 | 5003 | 2063 | 42 / 204 / 88 |
| 10 | 11293 | 15490 | 12045 | 51 / 179 / 122 |
| 100 | 104195 | 112651 | 105252 | 90 / 299 / 87 |
| 160 | 172868 | 184169 | 173526 | 140 / 377 / 141 |
| 500 | 611917 | 639490 | 612798 | 424 / 839 / 406 |
| 1000 | 1463137 | 1514912 | 1463772 | 1061 / 1867 / 899 |

1000件の新規1は既定のfresh idleに対し約51,775 bytes増、local fetch時間合計は580/618/426 ms。ローカルGitの全世代検証は履歴増に伴うCPU/ディスクコストを持つ。Git fetch45秒/64MiB、履歴最大10000 commit、応答/record上限を維持。実運用の増加速度・wire転送・Gitホスティング固有制限は未測定であり、無制限スケールを保証しない。

## 公開受付REST calls

通常の実IngressClientのREST GETをmock応答で全件計測した。n個の歴史receiptに対応する要求コメントをすべて期限内に置く。個別認可は実policy上限100なので、n>100でも最新100件だけ独立許可を有効にする（各要求と承認の2コメント）。standingはn件すべて同一許可targetの有効要求（1コメント/件）。旧HEADはreceipt済み候補も全コメント再列挙した。R7はverified terminal ID/digest/target/order/modeを先に照合してreplayだけ省略、未知の新規は直前の全ページ＋直接GET検証を維持する。個別とstandingを併用する場合は初回2スキャン。以下は個別policyのみ・standing明示ありの比較で、実fixture測定値。

| n | 個別 旧 idle→R7 idle / 新規1 / unknown | standing 旧 idle→R7 idle / 新規1 / unknown |
|---:|---:|---:|
| 0 | 6→6 / 22 / 6 | 11→11 / 25 / 6 |
| 10 | 86→6 / 22 / 6 | 81→11 / 25 / 6 |
| 100 | 1008→8 / 28 / 8 | 813→13 / 29 / 7 |
| 500 | 1816→16 / 52 / 16 | 6021→21 / 45 / 11 |
| 1000 | 2826→26 / 82 / 26 | 17031→31 / 65 / 16 |

歴史1000件のスキャンwall time（local mock、一実行）：個別15.51s→0.342s、standing150.16s→0.582s。全idle/unknownのProject API factoryは0回、新規1の場合のみ1回。新規の私有item revision preflight／P3 GraphQL callsは別のProject tokenと別試験であり、このREST数に含まない。GitHub本番の応答遅延・rate headerは未計測。

## 15分巡回の負荷見積りと残る制約

[公式REST API rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) の通常GitHub Actions GITHUB_TOKENはrepo単位1000 requests/h。個人PATは通常5000 requests/hのユーザー認証枠で、同じユーザーの他PAT/App等の利用と合算され得る。GraphQLは別のresource/point枠、secondary limits（並列、個別endpoint、内容生成等）もあり、実際のrate headerを超えない保証はしない。

1000件時に1時間4wakeと仮定した合成例：

| 状態 | 公開read token 個別 / standing REST/h | ledger token REST/h | Git fetch/h |
|---|---:|---:|---:|
| idle | 104 / 124 | 16 | 4 |
| 毎wake新規1 | 328 / 260 | 112 | 12 |
| unknown hold | 104 / 64 | 24 | 4 |
| 毎wake新規3（上限、近似） | 776 / 532 | 304 | 28 |

新規K件のprivate ledgerはおおむね4＋24K REST、1＋2K Git fetch。無制限の新規一括処理なら100件2404 REST/run、1000件24004 REST/run。R7で**最大3 fresh attempts/wake**に固定し、既確定replayは消費せず、未知の後続要求は未claimのまま次のcatch-upへ残す。失敗した前提検査もfresh attemptに数える。順番を変えず、有効期限24hを超えるbacklogはownerが新しい要求を判断する。manual/event wake、他workflow/token使用、コメントが1000件より増える場合は見積りを超過し得る。403/429・timeout等を無条件再試行せず、既にclaim後の結果不明は従来どおりorphan hold。実運用確認でrate/時間/履歴增长を別途測定し、必要なら別PRでスケール設計を行う。

再測定（repo root、ローカル合成のみ）：`PYTHONPATH=. python tests/bench_project_request_ledger.py`、`PYTHONPATH=. python tests/bench_project_request_ingress.py historical new unknown`。旧測定は後者の同じ合成fixtureを旧#40 checkoutで実行し、ledger旧式は旧REST Git-data経路を同じ件数の合成adapterで計測した。実token入力・実branch接続は不要かつ禁止。
