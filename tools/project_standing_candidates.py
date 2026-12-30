"""P21-1 D: untrusted, local-only candidate JSON (no authorization or write API)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
import re
import secrets

MAX_CANDIDATES = 100
MAX_CANDIDATE_BYTES = 16 * 1024


class CandidateError(ValueError):
    """Only fixed diagnostic codes; never expose pasted input or API bodies."""


def require(ok, code="CANDIDATE_SCHEMA"):
    if not ok:
        raise CandidateError(code)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "CANDIDATE_DUPLICATE_KEY")
        result[key] = value
    return result


def _reject_number(_):
    raise CandidateError("CANDIDATE_SCHEMA")


@dataclass(frozen=True)
class Candidates:
    keys: tuple
    suggested_events: tuple
    suggested_days: int
    duplicate_count: int
    digest: bytes


def parse_candidates(raw, repositories, events):
    """Strict v1 only; data fields do not carry commands, URLs or identity claims."""
    try:
        require(type(raw) is str, "CANDIDATE_SCHEMA")
        encoded = raw.encode("utf-8")
        require(0 < len(encoded) <= MAX_CANDIDATE_BYTES, "CANDIDATE_LIMIT")
        obj = json.loads(raw, object_pairs_hook=_pairs, parse_float=_reject_number,
                         parse_constant=_reject_number)
    except CandidateError:
        raise
    except (ValueError, UnicodeError, TypeError, RecursionError, OverflowError):
        raise CandidateError("CANDIDATE_SCHEMA") from None
    require(type(obj) is dict and set(obj) == {"version", "targets", "suggested_events", "suggested_days"})
    require(type(obj["version"]) is int and obj["version"] == 1)
    targets = obj["targets"]
    require(type(targets) is list and 0 < len(targets) <= MAX_CANDIDATES, "CANDIDATE_LIMIT")
    proposal_events = obj["suggested_events"]
    require(type(proposal_events) is list and 0 < len(proposal_events) <= len(events)
            and all(type(e) is str and e in events for e in proposal_events)
            and len(set(proposal_events)) == len(proposal_events))
    days = obj["suggested_days"]
    require(type(days) is int and 1 <= days <= 30)
    keys, number_kinds = {}, {}
    for target in targets:
        require(type(target) is dict and set(target) == {"repository", "number", "kind", "relation", "parent"})
        repo, number, kind = target["repository"], target["number"], target["kind"]
        require(type(repo) is str and repo in repositories, "CANDIDATE_NOT_ALLOWED")
        require(type(number) is int and 0 < number <= 2**31-1)
        require(type(kind) is str and kind in ("issue", "pr"))
        require(target["relation"] == "explicit" and target["parent"] is None, "CANDIDATE_RELATION")
        require(number_kinds.setdefault((repo, number), kind) == kind, "CANDIDATE_KIND_CONFLICT")
        keys[(repo, number, kind)] = None
    return Candidates(tuple(keys), tuple(e for e in events if e in proposal_events),
                      days, len(targets)-len(keys), hashlib.sha256(encoded).digest())


def estimate(keys):
    keys = set(keys)
    return len(keys) + len({key[0] for key in keys})


def _check_observations(p, planner, keys, previous=None):
    """Every lookup is fresh. Missing/partial/moved/duplicate identities reject the entire action."""
    observations = planner.fresh_rows(keys)
    plan = planner.proposal
    known_items = plan.items() if plan else {}
    ids = plan.ids() if plan else {}
    used = {pair: key for key, pair in ids.items()}
    checked = {}
    for key in keys:
        obs = observations[key]
        if obs.identity is not None:
            diagnostic = None
            pair = obs.identity
            if (obs.key != key or obs.code != "OK" or not isinstance(pair, tuple) or len(pair) != 2
                    or not all(p.ident_number(n) for n in pair) or obs.revision is None
                    or obs.state not in ("Open", "Completed", "Closed / Not planned",
                                         "Closed / 理由未確認", "Merged", "Closed / 未マージ")):
                diagnostic = "PUBLIC_CONTENT_IDENTITY"
            elif planner.repo_history.get(key[0], pair[0]) != pair[0]:
                diagnostic = "PUBLIC_REPOSITORY_IDENTITY"
            elif (planner.history.get(key, pair) != pair or
                  used.setdefault(pair, key) != key or
                  key in known_items and ids.get(key) != pair or
                  any(rec and key in rec.proposal.items() and rec.proposal.ids().get(key) != pair
                      for rec in (planner.state.known, planner.state.last_applied))):
                diagnostic = "PUBLIC_CONTENT_IDENTITY"
            elif previous is not None:
                old = previous[key]
                if (old.identity, old.revision, old.state, old.title) != (pair, obs.revision, obs.state, obs.title):
                    diagnostic = "CANDIDATE_CHANGED"
            if diagnostic:
                obs = p.replace(obs, identity=None, code="PUBLIC_IDENTITY", diagnostic=diagnostic)
        checked[key] = obs
    # Also fence repository identity across multiple candidate observations.
    repo_ids = dict(planner.repo_history)
    for key, obs in tuple(checked.items()):
        if obs.identity is not None and repo_ids.setdefault(key[0], obs.identity[0]) != obs.identity[0]:
            checked[key] = p.replace(obs, identity=None, code="PUBLIC_IDENTITY",
                                     diagnostic="PUBLIC_REPOSITORY_IDENTITY")
    if any(obs.identity is None for obs in checked.values()):
        # Historical display observations are not operational evidence. Drop
        # conflicting old rows/repos; do not publish partial successful rows.
        invalid = {k[0] for k, obs in checked.items()
                   if obs.diagnostic in ("PUBLIC_REPOSITORY_IDENTITY",) or
                   obs.stage == "repository" and obs.diagnostic in ("PUBLIC_REDIRECT", "PUBLIC_NOT_FOUND")}
        planner.display_observations = {k: old for k, old in planner.display_observations.items()
                                        if k not in checked and k[0] not in invalid}
        exc = p.batch_error(planner.api, keys, keys, checked)
        raise p.PlanError("CANDIDATE_RECHECK", batch=exc.batch)
    return checked


def _select(raw, selectable, default):
    if raw == "ALL":
        return tuple(k for k in selectable if k in default)
    numbers = raw.split()
    require(bool(numbers) and all(re.fullmatch(r"[1-9][0-9]{0,2}", n)
                                  and int(n) <= len(selectable) for n in numbers), "CANDIDATE_SELECTION")
    return tuple(selectable[i-1] for i in sorted({int(n) for n in numbers}))


def _choices(raw, candidates, p, existing):
    choices = raw.split()
    require(len(choices) == 2, "CANDIDATE_SELECTION")
    event_choice, duration = choices
    if event_choice == "SUGGESTED":
        events = candidates.suggested_events
    elif event_choice in ("1", "2", "3"):
        events = p.PRESETS[int(event_choice)-1][1]
    else:
        events = tuple(event_choice.split(","))
    require(p.events_valid(events), "EVENT_INVALID")
    if existing:
        require(duration == "KEEP", "CANDIDATE_KEEP_WINDOW")
        days = None
    elif duration == "SUGGESTED":
        days = candidates.suggested_days
    else:
        require(re.fullmatch(r"(?:[1-9]|[12][0-9]|30)", duration) is not None, "CANDIDATE_SELECTION")
        days = int(duration)
    return events, days


def _nonce():
    return secrets.token_hex(4).upper()


def read_candidate(menu):
    """Frame untrusted multiline pasted data without interpreting its lines.

    Plain input() cannot distinguish terminal paste from typed commands. A
    random owner-entered delimiter is generated *after* starting this import,
    not included in AI data. Empty lines and arbitrary command-like lines
    stay inside the data frame. On size/encoding failure discard the content,
    but consume until the same delimiter (or EOF/interruption), never pass its
    tail to the normal menu. Keep only bounded content in memory.
    """
    nonce = _nonce()
    end, cancel = f"END {nonce}", f"CANCEL {nonce}"
    menu.say("AI候補JSON v1を一括貼付（ローカル案のみ・認可なし）。空行もデータです。")
    menu.say(f"貼付後、本人が {end} を1行入力（取消 {cancel} / Ctrl+C）。")
    lines = []
    length = 0
    count = 0
    invalid = None
    while True:
        # Do not use Menu.ask: a length error would leave untrusted pasted
        # lines queued as menu commands. Drain the entire bounded frame.
        line = menu.read("")
        if line == cancel:
            return None
        if line == end:
            if invalid:
                raise CandidateError(invalid)
            return "\n".join(lines)
        if invalid:
            continue
        if len(line) > MAX_CANDIDATE_BYTES:
            lines.clear()
            invalid = "CANDIDATE_LIMIT"
            menu.say("候補入力の上限違反。残りの貼付データは破棄します。本人の終端入力を待ちます。")
            continue
        try:
            size = len(line.encode("utf-8"))
        except UnicodeError:
            invalid = "CANDIDATE_SCHEMA"
        else:
            length += size + (1 if lines else 0)
            count += 1
            if length > MAX_CANDIDATE_BYTES or count > 4096:
                invalid = "CANDIDATE_LIMIT"
        if invalid:
            lines.clear()
            menu.say("候補入力の上限または形式違反。残りの貼付データは破棄します。本人の終端入力を待ちます。")
        else:
            lines.append(line)


def import_candidates(menu, p):
    """Drive owner confirmation via existing Menu, Planner, PublicMetadata.

    No draft/history/known/applied mutation until the selected source snapshot
    and fresh observation are revalidated after an explicit IMPORT_CANDIDATES.
    The existing save path still independently revalidates all targets.
    """
    planner = menu.planner
    before = planner.staged()
    old = planner.proposal
    history = dict(planner.history)
    repo_history = dict(planner.repo_history)
    menu.failed_add = None  # URL-retry menu must never replay a candidate import
    try:
        raw = read_candidate(menu)
        if not raw:
            menu.say("候補取込を取り消しました。")
            return
        candidates = parse_candidates(raw, p.load_config().repositories, p.REQUEST_EVENTS)
        old_items, old_ids = (old.items(), old.ids()) if old else ({}, {})
        # Issue and PR cannot share a repository number; reject incompatible
        # kinds before GET or accepting a proposal.
        pairs = set(old_items).union(candidates.keys)
        require(len({k[:2] for k in pairs}) == len(pairs), "CANDIDATE_KIND_CONFLICT")
        menu.say("候補の公開状態をfresh確認します。候補は認可ではありません。")
        menu.say(f"候補 {len(candidates.keys)}件 / 重複 {candidates.duplicate_count}件 / 初回GET見積り{estimate(candidates.keys)}")
        observations = _check_observations(p, planner, candidates.keys)
        selectable = []
        default = set()
        existing_count = 0
        conflicts = 0
        for key in candidates.keys:
            obs = observations[key]
            state = obs.state
            info = f"{p.key_url(key)} / {state} / {p.safe_title(obs.title)} / 更新 {p.stamp(obs.revision)}"
            if key in old_items:
                existing_count += 1
                different = old_items[key] != frozenset(candidates.suggested_events)
                conflicts += different
                detail = " / イベント変更候補（別操作で本人確認）" if different else ""
                menu.say(f"既存・維持: {info} / 現在 [{p.labeled(old_items[key])}]{detail}")
            else:
                selectable.append(key)
                if state == "Open":
                    default.add(key)
                    menu.say(f"{len(selectable)}. 新規候補: {info}（ALLの対象）")
                else:
                    menu.say(f"{len(selectable)}. 除外候補: {info}（既定未選択・番号の明示選択のみ）")
        menu.say(f"新規 {len(selectable)}件（既定候補 {len(default)}件、既定除外 {len(selectable)-len(default)}件）"
                 f" / 既存 {existing_count}件 / 既存イベント変更候補 {conflicts}件（変更しない）")
        menu.say("AI提案は参考値で、既存対象の削除・イベント変更・期限変更はこの取込では行いません。")
        if not selectable:
            menu.say("追加候補なし。設定案は変更しません。")
            return
        choice = menu.ask("新規候補 ALL（Openのみ）または対象番号を空白区切りで指定（空欄取消）: ")
        if not choice:
            menu.say("候補選択を取り消しました。")
            return
        selected = _select(choice, selectable, default)
        if not selected:
            menu.say("選択対象なし。設定案は変更しません。")
            return
        require(len(old_items) + len(selected) <= p.MAX_ITEMS, "TARGET_LIMIT")
        menu.say(p.EVENT_WARNING)
        menu.say(f"AI提案イベント: {', '.join(candidates.suggested_events)} / 日数: {candidates.suggested_days}日（参考）")
        menu.say("イベント: SUGGESTED=AI提案を本人選択、1=最小、2=作業管理、3=作業管理＋完了、またはworking,review等")
        if old:
            menu.say(f"既存共通期限を維持: {p.local_time(old.policy.expires_at)}。日数変更は別操作。")
            prompt = "イベントと期限 KEEP を明示（例 SUGGESTED KEEP、空欄取消）: "
        else:
            prompt = "イベントと日数を明示（例 SUGGESTED SUGGESTED または 1 7、空欄取消）: "
        choice = menu.ask(prompt)
        if not choice:
            menu.say("イベント・期限選択を取り消しました。")
            return
        events, days = _choices(choice, candidates, p, old is not None)
        items, ids = dict(old_items), dict(old_ids)
        for key in selected:
            items[key] = frozenset(events)
            ids[key] = observations[key].identity
        if old:
            start, end = planner.edit_window(items)
        else:
            start, end = planner.preview_expiry(new=True, duration=timedelta(days=days))
        proposal = p.validate(p.Proposal(p.StandingPolicy(start, end, tuple(sorted(items.items()))),
                                        tuple(sorted(ids.items()))))
        menu.say("【取込前ローカル差分】")
        for line in p.diff_lines(old, proposal):
            menu.say(line)
        menu.say(p.BOUNDARY_WARNING)
        menu.say(f"選択 {len(selected)}件・未選択 {len(selectable)-len(selected)}件。"
                 "既存イベントと終了期限を変更しません。")
        menu.say(f"承認後の選択対象fresh見積り{estimate(selected)} GET、"
                 f"取込合計見積り{estimate(candidates.keys)+estimate(selected)} GET、"
                 f"別操作の保存前fresh見積り{estimate(items)} GET。認可・設定の反映なし。")
        if menu.ask("この差分をローカル案に取込 IMPORT_CANDIDATES（その他は取消）: ") != "IMPORT_CANDIDATES":
            menu.say("候補取込を取り消しました。")
            return

        def unchanged():
            require(planner.staged() == before and planner.proposal == old and
                    planner.history == history and planner.repo_history == repo_history and
                    hashlib.sha256(raw.encode("utf-8")).digest() == candidates.digest, "CANDIDATE_CHANGED")
            require(start > planner.now(), "BOUNDARY_EXPIRED")

        unchanged()
        rechecked = _check_observations(p, planner, selected, observations)
        unchanged()
        # All fallible validation before adopting exactly the reviewed window.
        # remember is atomic, and the existing LocalStore write still needs a
        # separate SAVE action and fresh check.
        planner.remember(proposal)
        planner.proposal = proposal
        planner.observations.update(rechecked)
        planner.display_record(rechecked)
        menu.say(f"候補をローカル案に取込: {len(selected)}件。未保存・GitHub未反映。"
                 "保存はメニュー8で本人確認・全件fresh。")
    except CandidateError as exc:
        raise p.PlanError(str(exc)) from None
    except p.PlanError as exc:
        if exc.batch is not None:
            menu.say("候補の公開取得・再確認に失敗。全件取込中止。")
            for obs in exc.batch.observations:
                result = ("確認済み（未追加）" if obs.identity is not None else
                          "選択時から状態・revision・identity等が変化" if obs.diagnostic == "CANDIDATE_CHANGED" else
                          p.observation_description(obs))
                menu.say(f"{p.key_url(obs.key)}: {result}")
        raise
