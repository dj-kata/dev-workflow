# 管理元での作業

開始時に[共通規約の入口](workflow/README.md)、[Issue・PR運用](workflow/issue-workflow.md)、
[Project節目判断・更新要求](workflow/project-updates.md)を明示的に読む。交代・提出時は[成果保全](workflow/handoff.md)も確認する。
正本は workflow/ のみ。適用版・refを確認し、日本語で編集して固有情報を混ぜない。
規約も開発依頼も権限そのものではない。本人が承認した範囲でのみ外部操作を行い、不足時は手動代替を報告して独立作業を続ける。
配布変更時は VERSION と CHANGELOG.md を確認し、同期実装がある場合は python -m unittest discover -s tests を実行する。
