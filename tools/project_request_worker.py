"""P9 trusted Actions worker; durable private receipts, no public details."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

try:
    from .project_api import EXECUTION_REPOSITORIES, GraphQLClient, ProjectAPI, IndividualProjectAPI, ProjectError, load_config
    from .project_update import execute, _timestamp
    from .project_request_ingress import IngressClient, IngressConfig, IngressError, REQUEST_EVENTS
    from .project_request_ledger import Ledger, LedgerError, target_key, _canonical_target_key, canonical_created_at, ledger_mode
    from .project_request_witness import Recovery, verify_writer_separation, WriterSeparationError, ProbeFailure
    from .project_diagnostics import RequestDiagnostic as Diagnostic
except ImportError:
    from project_api import EXECUTION_REPOSITORIES, GraphQLClient, ProjectAPI, IndividualProjectAPI, ProjectError, load_config
    from project_update import execute, _timestamp
    from project_request_ingress import IngressClient, IngressConfig, IngressError, REQUEST_EVENTS
    from project_request_ledger import Ledger, LedgerError, target_key, _canonical_target_key, canonical_created_at, ledger_mode
    from project_request_witness import Recovery, verify_writer_separation, WriterSeparationError, ProbeFailure
    from project_diagnostics import RequestDiagnostic as Diagnostic

OWNER = "dj-kata"
OWNER_ID = 61326119
REPO = "dj-kata/dev-workflow"
REPO_ID = 1513457188
MAX_EVENT_BYTES = 1_048_576
MAX_ITEMS = 100
MAX_POLICY_BYTES = 16384
# Low-volume pilot budget. Do not claim/defer more than this many fresh
# requests in a wake; terminal replays consume no budget.
MAX_FRESH_ATTEMPTS = 3


class Rejected(Exception):
    """Never embed a request, API response, or credential."""


def require(condition):
    if not condition:
        raise Rejected()


def integer(value):
    require(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value))
    result = int(value)
    require(result <= 2**63 - 1)
    return result


def timestamp(value):
    try:
        return _timestamp(value)
    except (ProjectError, TypeError, ValueError):
        raise Rejected() from None


def json_exact(value):
    def unique(pairs):
        out = {}
        for key, item in pairs:
            require(key not in out)
            out[key] = item
        return out

    def constant(_):
        raise Rejected()

    try:
        return json.loads(value, object_pairs_hook=unique, parse_constant=constant)
    except (ValueError, TypeError, RecursionError):
        raise Rejected() from None


@dataclass(frozen=True)
class StandingPolicy:
    not_before: datetime
    expires_at: datetime
    # Tuple of exact public content identities and event allowlists.
    items: tuple

    @classmethod
    def parse(cls, raw):
        require(type(raw) is str and len(raw.encode("utf-8")) <= MAX_POLICY_BYTES)
        data = json_exact(raw)
        require(type(data) is dict and set(data) == {"version", "not_before", "expires_at", "items"})
        require(type(data["version"]) is int and data["version"] == 1)
        start = timestamp(data["not_before"])
        end = timestamp(data["expires_at"])
        require(start < end <= start + timedelta(days=30))
        entries = data["items"]
        require(type(entries) is list and 0 < len(entries) <= MAX_ITEMS)
        items = {}
        repos = load_config().repositories
        for entry in entries:
            require(type(entry) is dict and set(entry) == {"repository", "number", "kind", "events"})
            repo, number, kind, events = (entry[k] for k in ("repository", "number", "kind", "events"))
            require(repo in repos and type(number) is int and 0 < number <= 2**31-1 and kind in ("issue", "pr"))
            require(type(events) is list and events and all(
                type(event) is str and event in REQUEST_EVENTS for event in events))
            require(len(set(events)) == len(events))
            key = repo, number, kind
            require(key not in items)
            items[key] = frozenset(events)
        return cls(start, end, tuple(items.items()))

    def allows(self, envelope, now):
        req = envelope.request
        if envelope.authorization != "standing":
            return False
        if not (self.not_before <= envelope.created_at <= now < self.expires_at):
            return False
        if req.event not in dict(self.items).get((req.repository, req.number, req.kind), ()):
            return False
        # Standing scope does not infer that an outstanding owner decision
        # has resolved. A separately approved exact request is necessary.
        if (req.resolved_action is not None or req.register != "none"
                or req.retry_partial or req.category is not None):
            return False
        if req.expected_action != "clear" and req.expected_action != req.event:
            return False
        if req.event == "complete" and req.expected_next_step_code not in (
                "clear", "candidate", "working", "resume", "handoff"):
            return False
        return True


@dataclass(frozen=True)
class IndividualPolicy:
    """Owner configuration independent of any same-owner App comment edit."""
    not_before: datetime
    expires_at: datetime
    approvals: tuple

    @classmethod
    def parse(cls, raw):
        require(type(raw) is str and len(raw.encode("utf-8")) <= MAX_POLICY_BYTES)
        data = json_exact(raw)
        require(type(data) is dict and set(data) == {"version", "not_before", "expires_at", "approvals"})
        require(type(data["version"]) is int and data["version"] == 1)
        start, end = timestamp(data["not_before"]), timestamp(data["expires_at"])
        require(start < end <= start + timedelta(days=1))
        values = data["approvals"]
        require(type(values) is list and 0 < len(values) <= MAX_ITEMS)
        approvals = {}
        for value in values:
            require(type(value) is dict and set(value) == {"request_id", "digest", "decision"})
            ident, digest, decision = (value[k] for k in ("request_id", "digest", "decision"))
            require(type(ident) is int and 0 < ident <= 2**63 - 1
                    and type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest)
                    and decision in ("approve", "abandon"))
            require(ident not in approvals)
            approvals[ident] = (digest, decision)
        return cls(start, end, tuple(approvals.items()))

    def allows(self, approval, decision, now):
        return (self.not_before <= approval.created_at <= now < self.expires_at
                and dict(self.approvals).get(approval.request_id) == (approval.digest, decision))


@dataclass(frozen=True)
class Settings:
    run_id: int
    issue_number: int
    issue_id: int
    main_sha: str
    not_before: datetime
    apply_not_before: datetime | None
    standing: StandingPolicy | None
    individual: IndividualPolicy | None = None
    individual_v2: object = None


def _ignore_stage(_):
    pass


def settings(env, event, *, startup_stage=_ignore_stage):
    # All runtime metadata comes from GitHub, not from a request comment.
    startup_stage(Diagnostic.WORKFLOW_CONTEXT_INVALID)
    require(env.get("GITHUB_REPOSITORY") == REPO and env.get("GITHUB_REPOSITORY_ID") == str(REPO_ID))
    require(env.get("GITHUB_REF") == "refs/heads/main")
    require(env.get("GITHUB_ACTOR") == OWNER and env.get("GITHUB_ACTOR_ID") == str(OWNER_ID))
    require(env.get("GITHUB_TRIGGERING_ACTOR") == OWNER and env.get("GITHUB_RUN_ATTEMPT") == "1")
    startup_stage(Diagnostic.CONFIGURATION_INVALID)
    require(env.get("PROJECT_AUTOMATION_ENABLED") == "true" and env.get("PROJECT_REQUESTS_ENABLED") == "true")
    require(env.get("PROJECT_REQUESTS_ENV_READY") == "true"
            and env.get("PROJECT_REQUESTS_APPROVAL_READY") == "true")
    startup_stage(Diagnostic.WORKFLOW_CONTEXT_INVALID)
    slug = env.get("GITHUB_WORKFLOW_REF", "")
    require(slug == f"{REPO}/.github/workflows/project-requests.yml@refs/heads/main")
    sha = env.get("GITHUB_SHA", "")
    require(re.fullmatch(r"[0-9a-f]{40}", sha))
    require(type(event) is dict)
    repo = event.get("repository")
    event_name = env.get("GITHUB_EVENT_NAME")
    require(event_name in {"issue_comment", "schedule", "workflow_dispatch"})
    # Schedule has only a documented cron value, not a repository webhook.
    # The pinned runner identity and ingress REST read remain mandatory.
    if event_name != "schedule" or "repository" in event:
        require(type(repo) is dict and repo.get("id") == REPO_ID
                and repo.get("full_name") == REPO and repo.get("private") is False)
    run_id = integer(env.get("GITHUB_RUN_ID"))
    startup_stage(Diagnostic.CONFIGURATION_INVALID)
    issue_number = integer(env.get("PROJECT_REQUEST_ISSUE_NUMBER"))
    issue_id = integer(env.get("PROJECT_REQUEST_ISSUE_ID"))
    startup_stage(Diagnostic.WORKFLOW_CONTEXT_INVALID)
    if event_name != "schedule":
        sender = event.get("sender")
        require(type(sender) is dict and sender.get("login") == OWNER
                and sender.get("id") == OWNER_ID)
    if event_name == "issue_comment":
        issue, comment = event.get("issue"), event.get("comment")
        require(event.get("action") == "created"
                and type(issue) is dict and issue.get("number") == issue_number
                and issue.get("id") == issue_id and "pull_request" not in issue
                and type(comment) is dict)
        author = comment.get("user")
        require(type(author) is dict and author.get("id") == OWNER_ID
                and author.get("login") == OWNER and comment.get("author_association") == "OWNER")
        # Wake authorization only. Do not inspect or execute event text.
    elif event_name == "schedule":
        require(env.get("PROJECT_REQUESTS_SCHEDULE_ENABLED") == "true"
                and event.get("schedule") == "7,22,37,52 * * * *")
    else:
        require(event.get("inputs") in (None, {}))
    startup_stage(Diagnostic.CONFIGURATION_INVALID)
    start = timestamp(env.get("PROJECT_REQUESTS_NOT_BEFORE"))
    apply_start = None
    if (env.get("PROJECT_AUTOMATION_APPLY_ENABLED") == "true"
            and env.get("PROJECT_REQUESTS_APPLY_ENABLED") == "true"):
        apply_start = timestamp(env.get("PROJECT_REQUESTS_APPLY_NOT_BEFORE"))
        require(apply_start >= start)
    standing = None
    if env.get("PROJECT_REQUESTS_STANDING_ENABLED") == "true":
        standing = StandingPolicy.parse(env.get("PROJECT_REQUEST_STANDING_POLICY"))
        require(standing.not_before >= start)

    individual = None
    individual_v2 = None
    raw = env.get("PROJECT_REQUEST_INDIVIDUAL_APPROVALS")
    if raw:
        require(type(raw) is str and len(raw.encode("utf-8")) <= MAX_POLICY_BYTES)
        document = json_exact(raw)
        require(type(document) is dict and type(document.get("version")) is int)
        if document["version"] == 2:
            try:
                from .project_individual_control import GrantV2
            except ImportError:
                from project_individual_control import GrantV2
            individual_v2 = GrantV2.parse(raw)
            require(individual_v2.not_before >= start)
        else:
            individual = IndividualPolicy.parse(raw)
            require(individual.not_before >= start)
    return Settings(run_id, issue_number, issue_id, sha, start, apply_start, standing,
                    individual, individual_v2)


def bind_private_item_revision(api, request, created_at):
    """Refuse a prior manual change, including ambiguous equal timestamps.

    Bind the privately read revision to P3's existing compare-before-write
    guard. No Private Project revision is requested in public inputs or
    exposed to the ledger or logs.
    """
    require(request.expected_item_revision is None)
    content = api.content(request.repository, request.number, request.kind)
    schema = api.resolve()
    registered = api.find(schema, content)
    if registered is None:
        raise ProjectError("NOT_REGISTERED_EXPLICIT_SELECTION_REQUIRED", 4)
    item = api.read_item(schema, registered)
    revision = _timestamp(item.revision)
    # Equality is ambiguous at GitHub timestamp precision: manual edits
    # might have happened after request creation in the same second.
    if revision >= created_at:
        raise ProjectError("STALE_PRIVATE_ITEM_REVISION", 4)
    return replace(request, expected_item_revision=item.revision)


def _execute_new_claim(ledger, api, req, envelope, config, budget, *,
                       executor, revision_guard, revalidate,
                       check_live, check_authorization_window, check_result):
    """An in-process, proven-unsent failure may be closed; no recovery replay.

    Ledger checks are deliberately outside the Project/control exception
    handlers. A failure in paired history validation is a shared HOLD, not
    a mere failed receipt. All attempted transport entries (including unknown
    responses) preclude the no-send exception path.
    """
    def verify():
        ledger.verify_claim(envelope.comment_id, envelope.digest, config.run_id)

    def known_unsent():
        started, checked = api.seal_mutations()
        if started != 0 or checked != 0:
            return "uncertain"
        # Failed is bookkeeping, not authorization to retry or mutate.
        # Require writer-specific terminal reserve, then a fresh exact
        # paired claim verification and another reserve check.
        try:
            budget.check_terminal()
        except Exception:
            return "uncertain"
        verify()
        try:
            budget.check_terminal()
        except Exception:
            return "uncertain"
        return "failed"

    try:
        require(revalidate() == req)
    except Exception:
        return known_unsent()
    verify()
    try:
        bound = revision_guard(api, req, envelope.created_at)
    except Exception:
        return known_unsent()
    verify()
    try:
        check_authorization_window()
        check_live()
        result = executor(api, replace(bound, _before_mutation=check_authorization_window))
        check_result()
        if result.mutation_count == 0:
            check_authorization_window()
        state = ("succeeded" if req.apply and result.status in {"UPDATED", "UNCHANGED"}
                 else "previewed" if not req.apply and result.status in {"DRY_RUN_CHANGE", "UNCHANGED"}
                 else "uncertain")
        started, checked = api.seal_mutations()
        # Executor count is a consistency check only; never a no-send proof.
        if started != checked or checked != result.mutation_count or state == "uncertain":
            return "uncertain"
        return state
    except Exception:
        return known_unsent()


def process(ingress, ledger, api_factory, config, *, clock=lambda: datetime.now(timezone.utc),
            executor=execute, revision_guard=bind_private_item_revision,
            startup_stage=_ignore_stage, budget=None):
    new_grant = config.individual_v2
    if new_grant is not None:
        require(config.individual is None)
        ingress.new_repository = new_grant.repository
        # Observe responses from existing transports, never query /rate_limit.
        # A malformed quota for a new path cannot authorize its claim/write.
        if budget is None:
            try:
                from .project_individual_budget import Budget
            except ImportError:
                from project_individual_budget import Budget
            budget = Budget(clock)
        ingress.budget_observer = budget.observer("automatic")
        if hasattr(ledger, "api"):
            ledger.api.budget_observer = budget.observer("ledger")
        if hasattr(ledger, "witness"):
            ledger.witness.api.budget_observer = budget.observer("witness")
    # All API and ledger state must be complete and authenticated before any
    # attempt, including recovery of orphaned claims from deleted comments.
    startup_stage(Diagnostic.PUBLIC_INGRESS_RECHECK)
    ingress.check_main_head(config.main_sha)
    startup_stage(Diagnostic.PRIVATE_STORAGE_VALIDATION_RECHECK)
    orphans = ledger.unresolved()
    # After the initial health checks, never classify private recovery,
    # individual requests, writes, or receipt outcomes separately.
    startup_stage(Diagnostic.UNKNOWN_RECHECK)
    if orphans:
        recovery = {item.request_id: item for item in ingress.recovery_requests()}
        for ident, digest, claim_run in orphans:
            approval = recovery.get(ident)
            if (approval is None or approval.digest != digest or approval.created_at < config.not_before
                    or config.individual is None
                    or not config.individual.allows(approval, "abandon", clock())):
                continue
            ingress.revalidate_recovery(approval)
            require(ingress.completed_run_before(claim_run, approval.created_at))
            require(config.individual.allows(approval, "abandon", clock()))
            ingress.check_main_head(config.main_sha)
            require(ledger.abandon(ident, digest, recovery_run_id=config.run_id) in
                    {"FINISHED", "REPLAY_TERMINAL"})
        # Any orphan with uncertain actual Project state is a global hold.
        # Caller must separately re-read the actual Project and authorize
        # abandonment (not success), then create a new current request.
        require(not ledger.unresolved())
        # Recovery is a distinct run; do not mix abandonment and new
        # mutations. Next wake will scan fresh state.
        return True
    startup_stage(Diagnostic.PUBLIC_INGRESS_RECHECK)
    approved = ingress.approved_requests()
    require(all(e.request.repository in EXECUTION_REPOSITORIES or (
                    new_grant is not None and e.request.repository == new_grant.repository)
                for e, _ in approved))
    candidates = {envelope.comment_id: (envelope, owner)
                  for envelope, owner in approved
                  if envelope.authorization == "individual" and
                  ((envelope.request.repository in EXECUTION_REPOSITORIES
                    and config.individual is not None
                    and config.individual.allows(owner, "approve", clock()))
                   or (new_grant is not None and
                       envelope.request.repository == new_grant.repository
                       and new_grant.allows(envelope, owner, clock())))}
    if config.standing is not None:
        for envelope in ingress.valid_requests():
            if envelope.comment_id not in candidates and config.standing.allows(envelope, clock()):
                require(envelope.request.repository in EXECUTION_REPOSITORIES)
                candidates[envelope.comment_id] = (envelope, None)
    startup_stage(Diagnostic.UNKNOWN_RECHECK)
    failed = False
    fresh_attempts = 0
    for envelope, approval in sorted(candidates.values(), key=lambda pair: (
            pair[0].created_at, pair[0].comment_id)):
        req = envelope.request
        # Independent of parser, including a synthesized envelope.
        new = req.repository not in EXECUTION_REPOSITORIES
        if new and not (new_grant is not None and approval is not None
                and new_grant.repository == req.repository
                and new_grant.allows(envelope, approval, clock())):
            continue
        if envelope.created_at < config.not_before:
            continue
        if req.apply and (config.apply_not_before is None or envelope.created_at < config.apply_not_before):
            continue
        metadata = dict(target_key=(_canonical_target_key if new else target_key)(
                            req.repository, req.kind, req.number),
                        request_created_at=canonical_created_at(envelope.created_at),
                        apply=req.apply)
        # A complete verified ledger snapshot precedes this scan. Terminal
        # replays do not require re-listing every public comment: they can
        # never authorize a write. A new claim still rechecks head/CAS.
        replay = ledger.replay_status(envelope.comment_id, envelope.digest, **metadata)
        if replay == "REPLAY_TERMINAL":
            continue
        if replay == "ABORTED_REQUEST":
            failed = True
            continue
        require(replay == "UNKNOWN")
        if fresh_attempts >= MAX_FRESH_ATTEMPTS:
            # Stop without claiming further requests. Fresh candidates
            # remain discoverable at a later wake; never mark them applied.
            break
        fresh_attempts += 1
        # Revalidation before claim and once more immediately before P3.
        # Claim is a durable private receipt, not a Project mutation.
        def check_authorization_window():
            if approval is None:
                require(config.standing is not None and config.standing.allows(envelope, clock()))
            elif new:
                require(new_grant.allows(envelope, approval, clock()))
                boundary = max(config.not_before, new_grant.merged_at,
                               config.apply_not_before if req.apply else config.not_before)
                require(envelope.created_at.replace(microsecond=0) > boundary.replace(microsecond=0))
            else:
                require(envelope.authorization == "individual" and config.individual is not None
                        and config.individual.allows(approval, "approve", clock()))

        def check_live(*, first=False, claiming=False, final=False):
            check_authorization_window()
            if new:
                created = new_grant.validate_live(ingress.control_get, config.main_sha,
                                        config.run_id if first else None, clock)
                if first:
                    boundary = max(config.not_before, new_grant.merged_at,
                                   config.apply_not_before if req.apply else config.not_before)
                    require(created.replace(microsecond=0) > boundary.replace(microsecond=0))
                    require(created <= budget.job_end - timedelta(minutes=15))
                if not final:
                    budget.check(new_grant.expires_at, claiming=claiming)
                check_authorization_window()

        def revalidate():
            ingress.check_main_head(config.main_sha)
            check_authorization_window()
            return (ingress.revalidate_request(envelope) if approval is None
                    else ingress.revalidate(envelope, approval))

        # All new-target-only checks must happen before claiming. A failed
        # observation cannot affect a different repository's valid candidate.
        api = None
        try:
            require(revalidate() == req)
            if new:
                require(req.register == "none" and req.category is None
                        and not req.retry_partial and req.event in REQUEST_EVENTS)
                # New API only; preserve existing adapter and old projection.
                def write_guard():
                    check_live()
                base_api = api_factory()
                require(hasattr(ledger, "witness"))
                base_api.client.budget_observer = budget.observer("project")
                if isinstance(base_api.client, GraphQLClient):
                    base_api.client._attempts = 1  # B1 unknown/limit: no retry
                api = IndividualProjectAPI(base_api.client, req, write_guard)
                observed = api.content(req.repository, req.number, req.kind)
                require(_timestamp(observed.revision) == _timestamp(req.expected_revision))
                jobs = ingress.control_get(f"repos/{REPO}/actions/runs/{config.run_id}/attempts/1/jobs?per_page=100")
                require(type(jobs) is dict and type(jobs.get("jobs")) is list
                        and type(jobs.get("total_count")) is int
                        and jobs["total_count"] == len(jobs["jobs"]) < 100)
                matching = [j for j in jobs["jobs"] if j.get("name") == "process"]
                require(len(matching) == 1)
                job = matching[0]
                require(type(job.get("id")) is int and job["id"] > 0
                        and type(job.get("run_id")) is int and job["run_id"] == config.run_id
                        and type(job.get("run_attempt")) is int and job["run_attempt"] == 1 and job.get("status") == "in_progress"
                        and job.get("head_sha") == config.main_sha)
                started = timestamp(job.get("started_at"))
                require(started <= clock() < started + timedelta(minutes=15))
                budget.set_job(started, ingress.comment_pages)
                check_live(first=True, claiming=True)
        except Exception as exc:
            if not new and not isinstance(exc, (IngressError, Rejected)):
                raise
            failed = True
            continue
        outcome = ledger.claim(envelope.comment_id, envelope.digest, config.run_id, **metadata)
        if outcome == "REPLAY_TERMINAL":
            continue
        if outcome == "ABORTED_REQUEST":
            failed = True
            continue
        if outcome == "STALE_ORDER":
            # The private ledger already recorded the rejection. Never
            # instantiate the Project API for this older request.
            failed = True
            continue
        require(outcome == "CLAIMED")
        if new:
            def check_result():
                new_grant.validate_live(ingress.control_get, config.main_sha, None, clock)
                budget.check(new_grant.expires_at)

            state = _execute_new_claim(ledger, api, req, envelope, config, budget,
                executor=executor, revision_guard=revision_guard, revalidate=revalidate,
                check_live=check_live, check_authorization_window=check_authorization_window,
                check_result=check_result)
        else:
            state = "uncertain"
            try:
                require(revalidate() == req)
            except (IngressError, Rejected):
                state = "failed"  # Project not accessed.
            else:
                try:
                    # Even if called with a constructed envelope, never expose
                    # P3 registration, category mutation, or blind partial retry.
                    require(req.register == "none" and req.category is None
                            and not req.retry_partial and req.event in REQUEST_EVENTS)
                    verify_claim = getattr(ledger, "verify_claim", None)
                    if verify_claim is not None:
                        verify_claim(envelope.comment_id, envelope.digest, config.run_id)
                    api = api_factory()
                    bound = revision_guard(api, req, envelope.created_at)
                    if verify_claim is not None:
                        verify_claim(envelope.comment_id, envelope.digest, config.run_id)
                    # L/W verification and P3's revision reads may straddle an
                    # authorization deadline. Recheck after the last paired read,
                    # then pass the same trusted guard into every P3 write boundary.
                    check_authorization_window()
                    result = executor(api, replace(bound, _before_mutation=check_authorization_window))
                    # A read-only observation is not a completed approval if
                    # its verification itself finished after expiry. Never
                    # retroactively reject a fully verified, already-sent write.
                    if result.mutation_count == 0:
                        check_authorization_window()
                    if req.apply and result.status in {"UPDATED", "UNCHANGED"}:
                        state = "succeeded"
                    elif not req.apply and result.status in {"DRY_RUN_CHANGE", "UNCHANGED"}:
                        state = "previewed"
                    # Unexpected result is uncertain, never success.
                except ProjectError as exc:
                    state = "uncertain" if exc.exit_code == 5 else "failed"
                except Rejected:
                    state = "failed"
                except Exception:
                    state = "uncertain"
        # Do not continue if an execution may have partially mutated. Leave
        # the started receipt unresolved; only direct owner recovery after
        # manual re-read can abandon it. A killed runner behaves identically.
        if state == "uncertain":
            raise Rejected()
        require(ledger.finish(envelope.comment_id, envelope.digest, config.run_id, state) in
                {"FINISHED", "REPLAY_TERMINAL"})
        failed |= state == "failed"
    return not failed


# The internal transport codes below are fixed, never forwarded. Identity,
# anchors, history, refs, bounds and paired-read validation share one category.
_STORAGE_READ_CODES = frozenset(("LEDGER_API_FAILED", "LEDGER_FETCH_FAILED",
                                 "LEDGER_FETCH_TIMEOUT", "LEDGER_LOCAL_GIT_FAILED"))


def _public_failure(stage, exc):
    if stage is Diagnostic.CREDENTIAL_SEPARATION_RECHECK:
        if (type(exc) is WriterSeparationError and exc.automatic is True
                and type(exc.reason) is ProbeFailure):
            return {
                ProbeFailure.AUTHENTICATION: Diagnostic.AUTOMATIC_TOKEN_AUTHENTICATION_RECHECK,
                ProbeFailure.FORBIDDEN: Diagnostic.AUTOMATIC_TOKEN_FORBIDDEN_RECHECK,
                ProbeFailure.TRANSPORT: Diagnostic.AUTOMATIC_TOKEN_TRANSPORT_RECHECK,
            }.get(exc.reason, Diagnostic.AUTOMATIC_TOKEN_SCOPE_RECHECK)
        return stage
    if stage is Diagnostic.PRIVATE_STORAGE_VALIDATION_RECHECK:
        if not isinstance(exc, LedgerError):
            return Diagnostic.UNKNOWN_RECHECK
        if (len(exc.args) == 1 and type(exc.args[0]) is str
                and exc.args[0] in _STORAGE_READ_CODES):
            return Diagnostic.PRIVATE_STORAGE_ACCESS_RECHECK
    return stage


def main(*, env=None, output=print, ingress_factory=IngressClient,
         ledger_factory=Ledger.from_env, api_factory=None,
         clock=lambda: datetime.now(timezone.utc), separation_check=verify_writer_separation):
    env = os.environ if env is None else env
    ledger = None
    ok = False
    stage = Diagnostic.WORKFLOW_CONTEXT_INVALID
    failure = Diagnostic.UNKNOWN_RECHECK

    def startup_stage(value):
        nonlocal stage
        stage = value

    try:
        path = Path(env["GITHUB_EVENT_PATH"])
        with path.open("rb") as stream:
            raw = stream.read(MAX_EVENT_BYTES + 1)
        require(len(raw) <= MAX_EVENT_BYTES)
        event = json_exact(raw)
        cfg = settings(env, event, startup_stage=startup_stage)
        startup_stage(Diagnostic.CONFIGURATION_INVALID)
        token = env.get("GITHUB_TOKEN", "")
        # The independent Environment credentials are not sent to public
        # ingress. Check the same whitespace constraints as their clients
        # before constructing HTTP headers; do not infer a token's scope.
        secrets = (token, env.get("PROJECT_TOKEN", ""), env.get("PROJECT_REQUEST_LEDGER_TOKEN", ""))
        mode = ledger_mode(env)
        if mode == "free-private-witness":
            secrets += (env.get("PROJECT_REQUEST_WITNESS_TOKEN", ""),)
        require(all(type(value) is str and bool(value)
                    and not any(c.isspace() for c in value) for value in secrets)
                and len(set(secrets)) == len(secrets))
        if mode == "free-private-witness":
            startup_stage(Diagnostic.CREDENTIAL_SEPARATION_RECHECK)
            separation_check(env)
        startup_stage(Diagnostic.CONFIGURATION_INVALID)
        ledger = ledger_factory(env)
        ingress = ingress_factory(token, IngressConfig(REPO_ID, cfg.issue_number, cfg.issue_id))
        if api_factory is None:
            api_factory = lambda: ProjectAPI(GraphQLClient.from_env())
        recovery = env.get("PROJECT_REQUEST_WITNESS_RECOVERY")
        if recovery:
            # Exact independent Environment approval, manual wake only.
            # This path can never scan requests or instantiate Project.
            require(mode == "free-private-witness"
                    and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
            approval = Recovery.parse(recovery)
            startup_stage(Diagnostic.PUBLIC_INGRESS_RECHECK)
            ingress.check_main_head(cfg.main_sha)
            startup_stage(Diagnostic.UNKNOWN_RECHECK)
            require(ledger.recover_pending(approval, ingress=ingress, run_id=cfg.run_id,
                                           main_sha=cfg.main_sha, clock=clock))
        else:
            require(process(ingress, ledger, api_factory, cfg, clock=clock,
                            startup_stage=startup_stage))
        ok = True
    except Exception as exc:
        failure = _public_failure(stage, exc)
        ok = False
    finally:
        try:
            closer = getattr(ledger, "close", None)
            if closer is not None:
                closer()
        except Exception:
            # Preserve an earlier failure; cleanup-only failure is generic.
            if ok:
                failure = Diagnostic.UNKNOWN_RECHECK
            ok = False
    if not ok:
        output("Project request scan failed or requires review. [" + failure.value + "]")
        return 1
    # A successful scan is not a claim that every request was applied.
    # The private ledger is authoritative; never print item/count/IDs.
    output("Project request scan completed; verify the private receipt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
