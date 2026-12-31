"""Private, advisory P12 records. No authorization or transition uses them."""
from datetime import timedelta, timezone
import json
import os
import tempfile

JST = timezone(timedelta(hours=9))
# Only enumerated codes and fixed Japanese text may escape the CLI boundary.
DESCRIPTIONS = {
    "B1_BUDGET_HOLD": "新対象のAPI残量不足・不明または時計変化。保留を確認し、再投稿しないでください。",
    "B1_CONTROL_RECHECK": "対象別世代・制御履歴・停止条件を照合できません。本人が再確認してください。",
    "SECRET_SET_UNCERTAIN": "個別grantの設定結果が不明です。再設定しないでください。",
    "SECRET_METADATA_CHANGED": "Secretメタデータが想定と一致しません。",
    "SECRET_METADATA_INVALID": "Secretメタデータの形式を確認できません。",
    "SECRET_WRITE_UNVERIFIED": "Secret設定後のメタデータを確認できません。",
    "APPROVAL_POST_UNCERTAIN_RESPONSE": "承認POSTの応答が不明です。投稿済みの可能性があります。",
    "APPROVAL_POST_UNCERTAIN_NOT_VISIBLE": "投稿コメントの反映を上限内に確認できません。",
    "APPROVAL_POST_UNCERTAIN_LIST_CHANGED": "コメント一覧の整合を確認できません。",
    "APPROVAL_POST_UNCERTAIN_READBACK": "投稿コメントの再取得に失敗しました。",
    "APPROVAL_POST_UNCERTAIN_CONFLICT": "承認のID・digest・本文の一致を確認できません。",
    "APPROVAL_POST_UNCERTAIN_METADATA": "承認の本人・App・編集有無等の条件が一致しません。",
    "APPROVAL_POST_UNCERTAIN_DUPLICATE": "同一本文の承認が複数あります。",
    "APPROVAL_POST_UNCERTAIN_TIMESTAMP": "投稿時刻と現在時刻の条件が一致しません。",
    "APPROVAL_POST_UNCERTAIN_WINDOW": "投稿日時が個別grantの認可期間外です。",
    "APPROVAL_POST_UNCERTAIN_EXPIRED": "投稿確認中に個別grant/要求期限を過ぎました。",
    "APPROVAL_POST_UNCERTAIN_TIMEOUT": "投稿確認の有限待機時間を超えました。",
    "APPROVAL_POST_UNCERTAIN_RATE_LIMIT": "投稿確認またはPOSTでAPI利用制限を検出しました。結果は不明です。",
    "APPROVAL_POST_UNCERTAIN_EVIDENCE": "POST応答のローカル照合用記録を保全できません。",
    "APPROVAL_WINDOW_INVALID": "個別grantの発行可能時間を確認できません。",
    "APPROVAL_EXPIRED_BEFORE_GRANT": "grant設定前に期限条件を満たさなくなりました。",
    "APPROVAL_EXPIRED_BEFORE_POST": "承認POST前にgrant期限を過ぎました。",
    "WORKFLOW_ACTIVE_RECHECK": "実行中・待機中のworkflowがあります。",
    "RUN_STATUS_UNVERIFIED": "workflow実行状態を確認できません。",
    "API_RATE_LIMIT": "API利用制限を検出したため停止しました。",
    "API_NOT_FOUND": "対象のAPI応答を確認できません（404）。",
    "API_PERMISSION": "API権限の条件を確認できません。",
    "API_TRANSIENT": "API通信に失敗しました。",
    "GH_FAILED_OR_UNCERTAIN": "GitHub APIの結果が不明です。",
    "GH_RESPONSE_TOO_LARGE": "GitHub API応答が上限を超えました。",
    "GH_ENDPOINT_NOT_ALLOWED": "許可外のAPI経路を拒否しました。",
    "OWNER_AUTH_REQUIRED": "本人専用認証を確認できません。",
    "OWNER_AUTH_CONTEXT_REQUIRED": "本人専用の認証環境を確認してください。",
    "OWNER_CLI_BUSY": "別の本人CLIが動作中です。",
    "OWNER_DIRECTORY_NOT_PRIVATE": "本人専用ディレクトリの保護条件が不一致です。",
    "REVIEWED_OWNER_INSTALL_REQUIRED": "レビュー済み独立配置から起動してください。",
    "USE_OWNER_WSL": "本人専用WSL/Linuxから起動してください。",
    "INTERACTIVE_OWNER_REQUIRED": "本人の対話端末から起動してください。",
    "GH_REQUIRED": "固定パスのghを確認できません。",
    "INITIALIZATION_REQUIRED": "本人による初期確認が必要です。",
    "STATE_ALREADY_EXISTS": "既存journalは初期化できません。",
    "STATE_INVALID": "journalを検証できません。削除・初期化しないでください。",
    "STATE_NOT_PRIVATE": "ローカル記録の保護条件を確認できません。",
    "STATE_NOT_LOCKED": "ローカル排他条件を確認できません。",
    "PENDING_GRANT_BLOCKS_APPROVAL": "以前のgrantが保留中です。新規承認を停止します。",
    "TERMINAL_PATH_UNVERIFIED": "TERMINAL解除の既存条件を満たしません。",
    "OLD_GRANT_MAY_STILL_BE_ACTIVE": "以前のgrantが有効な可能性があります。",
    "NO_PENDING_GRANT": "解除対象の保留はありません。",
    "RECOVERY_CONFIGURATION_PRESENT": "既存復旧設定を確認してください。",
    "REQUEST_CHANGED_OR_CONFLICT": "候補が変化または競合しました。",
    "REQUEST_CONTEXT_CHANGED": "受付設定・main等の条件が変化しました。",
    "DISPOSITION_STATE_CHANGED": "本人処置の確認途中に状態が変化しました。",
    "P10_RESOLUTION_RECHECK": "個別結果の再確認が一致しません。保留を維持します。",
    "P10_RESULT_READER_NOT_CONFIGURED": "本人専用結果確認の設定がありません。",
    "UNKNOWN_RECHECK": "原因を確定できません。ローカル保留と本人の実状態を確認してください。",
}
# Still fixed, but a more specific safe explanation is not available.
for _code in (
    "AMBIGUOUS_OWNER_APPROVAL", "COMMENTS_CHANGED", "COMMENTS_INVALID", "COMMENTS_LIMIT",
    "CONFIG_DISABLED", "CONFIG_INVALID", "ENVIRONMENT_VARIABLE_OVERRIDE",
    "INITIALIZATION_STATE_CHANGED", "INTAKE_CHANGED", "INTAKE_MISMATCH",
    "INVALID_OR_UNVERIFIED", "INVALID_TIME", "JOURNAL_LIMIT", "MAIN_UNVERIFIED",
    "PAGINATION_CHANGED", "PAGINATION_INVALID", "PAGINATION_LIMIT", "REPO_MISMATCH",
    "TARGET_MISMATCH",
):
    DESCRIPTIONS[_code] = "入力・公開情報・設定等の既存安全条件を満たしません。本人が確認してください。"

PHASES = {
    "local": "ローカル状態・読取確認",
    "before_secret": "Secret設定前",
    "secret_setting": "Secret設定・確認中",
    "after_secret": "Secret設定後・POST前",
    "post": "承認POST・読取確認中",
}


def fixed_code(value):
    return value if type(value) is str and value in DESCRIPTIONS else "UNKNOWN_RECHECK"


def describe(value):
    code = fixed_code(value)
    return code + "：" + DESCRIPTIONS[code]


def time_pair(dt):
    return (dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") + " / "
            + dt.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST"))


def write_record(store, name, row):
    """Private atomic sidecar, never the authoritative journal. Lock required."""
    if not store.locked:
        raise ValueError("LOCK_REQUIRED")
    path = store.directory / name
    if path.exists() or path.is_symlink():
        store._private(path)
    fd, temp = tempfile.mkstemp(dir=store.directory, prefix=".p12-record-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(row, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name != "nt":
            dfd = os.open(store.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_record(store, name):
    if not store.locked:
        raise ValueError("LOCK_REQUIRED")
    path = store.directory / name
    if not path.exists() and not path.is_symlink():
        return None
    store._private(path)
    if path.stat().st_size > 4096:
        raise ValueError("SIZE")
    # These records have no auth effect. Their callers still require exact
    # keys/value types, bounded IDs, fixed codes, and known current pending.
    def no_duplicate(pairs):
        result = {}
        for key, val in pairs:
            if key in result:
                raise ValueError("DUPLICATE")
            result[key] = val
        return result
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=no_duplicate)
