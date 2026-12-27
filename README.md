# dev-workflow

複数プロジェクトを扱う開発者とエージェント向け。[正本](workflow/README.md)を通常のGitファイルとして固定配布し、オフラインでも読める。アプリ側の依存は増えない。

## 試験導入・更新

同期ツール追加後、Python 3.11以上とGitを用意する。導入先の作業ブランチで既存変更を保全し、管理元のルートから実行する。

```sh
python tools/sync.py --target ../sdvx_helper --dry-run
python tools/sync.py --target ../sdvx_helper
python tools/sync.py --target ../sdvx_helper --check
```

別の導入先ではパスをそのGitルートに替える。初回だけ[追記例](templates/agents-snippet.md)を固有指示に統合する。
docs/development が公開対象ならサイトから除外する。管理情報を含む全差分をレビューし導入先のPRにする。
更新・復元は各コマンドに同じ `--ref <完全SHAまたはタグ>` を付ける。既定は管理元のローカルHEADで未コミット分を含まない。
旧版の維持も可能。管理情報の source_commit と候補を `git diff OLD NEW -- VERSION workflow CHANGELOG.md` で比較する。
squash前の履歴は管理元で保持する。正式公開後はタグ v1.0.0 を手元に取得して再同期し、SHAの差も確認する。

## 保守

番号は VERSION のみで決める。初版は開発中。互換性を壊す運用・手順変更はMajor、規約・任意機能・書式追加はMinor、意味を変えない訂正はPatch。
[変更履歴](CHANGELOG.md)を更新し、開発中はプレリリース識別子を付ける。
競合時は停止し差分を別途保存する。固有補足をAGENTS.mdへ、共通改善をこのリポジトリへのPRに分離する。
管理情報と配布物を確認済みの同期時点へ戻してから再試行する。未管理の同名ファイルは所有者と移動先を決める。

## 同期の仕様と障害対応

Git 2.31以上、完全なローカル履歴を使う。旧SHAがない場合は配布に使ったブランチや保全したbundleから復元する。
指定はHEAD、ブランチ、タグ、SHA。VERSION と workflow 直下・templates 直下の通常のUTF-8 Markdownを同一コミットから読む。
改行はLFで比較し、新規書込はLF。status はプレリリースなら development、それ以外も公開を推定せず untagged とする。正式公開は別途タグとReleaseで確認する。
--dry-run は変更予定を列挙する。--check は一致0、差分1、競合・実行エラー2。競合は全モードで停止する。

信頼できるローカルGit作業ツリーを排他的に使用する。並行編集やリンクの同時差し替えには対応しない。
管理ファイルは手編集しない。旧SHAの配布物から再計算するため旧履歴が必須。
通常の書き込み失敗では逆順に復元する。強制終了や復元自体の失敗時は再実行せず、対象とルートの .workflow-* を別途保全する。
old-番号は変更予定順（名前順、管理情報は最後、0起算）の退避原本。Git差分と照合し、対象だけ同期前のバックアップから復元して --check で確認する。
無関係な変更を一括で戻さない。検証は管理元で python -m unittest discover -s tests -v を実行する。
