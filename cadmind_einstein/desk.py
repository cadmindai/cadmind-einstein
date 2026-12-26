"""The job desk (DESIGN.md sections 3-5): one miner per job; a job ends delivered, not finished,
declined, or "didn't finish" (out of reach, an older ending, is no longer reached).

A job's life:

1. **claimed** -- the validator pulled the job from the platform's single queue because it had a
   free admitted miner (public, free-plan, or opted-in briefs only; no other work is ever made).
   It holds a lease on it, renewed while it works; reconciled from the platform after a restart.
2. **assigned** -- the router chose one available miner (section 6) and the platform made a job
   workspace granted to that miner's key, from the brief (or the job's seed, for a later round of a
   client's project). The miner sees it on ``work`` and must ``accept`` within ``accept_s``.
3. **working** -- accepted; every job has one deadline, 360 minutes of the BUILDER's own time
   (``JOB_DEADLINE_S``): its time while a Watt run of its workspace goes or waits does not count
   (owner 2026-12-16; Watt measures it, the validator reads it from the platform, never from the
   miner: :meth:`Desk._read_clock`), within a wall-clock ceiling of 24 hours (``JOB_CEILING_S``).
   The builder may submit sooner.
4. **judging** -- the miner submitted (it is free for another job from then on), or its deadline
   passed: the workspace is frozen, the
   validator forks it and gates the fork (:meth:`Desk._gate`): the miner's ``watt status`` must
   say deliverable, then the validator runs the mutation guard itself (``watt test --mutate`` on
   its fork, the operator's lane, which draws its own sample), and the guard record ``watt status``
   then reads must be that run's. A miner's own record is one draw it may have re-rolled until a
   weak design passed; the validator's draw is one it cannot know.
5. **done** -- a passing attempt is checked for copying, scored and delivered; the client's
reaction decides its points (:mod:`.scoring`).

Instead of a project the agent may **reject** the assignment (``not-allowed`` or ``not-capable``,
from the published scope guide) with a message for the client.

**An attempt the miner worked that does not pass** -- a gate failure, or a late attempt that fails
-- ends the round **not finished** (DESIGN.md "Continuing an unfinished round"): its project, the
validator's fork, is kept and named in the result with the builder's own summary of what blocks
delivery (``submit``'s ``summary``) or, without one, the gate's stage and error. Nothing is charged;
the client may pay for a round that continues it (a claim with ``continuation``: its seed is the
unfinished project, its base the last delivered version or the brief, and the builder may start
over from the base). **Any other attempt that does not pass** -- not accepted in time, a copy, a
rejection -- goes to ANOTHER miner, **from scratch** (the brief or the seed only). Scoring: every
attempt that does not deliver (a timeout, a copy, a rejection, a gate failure) scores 0, at once.
Two rejections end the job **declined** (the client reads the messages, the brief is flagged for
review); four attempts without a worked one end it **didn't finish**. None is charged.

**A confirmed decline is neutral.** A job that ends declined with every substantive attempt a
rejection from ``SecondOpinion.coldkeys`` distinct coldkeys was rightly handed back: its rejections
are made void (:meth:`Ledger.void <.scoring.Ledger.void>`) -- out of every miner's record and weight
-- and taken out of the rejection counts (telemetry and :meth:`enforce`). A rejection whose job is
still open counts as a 0 (and a rejection) until the job ends; one another miner then delivered
stays a 0 and counts as overturned. The operator may void a job's rejections by hand
(:meth:`Desk.void`).

**Independent opinions.** "Nobody could do it" takes miners of different owners: a job a miner
rejected or failed goes next to a miner of ANOTHER coldkey (``SecondOpinion.wait_s`` later, any
other miner: its opinion then is not a second one). Rejections and failures end a job declined or
out of reach only when they come from ``SecondOpinion.coldkeys`` distinct coldkeys, so hotkeys of
one owner cannot end a hard job between them. The rejection telemetry is also summed per coldkey
(:meth:`enforce`).

**Concurrency.** The desk serves up to ``max_inflight`` jobs at once, one miner each. Every slow
platform call -- granting a job workspace, judging (freeze, fork, ``watt status``, export),
returning results, freezing a revoked miner's workspaces -- runs in a bounded worker pool, so
``tick`` never waits on one. The lease is renewed by its own heartbeat thread (:meth:`Desk.start`),
so a slow claim or a slow grant never lets a lease lapse.

**Durability.** With a :class:`~.store.Store` every mutation is one SQLite transaction (the ledger's
writes included). A restart reloads jobs, attempts, held failures, miners, admission, telemetry,
the copy window and the results still to send, then recovers what was in flight: a grant cut off
mid-call goes back to the queue (that job's grants to its miner closed first: the grant may
have been made with its answer lost), an attempt being worked keeps its workspace and its absolute
deadline, and an attempt being judged is judged again (its workspace is frozen; judging reads it).
A job that ends, however it ends, has its grants closed on the platform.

**Closing grants.** A close is job-scoped (the platform's ``close_job_grants``): one job's open
grants to one miner made by this operator, its live attempts here kept -- never another job's,
never another validator's. Only a platform that does not take one gets the whole-hotkey close,
and only while the miner holds no live work here (:meth:`Desk._sweep_grants`). A grant whose
answer was lost (a restart, a timeout) is remembered per miner; granted again, the platform
answers that workspace (``existing``) and it is used, never a second one.

**Refused grants.** A grant the platform refuses never loops: a refusal about the miner (its quota
of open job workspaces, its network) holds that miner off and the job goes to another; one about
the job backs that job off (30 s, doubling to 10 min), and one that can never succeed (a revision
whose seed is gone: ``seed_not_found``, or an older platform's bare 404) ends it "didn't finish"
after a few tries. Grants are bounded per minute, all
jobs together, so the judging keeps the key's headroom; refusals are logged once per kind, then
throttled (:meth:`Desk._grant_refused`).

**Abuse.** :meth:`enforce` (the daemon calls it every tick) disables a miner -- its open job
workspaces frozen on the platform, its admission dropped, its job sent to another miner unscored, no
job until the block lifts -- on what :class:`AbusePolicy` counts: copies, Watt suspensions (the
platform's ``agent_suspended``), failed entry tests, and the rejection pattern :meth:`telemetry`
flags. Each count acts once (a strike); a later strike doubles the block. The subnet owner's and the
validator's hotkeys are never disabled.

**Registration.** Only hotkeys registered on the subnet are keyed here or get a job
(:meth:`sync_registered`, after each metagraph read). A hotkey that deregisters is no longer keyed
here, its open job workspaces are frozen (the platform's operator route; retried until the platform
takes it), and it loses its admission and its job, which goes to another miner without scoring
anyone. The subnet owner's and the validator's own hotkeys never mine.

**Onboarding** (``key_approval="manual"``, the validator's default). A registered hotkey's own agent
key is taken here only once the operator approved it (:meth:`approve`); until then its asks are
recorded as pending (:class:`KeyRequest`, store namespace ``approval``). The operator may refuse a
request or revoke a miner (:meth:`revoke`: no longer keyed here, its open job workspaces frozen,
admission dropped, its job reassigned unscored). An approved key holder passes the entry test once
(:meth:`admission`) before any job or weight.

**Open lanes** (DESIGN.md section 14; ``lanes_open``, off by default, :meth:`Desk.set_lanes_open`).
Off, everything above holds. On, a miner's rating (:func:`.scoring.rating`) reads its lane each
time it is free: client jobs go to the **production lane** (:meth:`Desk._route_open`), and a free
miner of the **improvement lane** that polls ``work`` is served an **improvement job** -- a
delivered device a judge scored low, which the platform names (:meth:`Desk._improvement_ask`). An
improvement job is assigned to its miner alone, gated as any job, and never sent to another miner
here; the miner may reject its device, which counts for nothing. A try that passes the gate goes
to the improvement book (:mod:`.improvement`), which votes on it beside the delivered version and
offers only a result a level higher; the try's outcome is written when the platform answered
(:meth:`Desk._improvement_outcome`). The entry test is retired while the lanes are open, the launch
rule is off, and the weights are made over every eligible hotkey (:meth:`Desk.weighted`). The first
opening under the launch rule freezes the launch cohort and starts the weight ramp
(:meth:`Desk.set_weight_ramp`, :func:`.scoring.ramped`): the vector moves from equal among that
cohort to the formula over ``ramp_days``."""

from __future__ import annotations

import calendar
import contextlib
import json
import logging
import math
import random
import re
import secrets
import statistics
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from . import __version__
from .answers import answers_only, report_digest
from .answers import check as answers_check
from .platform import JOB_CLOSE_UNSUPPORTED, SEED_NOT_FOUND, PlatformError, RoleFrozenError
from .scoring import (
    CLIENT_SIGNALS,
    OFFER_SIGNALS,
    RAMP_DAYS,
    ROUTE_TOP,
    THRESHOLD,
    TRIAL_EVERY,
    JobOutcome,
    Ledger,
    lane_of,
    outcome_of,
    ramp_p,
    ramp_record,
    rating_of,
    record_of,
)
from .shadow import MOST_S, RUN_EXTRA_S, SPOT_ARG, SPOT_BUDGET_ARG, Shadow, musts_of, spot_budget
from .similarity import CopyCheck, CopyPolicy, Entry, fingerprint
from .size import run_counts
from .store import Store
from .style import check as style_check

SUSPENDED = "agent_suspended"
"""The platform's code for a miner Watt's telemetry suspended (no key lookup, no grant)."""
NOT_LINKED = "miner_not_linked"
"""The platform's code for a hotkey linked to no account there, or that no live agent key names:
the miner links it on the developer platform and creates an agent key naming it."""
JOB_DEADLINE_S = 360 * 60
"""the one deadline of every job, from its acceptance (the daemon's ``--job-deadline-min``);
there are no effort levels. A builder may submit sooner. Since 2026-12-16 (owner) it is the
builder's own time: wall time since the accept less the union of the times a Watt run of its
workspace was going or waiting (Watt's builder clock, read through the platform:
:meth:`Desk._read_clock`), so that heavy checks and a loaded host no longer eat it"""
JOB_CEILING_S = 24 * 3600
"""the wall-clock ceiling of every job from its acceptance, Watt's time included (owner
2026-12-16, the daemon's ``--job-ceiling-min``): past it the job ends as at its deadline, so a
client's wait stays bounded; the validator's own guard run is given up to it
(:meth:`Desk._gate_max_s`)"""
CLOCK_RECHECK_S = 60.0
"""past the builder deadline known so far, the builder clock is read again this often while a Watt
run goes or waits (the clock is paused), or after a read that failed"""
CLOCK_GIVE_UP_S = 900.0
"""a builder clock that cannot be read for this long past the deadline known so far: the attempt
is judged at that deadline, as before the clock"""
COMPUTE_BUDGET = "compute_budget"
"""Watt's code for a run refused, and the ``stopped`` of a run stopped, past the job's compute
budget (the platform's ``CADMIND_SUBNET_JOB_CPU_S``). The validator's copy is outside it (owner
2026-12-17: Watt gives a copy into the operator's account no budget), so the gate should never
see it; if it does, the gate fails as a timeout, never retried"""
ALIVE_S = 60.0
DONE_KEEP_MS = 7 * 24 * 3_600_000
"""how long a finished job stays queryable (and in the store)"""
VERDICTS_MAX = 10
"""verdicts told on one ``work`` answer, oldest first: the rest come on the polls after the miner
acknowledged these (:meth:`Desk.work`)"""
ACKED_MAX = 1000
"""verdict ids a miner's record keeps as acknowledged (of jobs the desk still holds)"""
CATEGORIES = ("not-allowed", "not-capable")
"""What an agent may reject a job as (:meth:`Desk.reject`)."""
SUBSTANTIVE = ("reject", "gate")
"""attempt kinds that are an opinion on the job (it cannot or should not be done)"""
NO_CHANGE = "no change"
"""how a round ends, and the kind of its one attempt, when the client's answers leave the design as
it was: the project at the seed's digest is handed back, uncharged, and nobody is scored"""
HOST_BLOCKED = "host_blocked"
"""how a round ends, the kind of its attempt and of its result, when the platform (the host, not
the design) refused a Watt run's result (Watt's ``host_refused``): the round ends "blocked by the
platform", its project kept, uncharged, uncounted, and nobody is scored
(:meth:`Desk._host_blocked`)"""
UNCOUNTED = (
    "dereg",
    "disabled",
    "revoked",
    "released",
    "stale",
    "ours",
    "lost",
    NO_CHANGE,
    HOST_BLOCKED,
)
"""attempt kinds that do not count toward a job's attempt cap and score nobody: the miner left the
subnet, was disabled for abuse, or had its key revoked by the operator while it held the job
(``dereg``, ``disabled``, ``revoked``); the first
assignment after a cancel was not accepted in time because the miner was still stopping the
cancelled job (``stale``); the validator could not judge it, on its own side (``ours``); the
platform took the job back when the validator's lease lapsed (``lost``: its miner may take it
again when it is claimed again); the client's answers changed nothing (``NO_CHANGE``); the platform
refused a Watt run's result for a reason of its own (``HOST_BLOCKED``)"""
REFUSED_DELIVERY = ("delivery_not_of_job", "delivery_digest_mismatch")
"""the platform's refusals of a delivered result whose provenance it cannot accept (the workspace
does not descend from the job's own grant, or is not at the digest the validator gated): a
security ALERT, never sent again, and the job's scores withdrawn -- the validator's side, not the
miner's (see :meth:`Desk._refused_delivery`)"""
REFUSED_BUILD = ("parts_dropped", "change_unfounded")
"""the platform's refusals of a delivered result for what the BUILDER did: an assembly round that
dropped a part it was given with the part's contract unchanged and no change request for it
(``parts_dropped``), or a change request whose failing check passes with the part imported
(``change_unfounded``). The builder's failure: its attempt fails (counted, scored 0), the job goes
to another miner from scratch, and the platform's words are in the miner's ``failures`` (see
:meth:`Desk._refused_build`)"""
IMPROVEMENT_ID = re.compile(r"^imp-[0-9a-f]{12}$")
"""an improvement try's id, made by the platform: the job's id here"""
IMPROVEMENT_ASK_S = 60.0
"""a miner the platform had no device for (or whose try is still being judged) is not asked for
again for this long"""
IMPROVEMENT_PAUSE_S = 600.0
"""a miner that let an improvement job's acceptance window pass is served none for this long; an
improvement job that got no workspace in this long is dropped (the platform frees its device)"""
NO_PRODUCTION_LOG_S = 600.0
"""lanes open, a client job waits for a production miner: said at most this often"""
FALLBACK_ALERT_S = 3600.0
PRODUCTION_SEEN_S = 600.0
"""lanes open: a production-rated miner counts as existing only if it polled within this long. One
that stopped polling does not make client jobs wait for it"""
"""lanes open and no approved miner has a production rating: client jobs go to the highest-rated
free approved miner, and the operator is alerted at most this often"""
OURS_BUSY = (
    "run_in_progress",
    "busy",
    "backoff",
    "account_agent_quota",
    "compute_limit_day",
    "rate_limited",
    "rate_limit_per_min",
    "account_rate_limited",
    "too_many_in_flight",
    "workspace_limit",
    "storage_limit",
    "operator_frozen",
    "operator_ceiling",
)
"""platform (or Watt) refusals of the VALIDATOR's own judging calls -- its key already running a
command, Watt busy, its rate, its quotas on the validator's own workspaces: our side, so the
judgement is retried, never counted against the miner"""
GATE_RUN_S = 1800.0
"""the least budget of one validator guard run (``watt report --mutate``): past its budget the
validator stops the run (freeing its lane for other judgements)"""
GATE_RUN_SCALE = 1.5
"""a design whose miner's own guard run took longer gets this many times that run's time
(:func:`_miner_run_s`): the validator's run draws its own mutants, so it builds some the miner's
did not, and its own queue and machine start are counted too"""
GATE_RUN_MAX_S = 10800.0
"""the most one validator guard run is given, however long the miner's own took: half the job's
deadline, so a slow design holds one of the validator's run lanes for three hours at most, and the
first run, the one longer run and the retries' back-off stay within ``JUDGE_GIVE_UP_S``"""
GATE_TRACE = ".watt/trace.jsonl"
"""Watt's own record of the runs on a project (one line per command: its digest, its arguments,
its wall time ``ms``), written by Watt alone and copied with a fork"""
GUARD_TIMEOUT = "guard_timeout"
"""The result's ``gate_code`` when the guard did not finish within the validator's time (its budget
at the most it gives, or Watt's own wall-clock stop): the platform does not start such a round
again by itself."""
JUDGE_MAX_RETRIES = 20
JUDGE_GIVE_UP_S = 6 * 3600.0
"""a judgement retried on our side this many times, or for this long since its first retry, ends the
job "didn't finish": not charged, nobody scored"""
RETRY_FIRST_S = 15.0
RETRY_BUSY_FIRST_S = 5.0
RETRY_MAX_S = 600.0
CANCEL_COOLOFF_S = 45.0
OUTBOX_RETRY_S = 10.0
OUTBOX_RETRY_MAX_S = 300.0
"""a result the platform did not take is sent again after this long, doubling with each refusal up
to the cap -- that job alone: the other results in the outbox go out meanwhile"""
OUTBOX_ALERT_AFTER_S = 900.0
OUTBOX_ALERT_EVERY_S = 1800.0
"""a result refused for this long is logged as an ALERT (its job and the platform's words), at most
this often per job"""
"""how long a miner whose job was cancelled gets no new job (time to stop its agent)"""
MINER_QUOTA = "miner_job_quota"
"""the platform's code for a grant refused because the miner holds its cap of open job workspaces"""
HOTKEY_NETWORK = "hotkey_network"
MINER_STORAGE = "agent_quota"
"""the platform's code (Watt's, passed through) for a grant refused because the miner's account is
at its ceiling of workspaces or bytes: the miner's, never the validator's rate (2026-12-16: read as
a rate, it paused every grant and the job was offered to that same full miner again and again)"""
MINER_REFUSALS = (MINER_QUOTA, SUSPENDED, NOT_LINKED, HOTKEY_NETWORK, MINER_STORAGE)
"""grant refusals about the MINER, not the job: the miner is held off (:data:`MINER_COOL_S`) and
the job goes to another miner on the next tick (:meth:`Desk._grant_refused`)"""
GRANT_RETRY_S = 30.0
GRANT_RETRY_MAX_S = 600.0
"""a job whose grant the platform refused for the job's (or the platform's) sake is not offered
again for this long, doubling with each refusal up to the cap"""
GRANT_PERMANENT_TRIES = 3
"""grants refused as never able to succeed -- a 400, 404 or 410 that is not about the miner (a
revision whose seed workspace is gone) -- before the job ends "didn't finish", nobody scored"""
WORKSPACE_BUSY = "workspace_busy"
"""Watt's code for a fork refused because a run that writes the source workspace is going on it (a
revision's grant forks the delivered workspace, which the platform may still be working on after
the delivery): a wait, never a refusal of the job (:meth:`Desk._grant_refusal`)"""
WORKSPACE_BUSY_WORDS = (
    "fork it when it has ended",
    "is still running on this workspace",
)
"""how the same refusal reads where it carries no code of its own (an older Watt answers a bare
400 with these words; a platform that maps Watt's 409 to ``busy`` keeps them)"""
GRANT_BUSY_RETRY_MAX_S = 120.0
"""a grant refused for a busy source workspace is offered again after :data:`GRANT_RETRY_S`,
doubling up to this cap (shorter than :data:`GRANT_RETRY_MAX_S`: the run it waits for ends in
minutes), until the job's own deadline (:data:`JOB_DEADLINE_S` from its claim)"""
MINER_COOL_S = 600.0
"""a miner the platform refused a grant for its own sake (its quota of open job workspaces, its
network) is offered no job for this long"""
GRANT_LOG_EVERY_S = 600.0
"""one log line per refusal kind (a job's, or a miner's, platform code) at its first refusal, then
at most this often, with the count since"""
GRANT_PER_MIN = 12
"""grant calls per minute, all jobs together (a token bucket of this size): the validator's
workspaces key has a per-minute rate on the platform, and its judging must keep headroom"""
GRANT_RATE_PAUSE_S = 60.0
"""a grant answered 429 for the validator's own rate (any 429 not about the miner): no grant at
all for this long"""
SWEEP_JOBS_MAX = 20
"""at a quota refusal, the most jobs whose grants to the miner one sweep closes (newest first)"""
SWEEP_RETRY_S = 30.0
"""a sweep of a miner's open job workspaces the platform did not take is asked again after this
long, doubling up to :data:`GRANT_RETRY_MAX_S`"""
KEY_APPROVAL = ("manual", "auto")
"""How a registered hotkey's agent key is taken here (:meth:`Desk.agent_key`): ``manual`` -- only
once the operator approved it (:meth:`Desk.approve`), its asks recorded as pending until then -- or
``auto``, any registered hotkey (the self-serve rule before 0.4.8)."""
PENDING_RETRY_S = 900
"""how long a miner whose key request is pending is told to wait before asking again"""
NOTE_MAX = 300
"""the miner's contact note on a key request, at most (characters)"""
REASON_MAX = 500
CLEAR_KINDS = ("gate", "timeout", "reject")
"""what :meth:`Desk.clear` voids unless told otherwise: the client-lane failures a miner can suffer
for the network's faults (a gate that was wrong, a deadline the network's own work ate, a brief that
had nothing to build)"""
CLEARABLE_KINDS = (*CLEAR_KINDS, "copy")
"""what it may be asked to void: a copy verdict too, only by name -- copying is the one failure
that is a miner's own"""
CLEARED_COUNTERS = (
    "rejected",
    "overturned",
    "copied",
    "failed",
    "not_finished",
    "suspensions",
    "admission_failed",
    "strikes",
)
"""the per-hotkey failure counters :meth:`Desk.clear` zeroes (with ``abuse_seen``): never
``assigned`` (work handed out, of which a failure ratio is taken -- with the failures at 0 it reads
0), ``delivered``, ``improved`` or ``improvements_accepted``"""
VOID_KINDS = ("reject", "copy", "gate")
"""what :meth:`Desk.void` voids of one named job: its rejections, its copy verdicts, or its gate
failures (a failure the platform caused, voided job by job)"""
CLEAR_MAX_HOTKEYS = 64
OVERRIDE_CHARGES = ("none", "meter")
"""the price of an operator's override delivery (docs/GATE-OVERRIDE.md): nothing, or what the job's
own meters had taken before they were refunded"""
OVERRIDE_OPEN = ("verify", "judging", "deliver")
"""an override's states the desk still works on; ``done``, ``refused`` and ``deliver-refused`` are
its ends"""
OVERRIDE_POLL_S = 60.0
"""how often an override's verification or vote is looked at again"""
OVERRIDE_RETRY_MAX_S = 1800.0
"""the longest wait before a platform call of an override is made again (our side: retried)"""
OVERRIDE_TRIES = 6
"""how many verifications that failed on the platform's side an override asks before it ends
refused"""
OVERRIDE_REFUSALS = (400, 403, 404, 409, 410, 422)
REJUDGE_OPEN = ("judging",)
"""a rejudge's state while the new vote is awaited; ``done`` and ``failed`` are its ends"""
REJUDGE_KEEP = 8
"""a job's earlier rejudges kept in its record (``earlier``), at most"""
FORCED_NO_DELIVERY = (
    "a forced override is never delivered: a design that does not verify clean is not handed to"
    " a client"
)
"""the platform's answers to an override call that are about the job, final: the override ends"""
"""an operator's reason for a refusal or a revocation, at most (characters)"""
PENDING_MESSAGE = (
    "Your request to mine with your agent key is on the waitlist for the subnet team's approval "
    "(your place in line: waitlist). Requests are approved in the order they arrived, one per "
    "coldkey. Ask again later with the same call: once approved, it answers. Then pass the entry "
    "test once (POST /v1/miners/admission) before any job or weight."
)
"""what a miner whose key request is pending reads (the validator's ``--pending-message-file``)"""


def _mode_unknown(why: str) -> bool:
    """Whether a `watt check` answer says its Watt does not take ``as_delivered`` at all: a
    workspace on a release from before the as-delivered check refuses the argument by name."""
    text = " ".join(str(why).split())
    return "`watt check` takes" in text and "as_delivered" in text and "; not [" in text


class _GateRetryError(Exception):
    """The validator's own guard run did not end on its own (still going, an error of the bench,
    stopped by something other than its limits): our side, so the judgement is retried."""


class _HostBlockedError(Exception):
    """A Watt run of the gate answered ``host_refused``: the platform refused the run's result for a
    reason that is the host's, not the design's. Never the miner's failure: the round ends blocked
    by the platform (:meth:`Desk._host_blocked`)."""


def host_refusal(run: Any) -> str:
    """Why a Watt run answer says the host refused its result ('' when it does not): the answer's
    ``host_refused`` (``{"code": "host_refused", "why": ...}``), or the same in its ``data``."""
    if not isinstance(run, Mapping):
        return ""
    data = run.get("data")
    for src in (run, data if isinstance(data, Mapping) else {}):
        said = src.get("host_refused")
        if isinstance(said, Mapping):
            why = " ".join(str(said.get("why") or "").split())[:500]
            return why or "the platform refused the run's result"
        if said is True:
            return "the platform refused the run's result"
    return ""


class _GateTimeoutError(Exception):
    """The validator's own guard run did not finish: past the budget it was given (``budget_s``,
    stopped by the validator), or stopped at Watt's own wall-clock limit (``wall``). It is run
    again only with a larger budget (:meth:`Desk._judge_once`): a run as slow as before would be
    stopped the same way."""

    def __init__(
        self, message: str, *, budget_s: float, wall: bool = False, limit: str = ""
    ) -> None:
        super().__init__(message)
        self.budget_s, self.wall = budget_s, wall
        self.limit = limit or ("wall" if wall else "budget")
        """what stopped it: ``budget`` (the validator's), ``wall`` (Watt's wall clock) or
        ``compute`` (the job's compute budget, never given more)"""


def _miner_run_s(trace: bytes, digest: str) -> float:
    """The longest whole guard run (``report`` or ``test`` with ``mutate``, no selection) that
    Watt's trace records on ``digest``, in seconds; 0 when it records none."""
    longest = 0.0
    for raw in trace.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(line, dict) or line.get("type", "cli") != "cli":
            continue
        args = line.get("args") if isinstance(line.get("args"), dict) else {}
        if (
            line.get("digest_after") != digest
            or line.get("command") not in ("report", "test")
            or str(args.get("mutate")).lower() != "true"
            or any(args.get(k) not in (None, "", "None", "[]") for k in ("k", "only", "part"))
        ):
            continue
        ms = line.get("ms")
        if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0:
            longest = max(longest, float(ms) / 1000)
    return longest


@dataclass(frozen=True)
class SecondOpinion:
    """When a job's failures stand as "nobody could do it" (DESIGN.md section 4)."""

    coldkeys: int = 2
    """distinct coldkeys whose rejections or gate failures end a job declined or out of reach, and
    that must have tried an undelivered job for its held failures to be dropped; 1 restores the
    per-hotkey rule"""
    wait_s: float = 1800.0
    """how long a job a miner rejected or failed waits for a miner of another coldkey before any
    other miner may take it"""


ENDINGS = {"declined": "declined", "out of reach": "out_of_reach", "not finished": "not_finished"}
"""the undelivered endings ``watch`` counts per coldkey (observability only)"""
WATCH_PAIRS = 20_000
"""copy comparisons kept for the hourly report (the oldest dropped past it, and counted)"""


def job_event(event: str, job: str, **fields: Any) -> str:
    """One structured log line for one job event: ``job-event`` and a JSON object (``event``,
    ``job``, then the fields that are set). Callers pass ids, kinds, categories and counts only --
    never a key, a brief or a message the client reads."""
    row: dict[str, Any] = {"event": event, "job": job}
    row.update({k: v for k, v in fields.items() if v is not None and v != ""})
    return "job-event " + json.dumps(row, separators=(",", ":"), default=str)


_NAMED_VERDICTS = ("unguarded", "unproven", "read", "excused")
"""The guard verdicts of a must that refuse it, in the order the verdict's words name them:
``unguarded`` (a survivor its tests missed), ``unproven`` (refused only by rules not about it,
W0825), ``read`` (its mutants only read by a measure) and ``excused`` (only harmless or equivalent
mutants reached it)."""


_STAGE_WORDS = {
    "none": "the design has errors",
    "check": "its checks pass, but no passing build or test is recorded on the handed-over design "
    "(an edit after its last build and test leaves none, as does a last run that failed)",
    "build": "the handed-over design builds, but no passing run of all its tests is recorded on it",
    "test": "its tests pass, but no clean mutation guard is recorded on the handed-over design",
}
"""What a stage means when ``watt status`` stops there: the furthest step Watt's own record (its
trace) shows passed on this exact digest. It measures what was recorded, not what the design could
do: a design edited after its last run has no record, whatever it would pass."""


def _record_words(status: Mapping[str, Any]) -> tuple[str, list[str], dict[str, Any]]:
    """What Watt's status adds to its stage, from its trace (a Watt from 2026-12 on; an older one
    says none of it): the design was edited after its last run (``not_run``), only a selection of
    its tests ran on it (``selected_only``), or the last whole run on it failed (``refused``: its
    command and codes, and the musts its guard caught). The words, the codes, the cause's fields."""
    gone = status.get("not_run")
    if isinstance(gone, Mapping) and gone.get("say"):
        return f"; Watt: {' '.join(str(gone['say']).split())[:200]}", [], {"edited": True}
    only = status.get("selected_only")
    if only:
        return f"; Watt: {' '.join(str(only).split())[:200]}", [], {"selected_only": True}
    refused = status.get("refused")
    if not isinstance(refused, Mapping):
        return "", [], {}
    command = " ".join(str(refused.get("command") or "run").split())[:40]
    codes = [str(c) for c in refused.get("codes") or [] if isinstance(c, str) and c][:8]
    musts = [str(m) for m in refused.get("musts") or [] if isinstance(m, str) and m][:8]
    verb = "refused" if "--mutate" in command else "failed"
    words = f"; its last {command} {verb}" + (f": {', '.join(codes)}" if codes else "")
    words += f" ({', '.join(f'R.{m}' for m in musts)})" if musts else ""
    return words, codes, {"refused": command}


def _not_deliverable(run: Mapping[str, Any], status: Mapping[str, Any]) -> dict[str, Any]:
    """Why the miner's own record is not deliverable, from the ``watt status`` run itself: its
    stage, and the codes of the errors it reports, with what the first of them found; then what
    Watt's record says beyond the stage (:func:`_record_words`): an edit after the last run, a
    selection only, or the codes of the last run that failed. All of it is what the miner's own
    ``watt status`` says, so nothing of the validator's guard is in it."""
    stage = str(status.get("stage") or "none")
    errors = [
        d
        for d in (run.get("data") or {}).get("diagnostics") or []
        if isinstance(d, Mapping) and d.get("severity") == "error" and d.get("code")
    ]
    codes = sorted({str(d["code"]) for d in errors})
    words = _STAGE_WORDS.get(stage, f"it stopped at stage {stage}")
    if codes:
        words += f": {', '.join(codes[:8])}"
        found = " ".join(str(errors[0].get("found") or "").split())
        words += f" ({found[:200]})" if found else ""
    more, recorded, cause = _record_words(status) if stage != "none" else ("", [], {})
    words += more
    codes += [c for c in recorded if c not in codes]
    return {"error": words, "cause": {"stage": stage, "codes": codes[:8], **cause}}


def _not_reproduced(unproven: Mapping[str, Any]) -> dict[str, Any]:
    """The verdict of a record that was not deliverable when the miner reported a host refusal the
    validator's own run did not meet: the record's own verdict, saying so."""
    said = str(unproven.get("error") or "the design is not deliverable")
    return {
        **unproven,
        "error": said + "; the platform refusal the builder reported did not recur on the "
        "validator's own guard run",
    }


def _status_of(run: Mapping[str, Any]) -> dict[str, Any]:
    return dict(((run.get("data") or {}).get("status")) or {})


def _full_draw(status: Mapping[str, Any]) -> bool:
    """Whether a status's guard record is a full guard: every mutant built, in the digest's order
    (``seed digest``, ``sampled N of N``), or a record from before the guard sampled (no draw
    named). A full guard has no draw to re-roll: the validator's own run of it reads the same
    mutants with the same tests, so it repeats the verdict (owner 2026-11-14: the validator no
    longer runs it). The record is the platform's: a miner cannot write ``verify/`` and its code
    runs confined, opening no file (Watt's ``wattrt.confine``)."""
    if "guard_draw" not in status:
        return False
    draw = status.get("guard_draw")
    if draw is None:
        return True
    if not isinstance(draw, dict):
        return False
    n = draw.get("sampled")
    return (
        draw.get("seed") == "digest"
        and isinstance(n, list | tuple)
        and len(n) == 2
        and n[0] == n[1]
    )


def _spot_draw(status: Mapping[str, Any]) -> str:
    """The draw's name when a status's record is a spot check's (``guard_draw.kind`` is ``spot``),
    '' for a guard's record or none. Some Watt releases take a clean ``watt test --spot`` in place
    of the mutation guard and record it so: Watt's status says which kind it holds, and the gate
    goes by that alone."""
    draw = status.get("guard_draw")
    if not isinstance(draw, Mapping) or draw.get("kind") != "spot":
        return ""
    return str(draw.get("seed") or "unnamed")


GUARD_REPLACED = "the spot check replaces the mutation guard"
"""Watt's words when a release that takes the spot check is asked for the mutation guard"""
SPOT_RUNNING = "run"
"""``Attempt.gate_spot`` until the validator's own spot check passed"""


REPORT_FOUND = 3
"""how many of a failed gate run's errors its verdict quotes (what each found, shortened)"""


def _run_errors(data: Any) -> tuple[list[str], str]:
    """The errors a failed gate run reports (its ``diagnostics`` of severity ``error``): their
    codes, and what the first few found (code, then the line, each cut short), for the verdict's
    words. Watt's own words only; empty when it reports none."""
    diags = data.get("diagnostics") if isinstance(data, Mapping) else None
    errors = [
        d
        for d in diags or []
        if isinstance(d, Mapping) and d.get("severity") == "error" and d.get("code")
    ]
    codes = sorted({str(d["code"]) for d in errors})
    said: list[str] = []
    for d in errors:
        found = " ".join(str(d.get("found") or "").split())
        line = f"{d['code']} {found[:160]}".strip()
        if line not in said:
            said.append(line)
        if len(said) >= REPORT_FOUND:
            break
    more = len(errors) - len(said)
    words = "; ".join(said) + (f"; and {more} more" if more > 0 else "")
    return codes, words


def _guard_replaced(run: Mapping[str, Any]) -> bool:
    """Whether Watt refused the mutation guard because its release takes the spot check instead."""
    return not run.get("ok") and GUARD_REPLACED in _run_errors(run.get("data"))[1]


def _survivors(guard: Any) -> str:
    """The must requirements a refused guard run names unguarded, unproven, read or excused, for the
    verdict's words: the unguarded ones from its ``survivors``, every one from its per-requirement
    ``requirements`` verdicts (a guard older than those carries only ``survivors``). The words only
    name the musts; the refusal itself is the run's, never this."""
    if not isinstance(guard, dict):
        return ""
    named: dict[str, set[str]] = {k: set() for k in _NAMED_VERDICTS}
    for s in guard.get("survivors") or []:
        if isinstance(s, dict):
            named["unguarded"].update(str(r) for r in s.get("requirements") or [])
    for v in guard.get("requirements") or []:
        if isinstance(v, dict) and v.get("status") in named and v.get("requirement"):
            named[str(v["status"])].add(str(v["requirement"]))
    words = [
        f"{k} {', '.join('R.' + r for r in sorted(named[k]))}" for k in _NAMED_VERDICTS if named[k]
    ]
    return f": {'; '.join(words)}" if words else ""


@dataclass(frozen=True)
class AbusePolicy:
    """When :meth:`Desk.enforce` disables a miner (DESIGN.md sections 4 and 11). A count of 0 (or
    ``rejections=False``) turns that rule off."""

    copies: int = 2
    """outputs judged copies of another hotkey's"""
    suspensions: int = 1
    """Watt's telemetry suspended the miner's key (subset violations, secrecy refusals, quotas)"""
    admission_failures: int = 3
    """entry tests that did not pass the gate (one a day at most)"""
    rejections: bool = True
    """the rejection telemetry's flag: ``rejections_min`` rejections at over ``rejection_ratio``
    times the fleet's rate, or ``overturned`` rejections a miner of another coldkey then passed
    (:meth:`Desk._overturns`)"""
    rejections_min: int = 5
    rejection_ratio: float = 2.0
    overturned: int = 3
    disable_s: float = 86_400.0
    """the first block; each later strike doubles it, up to ``max_disable_s``"""
    max_disable_s: float = 30 * 86_400.0


def _ratio_fires(pol: AbusePolicy, rejected: int, assigned: int, fleet: float) -> bool:
    """The rejection-ratio rule on counts since a strike (``fleet``: the fleet's rate)."""
    return (
        rejected >= pol.rejections_min
        and assigned > 0
        and rejected / assigned > pol.rejection_ratio * fleet
    )


class Platform(Protocol):
    """What the desk uses of :class:`~.platform.OperatorClient` (the contract lives there)."""

    def miner_key(self, hotkey: str) -> dict[str, Any]: ...
    def close_grants(self, hotkey: str) -> dict[str, Any]: ...
    def close_job_grants(
        self, hotkey: str, job: str, keep: Iterable[str] = ()
    ) -> dict[str, Any]: ...
    def grant(
        self, hotkey: str, *, brief: str = "", seed: str = "", name: str = "job", **kw: Any
    ) -> str: ...
    def grant_continuation(
        self, hotkey: str, *, seed: str, base: str = "", name: str = "job"
    ) -> tuple[str, str]: ...
    def freeze(self, ws: str) -> dict[str, Any]: ...
    def fork(self, ws: str) -> str: ...
    def run(
        self,
        ws: str,
        command: str,
        args: Any = None,
        *,
        budget_s: float = 1800.0,
        on_run: Callable[[str], None] | None = None,
        stop: threading.Event | None = None,
    ) -> dict[str, Any]: ...
    def attach(
        self, run: str, *, budget_s: float = 1800.0, stop: threading.Event | None = None
    ) -> dict[str, Any]: ...
    def cancel_run(self, run: str) -> None: ...
    def export(self, ws: str) -> bytes: ...
    def raw(self, ws: str, path: str) -> bytes: ...
    def delete(self, ws: str) -> None: ...
    def claim(self) -> dict[str, Any] | None: ...
    def lease(self, jobs: list[str], working: list[str] | None = None) -> dict[str, Any]: ...
    def claimed(self) -> list[dict[str, Any]]: ...
    def complete(self, job: str, result: dict[str, Any]) -> Any: ...
    # improvement jobs (:mod:`.improvement`)
    def improvement_next(self, hotkey: str) -> dict[str, Any]: ...
    def override(self, job: str, body: Mapping[str, Any]) -> dict[str, Any]: ...
    def rejudge(self, job: str, body: Mapping[str, Any]) -> dict[str, Any]: ...
    def grant_improvement(self, hotkey: str, try_id: str) -> tuple[str, str]: ...


SYNC_S = 300.0
"""how often the validator re-reads the metagraph by default (the daemon's ``--sync-s``)"""


def not_registered_message(sync_s: float = SYNC_S) -> str:
    """The refusal of a hotkey the validator's last metagraph read did not hold. A hotkey
    registered moments ago gets it too, until the next read: the words say when to try again
    (``not registered`` stays in them, which the reference miners read as "wait and retry")."""
    minutes = max(1, -(-int(sync_s) // 60))
    return (
        "hotkey is not registered on the subnet (the validator re-reads the chain every "
        f"{minutes} minute{'s' if minutes > 1 else ''}: "
        "if you registered just now, retry after that)"
    )


HOLD_MESSAGE = (
    "the subnet is on hold: no client job is given out and no weight is set yet (the miners' "
    "emission is burned). Your approval and admission are kept; ask again later -- the "
    "reference miner does so by itself"
)
"""What a miner reads while the operator holds the subnet (``Desk.hold``)."""


class DeskError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "") -> None:
        super().__init__(message)
        self.status, self.code = status, code
        """``code``: a refusal a miner's program acts on, named in the answer beside ``error``"""


@dataclass
class Attempt:
    hotkey: str
    workspace: str
    assigned_ms: int
    accept_by_ms: int
    accepted_ms: int = 0
    deadline_ms: int = 0
    submitted_ms: int = 0
    digest: str = ""
    outcome: str = ""
    """'' while open; then why it ended, in words"""
    kind: str = ""
    """'' while open; pass | reject | gate | timeout | copy"""
    category: str = ""
    message: str = ""
    """a rejection's category (not-allowed | not-capable) and the agent's message to
    the client"""
    fork: str = ""
    """the validator's fork being gated, kept across a judgement retried on our side (its guard
    outcomes and build are reused, and no second fork is made)"""
    gate_run: str = ""
    """the validator's own guard run on the fork, while it runs (stopped on a cancel); a judgement
    retried on our side (a failed poll, a restart) takes this run up again instead of starting
    another"""
    gate_digest: str = ""
    """the digest the miner's record said deliverable when ``gate_run`` was started (a run taken up
    again is checked against it: the fork's status cannot be read while the run holds the fork)"""
    gate_started_ms: int = 0
    """when ``gate_run`` started: a run taken up again keeps what is left of its budget"""
    gate_spot: str = ""
    """a miner's record that is a spot check: ``run`` until the validator's own spot check passed,
    then that check's draw (the delivery's files are made next); '' for a guard's record"""
    gate_timeouts: int = 0
    """how many of the validator's guard runs on this attempt did not finish: stopped by the
    validator at their budget, by Watt at its wall clock, or at the job's compute budget (each
    also a ``gate-timeout`` event)"""
    gate_budget_s: float = 0.0
    """the budget the validator's guard run on this attempt is given (0: not set yet): the least
    budget, or more for a design whose miner's own run was long, or the most after a run that did
    not finish in less"""
    retries: int = 0
    """judgements retried on our side"""
    last_retry: str = ""
    """why the last judgement was retried on our side (kept when the attempt is then judged)"""
    first_retry_ms: int = 0
    reference: str = ""
    """a continuation's base, a read-only workspace the platform granted beside this one (the last
    delivered version), from which the builder may start over; '' when the base is the brief"""
    summary: str = ""
    """the builder's own words on what blocks delivery, given with its submit (optional)"""
    setup: str = ""
    """the miner's own label for the setup it built this attempt with (its model, its prompt),
    given with its submit (optional): a free label, kept with the attempt"""
    host_refused: str = ""
    """the miner's report, with its submit, that the platform refused its Watt runs' results (the
    run answers' ``host_refused`` why): the validator's own guard run reproduces it, or the claim
    counts for nothing (:meth:`Desk._gate`)"""
    clock_before_ms: int = 0
    clock_set_ms: int = 0
    """the miner's wait clock before and after its submit moved it: a round blocked by the platform
    puts it back (:meth:`Desk._host_blocked`)"""


@dataclass
class Job:
    job: str
    brief: str
    privacy: str = "public"
    seed: str = ""
    prefer: str = ""
    exclude: list[str] = field(default_factory=list)
    state: str = "queued"
    attempts: list[Attempt] = field(default_factory=list)
    created_ms: int = 0
    result: dict[str, Any] = field(default_factory=dict)
    kind: str = "client"
    """client | admission (one miner's entry test: assigned to it alone, never scored) |
    improvement (a miner's try at improving a delivered device: assigned to it alone, its id the
    platform's try id, :mod:`.improvement`)"""
    target: str = ""
    queued_ms: int = 0
    no_questions: bool = False
    """the client asked not to be asked questions (an API job always does): the builder decides
    every would-be question itself, and the gate refuses a delivery with a client decision open"""
    subprojects: bool | None = None
    """whether the client allows splitting the device into sub-projects (the platform's
    ``subprojects``); None when the platform did not say. The workspace's brief/job.toml carries it,
    and Watt refuses a sub-project when it is false (W0233), so the gate's ``watt status`` does"""
    continuation: dict[str, Any] = field(default_factory=dict)
    """a round that continues an unfinished one (DESIGN.md "Continuing an unfinished round"): its
    seed is the unfinished project and ``base`` the operator's workspace of the project's last
    delivered version ('' when there is none: the base is the brief). Empty on every other job."""
    style: dict[str, Any] = field(default_factory=dict)
    """a style round (cadmind-watt ADR-020): ``baseline``, the settled contract the round began
    from, as the platform's ``watt style begin`` answered it; the gate refuses a delivery that did
    not keep it (:mod:`.style`). Empty on every other job."""
    calibration: dict[str, Any] = field(default_factory=dict)
    """the operator's calibration tag of the job (the claim's ``calibration``: ``{set, id,
    generator, ...}``, e.g. a canary), kept for the archive and the operator's analysis. Never in
    the miner's ``work``: a builder cannot tell a canary from a client's job. Empty on most jobs."""
    credit: list[dict[str, str]] = field(default_factory=list)
    """a remix's original miners, from the claim (:func:`_credit_of`): ``{job, hotkey}``, each the
    delivered round of the original that miner built. Never in the miner's ``work``; recorded with
    the job, never scored. Empty on most jobs."""
    lineage: list[str] = field(default_factory=list)
    """the project's earlier versions, from the claim (:func:`_lineage_of`): the platform's job ids
    of every round before this one (its ``parent_job_id`` chain, nearest first). The copy check
    never compares this job's output with theirs: a round may rebuild what an earlier version had
    (a client undoing a change), and those versions are in its seed's history. Empty on most jobs
    (and on jobs stored before it)."""
    priority: bool = False
    """the claim's ``priority`` (the platform's word on the client's plan): with the lanes open
    the job goes to the best-rated free production miner, outside the one-in-five rule. Stored
    always, read only while the lanes are open."""
    improvement: dict[str, Any] = field(default_factory=dict)
    """an improvement job's ``device`` (the platform's job id of the delivered version it
    improves), ``level`` (the judge's level of that version, or None) and ``notes`` (what the
    judge said of it: ``{lines, nudges}``). Empty on every other job."""
    granting: str = ""
    """the hotkey a grant is being made for while the job is ``assigning`` ('' otherwise): after a
    restart that cut the grant off, that miner's open job workspaces are swept
    (:meth:`Desk._recover`)"""
    closed: bool = False
    """the job ended and every workspace granted for it was frozen on the platform
    (:meth:`Desk._close_ended`)"""

    @property
    def current(self) -> Attempt | None:
        return (
            self.attempts[-1] if self.attempts and self.state in ("assigned", "working") else None
        )


def _style_of(value: Any) -> dict[str, Any]:
    """A claim's ``style`` (a style round's baseline), kept when it names a contract."""
    if not isinstance(value, Mapping):
        return {}
    baseline = value.get("baseline")
    if not isinstance(baseline, Mapping) or not baseline.get("contract"):
        return {}
    return {"baseline": dict(baseline)}


CREDIT_MAX = 64
"""the most original miners a claim's ``remix_credit`` may name: more is no project's history"""
HOTKEY = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{46,48}$")


def _credit_of(value: Any) -> list[dict[str, str]]:
    """A claim's ``remix_credit``, each entry checked: a delivered job of the original and the
    hotkey that built it. Anything else is dropped; a list past :data:`CREDIT_MAX` is dropped whole.
    Only the platform's claim reaches this, over the queue key: no miner or client writes it."""
    if not isinstance(value, list) or len(value) > CREDIT_MAX:
        return []
    out: list[dict[str, str]] = []
    for entry in value:
        if not isinstance(entry, Mapping):
            continue
        job, hotkey = entry.get("job"), entry.get("hotkey")
        good = isinstance(hotkey, str) and HOTKEY.match(hotkey)
        if isinstance(job, str) and job and len(job) <= 80 and good:
            out.append({"job": job, "hotkey": hotkey})
    return out


LINEAGE_MAX = 64
"""the most earlier versions a claim's ``lineage`` may name: more is no project's history"""


def _lineage_of(value: Any) -> list[str]:
    """A claim's ``lineage``: a list of job ids (short non-empty strings; anything else in it is
    dropped), dropped whole past :data:`LINEAGE_MAX`. Only the platform's claim reaches this, over
    the queue key: no miner or client writes it."""
    if not isinstance(value, list) or len(value) > LINEAGE_MAX:
        return []
    out: list[str] = []
    for job in value:
        if isinstance(job, str) and job and len(job) <= 80 and job not in out:
            out.append(job)
    return out


def is_revision(job: Job) -> bool:
    """Whether a client round changes a delivered version (its size is 1, DESIGN.md section 5):
    a continuation whose base is a delivered version, or any other round from a seed -- a later
    round of a delivered project, a style round, a re-run of one. A first round, its re-run (from
    the brief) and a continuation of an unfinished first round (its base: the brief) are not."""
    if job.continuation:
        return bool(job.continuation.get("base"))
    return bool(job.seed)


def calibration_brief(tag: Mapping[str, Any]) -> str:
    """A calibration brief's key, ``<set>/<id>`` from the claim's ``calibration`` tag (the
    operator's, never a miner's or a client's); '' when the tag does not name both. Every build
    of one brief shares its median size."""
    got = [str(tag.get(k) or "").strip() for k in ("set", "id")] if tag else []
    return "/".join(got)[:200] if len(got) == 2 and all(got) else ""


CALIBRATION_MAX = 2000
"""the longest calibration tag kept (its JSON, characters)"""


def _calibration_of(value: Any) -> dict[str, Any]:
    """A claim's ``calibration`` tag: an object of short scalars, kept when its JSON is small;
    anything else is dropped (the tag is analytics, never a reason to refuse a job)."""
    if not isinstance(value, Mapping):
        return {}
    out = {
        str(k)[:40]: v if not isinstance(v, str) else v[:200]
        for k, v in value.items()
        if isinstance(v, (str, int, float, bool)) or v is None
    }
    try:
        text = json.dumps(out, sort_keys=True)
    except (TypeError, ValueError):
        return {}
    return out if len(text) <= CALIBRATION_MAX else {}


def _continuation_of(value: Any) -> dict[str, Any]:
    """A claim's ``continuation`` (a round continuing an unfinished one): ``{"base": ws}``, the base
    '' when the project has no delivered version. Empty when the claim carries none."""
    if not isinstance(value, Mapping):
        return {}
    return {"base": str(value.get("base") or "")[:100]}


SUMMARY_MAX = 2000
"""the longest builder summary kept (characters, whitespace collapsed)"""


def _gate_summary(kind: str, verdict: Mapping[str, Any]) -> str:
    """What blocks delivery, in a sentence, when the builder said nothing: Watt's stage and the
    gate's error, as the validator read them."""
    stage = str(verdict.get("stage") or "")
    error = " ".join(str(verdict.get("error") or "").split())
    if stage == "unchanged":
        return f"{error[:1].upper()}{error[1:]}."
    head = (
        "The builder's time ran out before the project passed Watt's checks"
        if kind == "timeout"
        else "The project the builder handed over did not pass Watt's checks"
    )
    where = f" (it stopped at Watt's {stage} stage)" if stage and stage != "none" else ""
    detail = error[:1200]
    return f"{head}{where}." + (f" {detail[:1].upper()}{detail[1:]}" if detail else "")


def _flag(value: object) -> bool | None:
    """A platform boolean the job may not carry: True or False as sent, None otherwise."""
    return value if isinstance(value, bool) else None


def _origins(seed: str, start: str, seeded: bytes, started: bytes) -> list[str]:
    """What a round started from, for the copy check (:attr:`.similarity.Entry.origins`): its seed
    workspace and a continuation's base, and the design digest each one's export states (the same
    version kept under another workspace is the same start). Empty for a job from the brief."""
    out = [f"ws:{seed}" if seed else "", f"ws:{start}" if start else ""]
    for export in (seeded, started):
        d = report_digest(export) if export else ""
        out.append(f"digest:{d}" if d else "")
    return sorted({o for o in out if o})


def _hotkey(m: Miner) -> str:
    return m.hotkey


def _top(pool: list[Miner], value: Callable[[Miner], float], n: int = ROUTE_TOP) -> list[Miner]:
    """The ``n`` miners of ``pool`` with the highest ``value``, and every miner tied with the
    ``n``-th's value: the router's top (:data:`.scoring.ROUTE_TOP`)."""
    if len(pool) <= n:
        return list(pool)
    cut = sorted((value(m) for m in pool), reverse=True)[n - 1]
    return [m for m in pool if value(m) >= cut]


def _job_from(row: Mapping[str, Any]) -> Job:
    # older records carry an effort, and held failures (``pending``): both are gone
    r = {k: v for k, v in row.items() if k not in ("effort", "pending", "practice")}
    r["attempts"] = [Attempt(**a) for a in r.get("attempts") or []]
    if r.get("kind") == "practice":
        # a practice job an older release stored: practice is retired, nothing of it is run
        r["state"] = "done"
    if "closed" not in r and r.get("state") == "done":
        r["closed"] = True  # ended before the close at the end: not swept again
    return Job(**r)


@dataclass
class Miner:
    hotkey: str
    key_id: str = ""
    """the id of the agent key the platform had for this hotkey when the validator last looked it
    up (:meth:`Desk.agent_key`); '' until then, and again once the miner is disabled, revoked or
    deregistered. The key and its secret are the miner's own"""
    last_seen_ms: int = 0
    job: str = ""
    blocked_until_ms: int = 0
    admitted: bool = False
    admission_ms: int = 0
    cancelled_job: str = ""
    """its last job, cancelled by the client: said on ``work`` until it accepts another job"""
    cancelled_ms: int = 0
    after_cancel: bool = False
    """its next assignment is the first since a cancel: not accepting it in time scores nothing"""
    free_ms: int = 0
    """its wait clock: when its last client job's assignment ended (its submit, its hand-back, or
    the job's end); 0 before its first. The router gives the next job to the available miner whose
    clock is oldest (:meth:`Desk.route`)."""
    admitted_when_blocked: bool = False
    """it was admitted when its last block took the admission away (:meth:`Desk.unblock` may give
    it back)"""
    acked: list[str] = field(default_factory=list)
    """the verdict ids (``{job}/{verdict}``) the miner acknowledged on ``work``: not told again
    (:meth:`Desk.work`); only ids of jobs the desk still holds, at most :data:`ACKED_MAX`"""


@dataclass
class KeyRequest:
    """A hotkey's standing for its agent key under manual approval (``key_approval="manual"``): its
    asks, recorded while pending, and the operator's decision. Persisted (store namespace
    ``approval``, one row per hotkey)."""

    hotkey: str
    state: str = "pending"
    """pending | approved | refused | revoked"""
    coldkey: str = ""
    """its coldkey at its last ask (from the metagraph; '' when unknown)"""
    first_ms: int = 0
    last_ms: int = 0
    """its first and last ask"""
    asks: int = 0
    ip: str = ""
    """the client address of its last ask"""
    note: str = ""
    """the miner's own contact or note, from its last ask that gave one"""
    decided_ms: int = 0
    reason: str = ""
    """a refusal's or a revocation's reason, said to the miner on its next ask"""
    approved_coldkey: str = ""
    """the coldkey the approval was given to: a hotkey under another coldkey asks anew"""
    by: str = ""
    """who decided: operator ('' while pending)"""


def _clean(text: Any, limit: int) -> str:
    """One line of printable text, at most ``limit`` characters (a note or a reason)."""
    words = " ".join(str(text or "").split())
    return "".join(ch for ch in words if ch.isprintable())[:limit]


ADMISSION_BRIEF = """A small stand that holds a phone upright on a desk, in portrait or in
landscape, with a way through for its charging cable. It must not tip over when the phone is
tapped, and the phone must come out with one hand.

## From CADmind, not the client: the entry test

This is the entry test to the einstein subnet. There is no client: nobody answers questions,
so decide every open question yourself and record each decision with its reason. Choose the sizes,
the material and the way it is made, and state where each figure comes from. Make the project
deliverable -- `watt status` deliverable, every must proven -- and submit it before the deadline.
The validator then judges it as it judges a client's job. The test is not scored.
"""


class Desk:
    def __init__(
        self,
        platform: Platform,
        ledger: Ledger,
        *,
        registered: Callable[[], Iterable[str]],
        accept_s: float = 120.0,
        admission_brief: str = ADMISSION_BRIEF,
        key_approval: str = "auto",
        pending_message: str = PENDING_MESSAGE,
        deadline_s: int = JOB_DEADLINE_S,
        ceiling_s: int = JOB_CEILING_S,
        max_attempts: int = 4,
        max_inflight: int = 8,
        lease_every_s: float = 30.0,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.time,
        store: Store | None = None,
        workers: int = 0,
        excluded: Iterable[str] = (),
        abuse: AbusePolicy | None = None,
        log: Callable[[str], None] | None = None,
        coldkeys: Callable[[], Mapping[str, str]] | None = None,
        copy_policy: CopyPolicy | None = None,
        copy_corpus: frozenset[bytes] = frozenset(),
        second_opinion: SecondOpinion | None = None,
        cancel_cooloff_s: float = CANCEL_COOLOFF_S,
        gate_run_s: float = GATE_RUN_S,
        gate_run_max_s: float = GATE_RUN_MAX_S,
        judge_max_retries: int = JUDGE_MAX_RETRIES,
        judge_give_up_s: float = JUDGE_GIVE_UP_S,
        on_delivered: Callable[[str, str], None] | None = None,
        archive: Any = None,
        judge: Callable[[], Mapping[str, Any]] | None = None,
        lanes_open: bool = False,
        sync_s: float = SYNC_S,
        grant_per_min: int = GRANT_PER_MIN,
        shadow_spot: bool = False,
    ) -> None:
        from .improvement import ImprovementBook  # noqa: PLC0415 -- it reads votes

        self.platform, self.ledger, self.registered = platform, ledger, registered
        self.sync_s = sync_s
        """the metagraph re-read interval, said in a not-registered refusal"""
        self.improvement_book = ImprovementBook(
            platform, store=store, clock=clock, log=log, on_outcome=self._improvement_outcome
        )
        """the improvement records, their votes and reports (:mod:`.improvement`); the daemon
        gives it the reviewer and runs its steps"""
        self._improvement_asking: set[str] = set()
        """hotkeys whose next device is being asked for on the platform"""
        self._improvement_wait: dict[str, int] = {}
        """per hotkey, when it may be asked a device for again (the platform had none, its last
        try is still being judged, or it let an acceptance window pass)"""
        self._said_at: dict[str, int] = {}
        """per throttled log line, when it was last said"""
        self.on_delivered = on_delivered
        self.reviewer: Any = None
        """the reviewer (:class:`.votes.Reviewer`), set by the daemon when the validator votes: an
        operator's gate override is judged by it (:meth:`override`)"""
        self.overrides: dict[str, dict[str, Any]] = {}
        """job -> the operator's gate override of it (:meth:`override`; persisted, never removed)"""
        self._overriding: set[str] = set()
        self.rejudges: dict[str, dict[str, Any]] = {}
        """job -> the operator's rejudge of it (:meth:`rejudge`; persisted, never removed)"""
        self._rejudging: set[str] = set()
        self.archive = archive
        """the calibration archive (:class:`.archive.Archive`): each job's row as it ended and as
        the store lets it go; None keeps none"""
        self.judge = judge
        """the judge the deliveries are voted under (:meth:`.votes.Reviewer.judge`), for the
        versions a result names; None when nothing votes"""
        """told (job, builder's hotkey) once the platform took a delivered, charged result: the
        reviewer's queue (:mod:`.votes`)"""
        self.cancel_cooloff_s, self.gate_run_s = cancel_cooloff_s, gate_run_s
        self._full_refused = False
        """the platform or bench refused the gate's ``full`` once: not asked again (`_guard_run`)"""
        self.gate_run_max_s = max(gate_run_s, gate_run_max_s)
        """the most one guard run is given (:meth:`_gate_budget`); never less than ``gate_run_s``"""
        self.judge_max_retries, self.judge_give_up_s = judge_max_retries, judge_give_up_s
        self._gate_stop: dict[str, threading.Event] = {}
        """per job being judged: set to stop its guard run (a cancel)"""
        self.abuse = abuse or AbusePolicy()
        self.coldkeys = coldkeys or dict
        """hotkey -> coldkey, from the last metagraph read (a hotkey with none is its own)"""
        self.second_opinion = second_opinion or SecondOpinion()
        self.log = log or (lambda _line: None)
        self.admission_brief = admission_brief
        self.accept_s, self.deadline_s = accept_s, int(deadline_s)
        if self.deadline_s <= 0:
            raise ValueError("deadline_s must be positive")
        self.ceiling_s = max(self.deadline_s, int(ceiling_s))
        """the wall-clock ceiling from the accept (:data:`JOB_CEILING_S`), never under the
        deadline"""
        self._clock_asking: set[str] = set()
        """jobs whose builder clock is being read now (:meth:`_read_clock`)"""
        self._clock_next: dict[str, int] = {}
        """per job: no new clock read before this (ms)"""
        self._clock_failed: dict[str, int] = {}
        """per job: when its clock reads began to fail (ms)"""
        self._clock_said: dict[str, tuple[str, str]] = {}
        """per job: (workspace, ``past`` | ``none``): its last read confirmed its deadline passed,
        or it has no clock (an older platform or Watt; today's deadline then stands)"""
        if key_approval not in KEY_APPROVAL:
            raise ValueError(f"key_approval is one of {KEY_APPROVAL}")
        self.key_approval = key_approval
        message = " ".join(str(pending_message or "").split())[:2000]
        self.pending_message = message or PENDING_MESSAGE
        self.launch_equal = False
        """the launch rule (equal weight per admitted hotkey) is on: set and saved by the daemon's
        ``--launch-equal on|off`` or the operator's route (:meth:`set_launch_equal`), and kept
        across restarts otherwise"""
        self.launch_saved = False
        """whether the state held a launch switch when this desk loaded it"""
        self.lanes_open = bool(lanes_open)
        """the lanes are open (DESIGN.md "Open lanes"): client jobs go to the production lane by
        rating, improvement jobs are served to the others, the entry test is retired and the
        launch rule is off. Set and saved by the daemon's ``--lanes-open on|off`` or the
        operator's route (:meth:`set_lanes_open`), and kept across restarts otherwise. Off: the
        router, the entry test and the weights' list are as before."""
        self.lanes_saved = False
        """whether the state held a lanes switch when this desk loaded it"""
        self.ramp_days = RAMP_DAYS
        """the weight ramp's length in days (DESIGN.md section 14, "The weight ramp"): set and
        saved by the daemon's ``--weight-ramp-days`` or the operator's route
        (:meth:`set_weight_ramp`), and kept across restarts otherwise; 0 makes the formula
        apply at once"""
        self.ramp_from_ms: int | None = None
        """when the lanes first opened under the launch rule: the ramp's start (persisted). None:
        no ramp was ever started (or the operator restarted it, lanes closed)"""
        self.ramp_cohort: list[str] = []
        """the hotkeys the launch rule weighted when the lanes opened, frozen: the only ones the
        ramp's equal part is shared among (persisted)"""
        self.ramp_ended_ms: int | None = None
        """when the operator ended the ramp: the formula alone from then on (persisted)"""
        self.ramp_saved = False
        """whether the state held a ramp length when this desk loaded it"""
        self.trial_count = 0
        """with the lanes open: the client assignments made that were neither priority nor
        calibration; every :data:`.scoring.TRIAL_EVERY`-th goes to the longest wait (persisted)"""
        self.verdicts_from_ms = 0
        """``work`` tells the verdicts of attempts submitted from then on: set when a state from
        before the verdicts were told is first loaded, so a miner is not handed a week of old
        verdicts at once (they are on its receipt); persisted"""
        self.hold = False
        """the operator's hold (the daemon's ``--hold``): every hour burns, admitted miners or
        not, and no client job is claimed or handed out, and no improvement job is served. Key
        requests, approvals and the entry test go on, so a miner is admitted and ready on the
        day the subnet opens; a job already handed out runs to its end."""
        self.approvals: dict[str, KeyRequest] = {}
        """hotkey -> its key request and the operator's decision (manual approval)"""
        self.max_attempts, self.max_inflight = max_attempts, max_inflight
        self.lease_every_s, self._leased_ms = lease_every_s, 0
        self._lease_lock = threading.Lock()
        self._outbox: list[str] = []
        self._outbox_retry: dict[str, dict[str, Any]] = {}
        """per job in the outbox the platform has refused: ``{tries, first_ms, next_ms, said_ms,
        status, code, error}`` -- when it is sent again (persisted with the outbox)"""
        self._revoke: list[str] = []
        """deregistered, disabled or revoked hotkeys whose open job workspaces the platform has
        not yet been told to freeze"""
        self.grant_per_min = grant_per_min
        self._grant_retry: dict[str, dict[str, Any]] = {}
        """per job whose grant the platform refused for the job's sake: ``{tries, permanent,
        first_ms, next_ms, status, code, error}`` -- when it is offered again (persisted)"""
        self._sweep: dict[str, dict[str, Any]] = {}
        """per hotkey, a sweep of its open job workspaces to ask the platform for (``{why, tries,
        next_ms}``): a grant to it a restart cut off, or a quota refusal while this validator
        holds none of its live work. The miner gets no job until it is done (persisted)"""
        self._miner_cool: dict[str, int] = {}
        """per hotkey the platform refused a grant for its own sake: when it may be offered a job"""
        self._grant_said: dict[str, dict[str, int]] = {}
        """per refusal kind, when it was last logged and how many since (the log's throttle)"""
        self._grant_tokens = float(max(1, grant_per_min))
        self._grant_tokens_ms = 0
        self._grant_pause_ms = 0
        """no grant before this (the platform answered a grant 429 for the validator's rate)"""
        self._sweeping = threading.Lock()
        self._maybe: dict[str, list[str]] = {}
        """per hotkey, the jobs whose grant to it may have been made on the platform with its
        answer lost (a restart or a timeout mid-call): their grants to it are closed at a quota
        refusal and when the job ends (persisted)"""
        self._job_close: bool | None = None
        """whether the platform takes a job-scoped close (``close_job_grants``): None until its
        first answer says. One from before them froze every open job workspace of the hotkey
        instead, so none is sent while that is unknown and the miner has live work here"""
        self._job_close_said = False
        self.rng = rng or random.Random()  # noqa: S311 -- routing, not a secret
        self.clock = clock
        self.excluded = {h for h in excluded if h}
        self.jobs: dict[str, Job] = {}
        self.miners: dict[str, Miner] = {}
        self.copies = CopyCheck(policy=copy_policy or CopyPolicy(), corpus=copy_corpus)
        self.assigned: dict[str, int] = {}
        self.rejected: dict[str, int] = {}
        self.overturned: dict[str, int] = {}
        self.copied: dict[str, int] = {}
        self.failed: dict[str, int] = {}
        """gate failures per hotkey (held or counted), for the per-coldkey watch"""
        self.delivered: dict[str, int] = {}
        """delivered (scored, passing) client jobs per hotkey, ever: what genesis weights"""
        self.not_finished: dict[str, int] = {}
        """rounds a hotkey worked that ended not finished, ever (the miners' stats)"""
        self.improved: dict[str, int] = {}
        """improvements judged a level higher and taken as an offer, per hotkey, ever: genesis
        counts them as it counts deliveries"""
        self.improvements_accepted: dict[str, int] = {}
        """improvements a client accepted, per hotkey, ever (the public leaderboard)"""
        self.suspensions: dict[str, int] = {}
        self.admission_failed: dict[str, int] = {}
        self.strikes: dict[str, int] = {}
        self.abuse_seen: dict[str, dict[str, int]] = {}
        """per hotkey, the counts its last strike was taken at (each count acts once)"""
        self.disabled_log: list[dict[str, Any]] = []
        """disables since the last hourly report"""
        self.strike_basis: dict[str, dict[str, Any]] = {}
        """per hotkey, what its running strike's block was built on (:meth:`_strike`): the rules
        that fired, the rejection counts they read and the other counts at the time. A void of the
        rejections it counted lifts the block when the rules no longer fire (:meth:`_lift_voided`).
        Any other block of the hotkey drops it, and a block with none is never lifted that way."""
        self.delivery_refusals: list[dict[str, Any]] = []
        """delivered results the platform refused on provenance, since the last hourly report"""
        self.watch_pairs: list[dict[str, Any]] = []
        """copy comparisons since the last hourly report (observability: threshold calibration)"""
        self.watch_dropped = 0
        self._lock = threading.RLock()
        self.store = store
        self._saved: dict[tuple[str, str], str] = {}
        self._final: set[str] = set()
        self._copy_seq = 0
        self.pool = ThreadPoolExecutor(
            max_workers=workers or 2 * max_inflight + 2, thread_name_prefix="desk"
        )
        self._futures: set[Future[Any]] = set()
        self._flushing = threading.Lock()
        self._judging: set[str] = set()
        self._retry_at: dict[str, float] = {}
        self._stop = threading.Event()
        self._heart: threading.Thread | None = None
        self.shadow: Shadow | None = None
        """the shadow spot checks and the refusal log (:mod:`.shadow`, the daemon's
        ``--shadow-spot``): None, the default, runs and keeps none"""
        if shadow_spot:
            self.shadow = Shadow(
                platform,
                store,
                now_ms=self.now_ms,
                ours=self._ours,
                event=self._event,
                archive=archive,
            )
        if store is not None:
            self._load()

    # -- durability --------------------------------------------------------------------------------

    @contextlib.contextmanager
    def _mut(self) -> Iterator[None]:
        """One desk mutation: under the lock, in one store transaction with the ledger's writes,
        persisted at its end."""
        with self._lock:
            if self.store is None:
                yield
                self._close_ended()
                return
            with self.store.tx():
                yield
                self._close_ended()
                self._persist()

    def _close_ended(self) -> None:
        """At the end of a mutation: every job that ended in it has its grants closed on the
        platform -- whichever path ended the job, a miner's workspace left open would hold one of
        its few open job workspaces there for nothing -- and its grant back-off is dropped. Per
        miner it was (or may have been) granted to: that job's grants to it, by a job-scoped
        close (:meth:`_close_job`), or, where that is not to be sent, its attempts' workspaces
        frozen one by one. Each job once (``closed``); a close the platform refuses is not asked
        again (the workspace is frozen or gone)."""
        for job in self.jobs.values():
            if job.state != "done" or job.closed:
                continue
            job.closed = True
            self._grant_retry.pop(job.job, None)
            hotkeys = [a.hotkey for a in job.attempts if a.hotkey]
            hotkeys += [hk for hk, jobs in self._maybe.items() if job.job in jobs]
            for hk in dict.fromkeys(hotkeys):
                wss = [a.workspace for a in job.attempts if a.hotkey == hk and a.workspace]
                self._spawn(self._close_job, job.job, hk, list(dict.fromkeys(wss)))

    def _close_job(self, job_id: str, hotkey: str, workspaces: list[str]) -> None:
        """An ended job's grants to ``hotkey`` closed: the job-scoped close (that job's grants to
        it from this operator, its live attempts kept should the job have been claimed again),
        when the platform takes one -- or, unknown yet, when the miner holds no live work here
        (an older platform freezes all its open job workspaces instead). Otherwise, or when the
        platform does not take it, the attempts' ``workspaces`` are frozen one by one."""
        with self._lock:
            job = self.jobs.get(job_id)
            granting = job is not None and job.state == "assigning" and job.granting == hotkey
            keep = self._live_workspaces(hotkey, job) if job is not None else []
            usable = not granting and self._may_close_job(hotkey)
        if usable:
            try:
                closed = self._ask_close_job(hotkey, job_id, keep)
            except PlatformError:
                closed = None  # refused: its attempts' workspaces, one by one
            if closed is not None:
                with self._mut():
                    self._forget_maybe(hotkey, job_id)
                return
        for ws in workspaces:
            if ws not in keep:
                self._freeze_quietly(ws)
        with self._mut():
            self._forget_maybe(hotkey, job_id)

    def _rows(self) -> Iterator[tuple[str, str, Any]]:
        for j in self.jobs.values():
            if j.state == "done" and j.job in self._final:
                yield "job", j.job, None  # a finished job never changes: not serialized again
                continue
            row = asdict(j)
            # the fields of the open lanes are written only when they say something, so a job of
            # before them is stored as it always was
            if not row["priority"]:
                del row["priority"]
            if not row["improvement"]:
                del row["improvement"]
            # likewise an attempt's spot check: a release from before it reads every other job
            for attempt in row["attempts"]:
                if not attempt["gate_spot"]:
                    del attempt["gate_spot"]
            yield "job", j.job, row
        for m in self.miners.values():
            row = asdict(m)
            row["last_seen_ms"] = m.last_seen_ms // 30_000 * 30_000  # a poll is not a write
            yield "miner", m.hotkey, row
        for r in self.approvals.values():
            yield "approval", r.hotkey, asdict(r)
        for k, rec in self.overrides.items():
            yield "override", k, rec
        for k, rec in self.rejudges.items():
            yield "rejudge", k, rec
        yield (
            "meta",
            "desk",
            {
                "assigned": self.assigned,
                "rejected": self.rejected,
                "overturned": self.overturned,
                "outbox": self._outbox,
                "outbox_retry": {k: v for k, v in self._outbox_retry.items() if k in self._outbox},
                "revoke": self._revoke,
                "grant_retry": self._grant_retry,
                "sweep": self._sweep,
                "maybe": self._maybe,
                "copied": self.copied,
                "failed": self.failed,
                "delivered": self.delivered,
                "not_finished": self.not_finished,
                "improved": self.improved,
                "improvements_accepted": self.improvements_accepted,
                "suspensions": self.suspensions,
                "admission_failed": self.admission_failed,
                "strikes": self.strikes,
                "abuse_seen": self.abuse_seen,
                "disabled_log": self.disabled_log,
                "strike_basis": self.strike_basis,
                "delivery_refusals": self.delivery_refusals,
            },
        )
        yield "meta", "watch", {"pairs": self.watch_pairs, "dropped": self.watch_dropped}
        yield "meta", "launch", {"launch_equal": self.launch_equal}
        yield "meta", "lanes", {"lanes_open": self.lanes_open}
        yield (
            "meta",
            "ramp",
            {
                "days": self.ramp_days,
                "from_ms": self.ramp_from_ms,
                "cohort": self.ramp_cohort,
                "ended_ms": self.ramp_ended_ms,
            },
        )
        yield "meta", "trial", {"trial_count": self.trial_count}
        yield "meta", "verdicts", {"from_ms": self.verdicts_from_ms}

    def _persist(self) -> None:
        """Write the rows that changed since the last write (called inside the transaction)."""
        assert self.store is not None  # noqa: S101 -- only with a store
        live: set[tuple[str, str]] = set()
        for ns, k, row in self._rows():
            live.add((ns, k))
            if row is None:
                continue
            text = json.dumps(row, sort_keys=True)
            if self._saved.get((ns, k)) != text:
                self.store.put_raw(ns, k, text)
                self._saved[(ns, k)] = text
            if ns == "job" and row["state"] == "done":
                self._final.add(k)
        for ns, k in [key for key in self._saved if key not in live]:
            self.store.delete(ns, k)
            del self._saved[(ns, k)]
            self._final.discard(k)

    def _load(self) -> None:
        assert self.store is not None  # noqa: S101
        for k, row in self.store.items("job").items():
            self.jobs[k] = _job_from(row)
            self._saved[("job", k)] = json.dumps(row, sort_keys=True)
            held = row.get("pending") or []
            for o in held:
                # a failure an older release held until another miner passed: 0 now, like any
                self.ledger.add(outcome_of(o))
            if row.get("state") == "done" and not held:  # a row with held failures is rewritten
                self._final.add(k)
        for k, row in self.store.items("miner").items():
            # ``minted_ms``: older records carry it (the validator made the miners' keys then)
            self.miners[k] = Miner(**{f: v for f, v in row.items() if f != "minted_ms"})
            self._saved[("miner", k)] = json.dumps(row, sort_keys=True)
        for k, row in self.store.items("approval").items():
            self.approvals[k] = KeyRequest(**row)
            self._saved[("approval", k)] = json.dumps(row, sort_keys=True)
        for k, row in self.store.items("override").items():
            self.overrides[k] = dict(row)
            self._saved[("override", k)] = json.dumps(row, sort_keys=True)
        for k, row in self.store.items("rejudge").items():
            self.rejudges[k] = dict(row)
            self._saved[("rejudge", k)] = json.dumps(row, sort_keys=True)
        meta = self.store.get("meta", "desk") or {}
        self.assigned = dict(meta.get("assigned") or {})
        self.rejected = dict(meta.get("rejected") or {})
        self.overturned = dict(meta.get("overturned") or {})
        self._outbox = list(meta.get("outbox") or [])
        self._outbox_retry = {
            str(k): dict(v)
            for k, v in (meta.get("outbox_retry") or {}).items()
            if isinstance(v, dict) and k in self._outbox
        }
        self._revoke = list(meta.get("revoke") or [])
        self._grant_retry = {
            str(k): dict(v)
            for k, v in (meta.get("grant_retry") or {}).items()
            if isinstance(v, dict) and k in self.jobs
        }
        self._sweep = {
            str(k): dict(v) for k, v in (meta.get("sweep") or {}).items() if isinstance(v, dict)
        }
        self._maybe = {
            str(k): [str(j) for j in v]
            for k, v in (meta.get("maybe") or {}).items()
            if isinstance(v, list) and v
        }
        self.copied = dict(meta.get("copied") or {})
        self.failed = dict(meta.get("failed") or {})
        self.delivered = dict(meta.get("delivered") or {})
        self.not_finished = dict(meta.get("not_finished") or {})
        self.improved = dict(meta.get("improved") or {})
        self.improvements_accepted = dict(meta.get("improvements_accepted") or {})
        self.suspensions = dict(meta.get("suspensions") or {})
        self.admission_failed = dict(meta.get("admission_failed") or {})
        self.strikes = dict(meta.get("strikes") or {})
        self.abuse_seen = {k: dict(v) for k, v in (meta.get("abuse_seen") or {}).items()}
        self.disabled_log = list(meta.get("disabled_log") or [])
        self.strike_basis = {k: dict(v) for k, v in (meta.get("strike_basis") or {}).items()}
        self.delivery_refusals = list(meta.get("delivery_refusals") or [])
        launch = self.store.get("meta", "launch")
        self.launch_saved = launch is not None
        self.launch_equal = (launch or {}).get("launch_equal") is True
        lanes = self.store.get("meta", "lanes")
        self.lanes_saved = lanes is not None
        if lanes is not None:
            self.lanes_open = lanes.get("lanes_open") is True
        if self.lanes_open:
            self.launch_equal = False  # never both
        ramp = self.store.get("meta", "ramp")
        self.ramp_saved = ramp is not None
        if ramp is not None:
            self.ramp_days = max(0.0, float(ramp.get("days") or 0.0))
            got = ramp.get("from_ms")
            self.ramp_from_ms = None if got is None else int(got)
            self.ramp_cohort = sorted({str(h) for h in ramp.get("cohort") or ()})
            got = ramp.get("ended_ms")
            self.ramp_ended_ms = None if got is None else int(got)
        self.trial_count = int((self.store.get("meta", "trial") or {}).get("trial_count") or 0)
        told = self.store.get("meta", "verdicts")
        # a state from before the verdicts were told: they are told from now on
        self.verdicts_from_ms = (
            int(told.get("from_ms") or 0)
            if told is not None
            else (self.now_ms() if self.jobs else 0)
        )
        watch = self.store.get("meta", "watch") or {}
        self.watch_pairs = list(watch.get("pairs") or [])
        self.watch_dropped = int(watch.get("dropped") or 0)
        copies = sorted(self.store.items("copy").items(), key=lambda kv: int(kv[0]))
        for k, row in copies:
            job, hk, digest, sh = row[:4]
            cold, was_copy = (str(row[4]), bool(row[5])) if len(row) >= 6 else ("", False)
            # what it started from: rows kept before 0.5.16 have none (compared as before)
            origins = frozenset(str(o) for o in row[6] if o) if len(row) >= 7 else frozenset()
            feats = frozenset(bytes.fromhex(x) for x in sh)
            self.copies.remember(
                Entry(job, hk, digest, feats, cold, copy=was_copy, origins=origins)
            )
            self._copy_seq = max(self._copy_seq, int(k))
        self._recover()

    def _recover(self) -> None:
        """After a restart: a grant cut off mid-call goes back to the queue (its miner freed); a
        working attempt keeps its workspace and deadline; a judged attempt is judged again on
        :meth:`start`; every miner's job is re-derived from the jobs. A submitted attempt being
        judged holds no miner (it was freed at its submit); one judged at its deadline holds its
        miner until the verdict, as before the restart."""
        with self._mut():
            held = {m.job: m.hotkey for m in self.miners.values() if m.job}
            for m in self.miners.values():
                m.job = ""
            for job in self.jobs.values():
                if job.state == "assigning":
                    # The grant may have been made on the platform with its answer lost: a
                    # workspace this validator never learned of, holding one of the miner's few
                    # open job workspaces for nothing. That job's grants to the miner are closed
                    # before it gets any job again (a job-scoped close; another job's grants,
                    # another validator's, stay open).
                    grantee = job.granting or held.get(job.job, "")
                    if grantee:
                        self._note_maybe(grantee, job.job)
                        self._queue_sweep(grantee, "a grant cut off by a restart", job.job)
                    job.state, job.granting = "queued", ""
                elif job.state in ("assigned", "working", "judging") and job.attempts:
                    last = job.attempts[-1]
                    if job.state == "judging" and last.submitted_ms:
                        continue
                    holder = self.miners.get(last.hotkey)
                    if holder is not None:
                        holder.job = job.job
            if self.key_approval == "manual":
                self._unapproved_out()

    def _unapproved_out(self) -> None:
        """Inside a mutation, under manual approval: every hotkey keyed or admitted here that
        was never approved (one keyed under the self-serve rule) loses both -- its open job
        workspaces frozen on the platform, its job reassigned unscored, as a revocation -- and
        goes back to pending: it asks, is approved and passes the entry test like anyone else."""
        out = []
        for m in self.miners.values():
            if not (m.key_id or m.admitted) or self.approved(m.hotkey):
                continue
            out.append(m.hotkey)
            m.key_id, m.admitted, m.admission_ms = "", False, 0
            self._free_job(m, "manual approval: the key was never approved", "revoked")
            self._queue_revoke(m.hotkey)
            r = self.approvals.get(m.hotkey)
            if r is None:
                self.approvals[m.hotkey] = KeyRequest(m.hotkey, first_ms=self.now_ms())
            elif r.state not in ("refused", "revoked"):
                r.state, r.decided_ms, r.reason, r.by = "pending", 0, "", ""
        if out:
            self.log(
                f"manual approval: {len(out)} hotkey(s) keyed without an approval: revoked, back "
                "to pending"
            )

    def _remember_copy(self, e: Entry) -> None:
        if self.store is None:
            return
        self._copy_seq += 1
        self.store.put(
            "copy",
            f"{self._copy_seq:012d}",
            [
                e.job,
                e.hotkey,
                e.digest,
                [x.hex() for x in e.features],
                e.coldkey,
                e.copy,
                sorted(e.origins),
            ],
        )
        old = self._copy_seq - max(1, self.copies.policy.window)
        if old > 0:
            self.store.delete("copy", f"{old:012d}")

    def _cmap(self) -> Mapping[str, str]:
        try:
            return self.coldkeys() or {}
        except Exception:  # noqa: BLE001 -- a failed read: every hotkey stands alone
            return {}

    def coldkey(self, hotkey: str, cmap: Mapping[str, str] | None = None) -> str:
        """The hotkey's coldkey from the last metagraph read; a hotkey with none stands alone."""
        ck = str((self._cmap() if cmap is None else cmap).get(hotkey) or "")
        return ck or f"hotkey:{hotkey}"

    def proven(self) -> list[str]:
        """Hotkeys that delivered at least one scored client job, or had an improvement judged a
        level higher and taken as an offer (genesis weights only these)."""
        with self._lock:
            return sorted(
                {h for h, n in self.delivered.items() if n > 0}
                | {h for h, n in self.improved.items() if n > 0}
            )

    # -- the worker pool and the heartbeat ---------------------------------------------------------

    def _spawn(self, fn: Callable[..., Any], *args: Any) -> None:
        fut = self.pool.submit(fn, *args)
        with self._lock:
            self._futures.add(fut)
        fut.add_done_callback(self._done)

    def _done(self, fut: Future[Any]) -> None:
        with self._lock:
            self._futures.discard(fut)
        if not fut.cancelled() and fut.exception() is not None:
            err = fut.exception()
            logging.getLogger("cadmind_einstein.desk").error(
                "desk worker: %s: %s", type(err).__name__, err
            )

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Wait until no worker task is running (tests, shutdown)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                if not self._futures:
                    return True
            time.sleep(0.01)
        return False

    def start(self) -> None:
        """The lease heartbeat, and the judging an earlier process left unfinished."""
        with self._lock:
            again = [
                (j, j.attempts[-1])
                for j in self.jobs.values()
                if j.state == "judging" and j.attempts and j.job not in self._judging
            ]
        for job, a in again:
            self._start_judge(job, a)
        if self._heart is None:
            self._heart = threading.Thread(target=self._beat, name="lease", daemon=True)
            self._heart.start()

    def stop(self) -> None:
        self._stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _beat(self) -> None:
        while not self._stop.wait(min(5.0, self.lease_every_s)):
            with contextlib.suppress(Exception):
                self._lease(self.now_ms())

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    # -- miners ------------------------------------------------------------------------------------

    def _miner(self, hotkey: str) -> Miner:
        if hotkey not in set(self.registered()):
            raise DeskError(not_registered_message(self.sync_s), 403)
        if hotkey in self.excluded:
            raise DeskError("the subnet owner's and the validator's hotkeys do not mine", 403)
        m = self.miners.setdefault(hotkey, Miner(hotkey))
        m.last_seen_ms = self.now_ms()
        return m

    def _real_coldkey(self, hotkey: str) -> str:
        """The hotkey's coldkey from the last metagraph read, '' when unknown."""
        return str(self._cmap().get(hotkey) or "")

    def approved(self, hotkey: str) -> bool:
        """Whether ``hotkey`` may hold an agent key: always under ``auto``; under ``manual`` only
        once the operator approved it (and not since refused or revoked)."""
        if self.key_approval == "auto":
            return True
        r = self.approvals.get(hotkey)
        return r is not None and r.state == "approved"

    def _ask(self, hotkey: str, *, ip: str, note: str) -> dict[str, Any] | None:
        """Inside the lock, under manual approval: record this ask. None when the hotkey is
        approved (its key is looked up); a pending answer while it waits; a refusal (403, with the
        operator's reason) when it was refused or revoked."""
        now, cold = self.now_ms(), self._real_coldkey(hotkey)
        r = self.approvals.get(hotkey)
        if r is None:
            r = self.approvals[hotkey] = KeyRequest(hotkey, first_ms=now)
        r.last_ms, r.asks, r.coldkey = now, r.asks + 1, cold
        r.ip = _clean(ip, 64)
        if note:
            r.note = _clean(note, NOTE_MAX)
        if r.state == "approved" and r.approved_coldkey and cold and cold != r.approved_coldkey:
            # the approval was given to another owner: this one asks anew, at the end of the line
            r.state, r.decided_ms, r.reason, r.by = "pending", 0, "", ""
            r.first_ms = now
            self.log(f"key request: {hotkey} now under another coldkey: pending again")
        if not r.first_ms:  # a request the operator decided before its first ask
            r.first_ms = now
        if r.state == "approved":
            if not r.approved_coldkey:
                r.approved_coldkey = cold
            return None
        if r.state == "refused":
            raise DeskError(f"your key request was refused: {r.reason}", 403)
        if r.state == "revoked":
            raise DeskError(f"your agent key was revoked: {r.reason}", 403)
        if r.asks == 1:
            self.log(f"key request: {hotkey} asks for an agent key (pending approval)")
        return {
            "pending": True,
            "message": self.pending_message,
            "retry_after_s": PENDING_RETRY_S,
            "first_ms": r.first_ms,
            "waitlist": self._waitlist().get(hotkey),
        }

    def agent_key(self, hotkey: str, *, ip: str = "", note: str = "") -> dict[str, Any]:
        """Take the miner's own agent key: look up on the platform which key names its hotkey
        and answer ``{"key_id"}``. The miner made that key on its developer platform account
        and holds its secret; the validator never sees it. A keyed miner is one this call
        answered: only then may it take the entry test, practise or get a job.

        **Manual approval** (``key_approval="manual"``): a hotkey the operator has not approved
        is not looked up; its ask is recorded (hotkey, coldkey, first and last ask, client address
        ``ip`` and the miner's ``note``) and answered ``{"pending": true, ...}``; a refused or
        revoked hotkey is refused (403) with the operator's reason. Once approved, the same call
        looks the key up.

        A hotkey the platform knows no key for (``miner_not_linked``: linked to no account
        there, or named by no live agent key) is answered 409 with the platform's own words,
        which say what the miner does, and that ``code``."""
        with self._lock:
            m = self._miner(hotkey)
            if m.blocked_until_ms > self.now_ms():
                raise DeskError("this hotkey is disabled for now", 403)
            if self.key_approval == "manual":
                with self._mut():
                    pending = self._ask(hotkey, ip=ip, note=note)
                if pending is not None:
                    return pending
        try:
            found = self.platform.miner_key(hotkey)
        except PlatformError as e:
            if e.code == SUSPENDED:
                self._suspended(hotkey)
                raise DeskError("this hotkey is suspended from the Watt agent API", 403) from None
            if e.code == NOT_LINKED:
                with self._mut():
                    m.key_id = ""
                raise DeskError(str(e), 409, NOT_LINKED) from None
            # The platform cannot say now (our key frozen or refused, busy, unreachable): the
            # miner asks again later.
            raise DeskError(
                "the validator cannot look your agent key up now; retry later", 503
            ) from None
        with self._mut():
            if hotkey not in set(self.registered()):  # deregistered while the platform was asked
                self._queue_revoke(hotkey)
                raise DeskError(not_registered_message(self.sync_s), 403)
            if not self.approved(hotkey):  # revoked while the platform was asked
                self._queue_revoke(hotkey)
                raise DeskError("your agent key was revoked", 403)
            m.key_id = str(found["key_id"])
            if hotkey in self._revoke:
                self._revoke.remove(hotkey)
        return {"key_id": m.key_id}

    def disable(self, hotkey: str, *, for_s: float = 86_400.0, reason: str = "") -> None:
        """Abuse: the hotkey is no longer keyed here, its open job workspaces are frozen (the
        platform's operator route), its admission goes, the job it holds goes to another miner
        without scoring anyone, and it gets no job and no key lookup until the block lifts (then it
        takes the entry test again). Never the subnet owner's or the validator's hotkey."""
        if hotkey in self.excluded:
            return
        with self._mut():
            self._disable(hotkey, for_s, reason)
        self._close_grants()

    def _disable(self, hotkey: str, for_s: float, reason: str) -> None:
        """Inside a mutation. Any block but a strike's own drops the basis a void could lift a
        strike on (:attr:`strike_basis`; :meth:`_strike` records it after this)."""
        self.strike_basis.pop(hotkey, None)
        m = self.miners.setdefault(hotkey, Miner(hotkey))
        until = self.now_ms() + int(for_s * 1000)
        m.blocked_until_ms = max(m.blocked_until_ms, until)
        if m.admitted:
            m.admitted_when_blocked = True
        m.key_id, m.admitted = "", False
        self._queue_revoke(hotkey)
        job = self.jobs.get(m.job)
        a = job.current if job else None
        if job is not None and a is not None and a.hotkey == hotkey:
            self._spawn(self._freeze_quietly, a.workspace)
            self._fail(job, a, "the miner was disabled", kind="disabled")
        self.disabled_log.append(
            {"hotkey": hotkey, "reason": reason, "at_ms": self.now_ms(), "until_ms": until}
        )
        del self.disabled_log[:-500]

    def unblock(self, hotkey: str, reason: str, *, readmit: bool = False) -> dict[str, Any]:
        """The operator lifts a wrong disable of ``hotkey``: its block ends now, its last strike is
        taken back (the next one blocks for the shorter time again), and the abuse counts it has
        now are marked as acted on, so the same counts do not disable it again on the next tick.

        ``readmit`` gives back the admission the block took, only to a hotkey that had passed its
        entry test (``admission_ms`` set and admitted when blocked, or an entry test of it that
        ended admitted) and is approved for its key; otherwise it takes the entry test again.
        It is not keyed again here: the miner asks through ``agent_key`` as usual. Logged and
        persisted; answers what changed."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("an unblock says why, for the log")
        hotkey = str(hotkey or "").strip()
        if not hotkey:
            raise DeskError("hotkey required")
        if hotkey in self.excluded:
            raise DeskError("the subnet owner's and the validator's hotkeys do not mine")
        with self._mut():
            m = self.miners.get(hotkey)
            now = self.now_ms()
            strikes = self.strikes.get(hotkey, 0)
            if m is None or (m.blocked_until_ms <= now and strikes == 0):
                raise DeskError("this hotkey is not disabled and has no strike", 409)
            readmitted = readmit and not m.admitted
            if readmitted:  # checked before anything changes: a refusal changes nothing
                passed = m.admission_ms > 0 and (
                    m.admitted_when_blocked or self._passed_entry_test(hotkey)
                )
                if not passed:
                    raise DeskError("this hotkey never passed its entry test: not readmitted", 409)
                if not self.approved(hotkey):
                    raise DeskError("this hotkey is not approved for its key: not readmitted", 409)
            out = self._lift(m, readmit=readmitted)
            self.log(
                f"unblocked by the operator: {hotkey} (strike {strikes} -> "
                f"{self.strikes.get(hotkey, 0)}{', readmitted' if readmitted else ''}): {why}"
            )
            return out

    def _lift(self, m: Miner, *, readmit: bool) -> dict[str, Any]:
        """Inside a mutation: ``m``'s block ends now, its last strike is taken back and the abuse
        counts it has now are marked as acted on (:meth:`unblock`, :meth:`_lift_voided`);
        ``readmit`` (checked by the caller) gives back its admission."""
        hotkey, strikes = m.hotkey, self.strikes.get(m.hotkey, 0)
        was_until = m.blocked_until_ms
        m.blocked_until_ms = 0
        if strikes > 1:
            self.strikes[hotkey] = strikes - 1
        else:
            self.strikes.pop(hotkey, None)
        self.abuse_seen[hotkey] = self._abuse_counts(hotkey)
        self.strike_basis.pop(hotkey, None)
        if readmit:
            m.admitted = True
        m.admitted_when_blocked = False
        return {
            "hotkey": hotkey,
            "was_blocked_until_ms": was_until,
            "strikes": self.strikes.get(hotkey, 0),
            "admitted": m.admitted,
            "readmitted": readmit,
            "keyed": bool(m.key_id),
        }

    def admit(self, hotkey: str, reason: str) -> dict[str, Any]:
        """The operator admits ``hotkey`` without (another) entry test: a miner whose test was
        failed by the subnet's own fault (an entry-test workspace that did not
        say no-questions). Only an approved, keyed hotkey that is not disabled; the entry-test
        failures it holds are taken back (they were not its own). Logged and persisted; answers
        what changed."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("an admission by the operator says why, for the log")
        hotkey = str(hotkey or "").strip()
        if not hotkey:
            raise DeskError("hotkey required")
        if hotkey in self.excluded:
            raise DeskError("the subnet owner's and the validator's hotkeys do not mine")
        with self._mut():
            m = self.miners.get(hotkey)
            now = self.now_ms()
            if m is None or not self.approved(hotkey):
                raise DeskError("this hotkey is not approved for its key: not admitted", 409)
            if not m.key_id:
                raise DeskError("this hotkey has not taken its key yet: not admitted", 409)
            if m.blocked_until_ms > now:
                raise DeskError("this hotkey is disabled: unblock it first", 409)
            was = m.admitted
            failures = self.admission_failed.pop(hotkey, 0)
            m.admitted = True
            m.admission_ms = m.admission_ms or now
            self.abuse_seen[hotkey] = self._abuse_counts(hotkey)
            self.log(
                f"admitted by the operator: {hotkey} (was admitted: {was}; entry-test failures "
                f"taken back: {failures}): {why}"
            )
            return {
                "hotkey": hotkey,
                "admitted": True,
                "was_admitted": was,
                "failures_taken_back": failures,
            }

    def _passed_entry_test(self, hotkey: str) -> bool:
        """Inside the lock: an entry test of ``hotkey`` ended admitted (a block taken before
        :attr:`Miner.admitted_when_blocked` was recorded)."""
        return any(
            j.kind == "admission"
            and j.target == hotkey
            and (j.result or {}).get("label") == "admitted"
            for j in self.jobs.values()
        )

    def _abuse_counts(self, hotkey: str) -> dict[str, int]:
        return {
            "copies": self.copied.get(hotkey, 0),
            "suspensions": self.suspensions.get(hotkey, 0),
            "admission_failures": self.admission_failed.get(hotkey, 0),
            "assigned": self.assigned.get(hotkey, 0),
            "rejected": self.rejected.get(hotkey, 0),
            "overturned": self.overturned.get(hotkey, 0),
        }

    def _abuse_reasons(self, hotkey: str, fleet: float) -> list[str]:
        """What, counted since this hotkey's last strike, crosses the policy."""
        return self._abuse_rules(hotkey, fleet)[0]

    def _abuse_rules(self, hotkey: str, fleet: float) -> tuple[list[str], dict[str, Any]]:
        """:meth:`_abuse_reasons`, and the basis a strike on them records (:attr:`strike_basis`):
        the rules that fired, the rejection counts since the last strike, the fleet's rejection
        rate, and the hotkey's other counts now."""
        pol = self.abuse
        now, seen = self._abuse_counts(hotkey), self.abuse_seen.get(hotkey, {})
        d = {k: v - int(seen.get(k, 0)) for k, v in now.items()}
        why: list[str] = []
        rules: list[str] = []
        if pol.copies and d["copies"] >= pol.copies:
            why.append(f"{d['copies']} copies (policy {pol.copies})")
            rules.append("copies")
        if pol.suspensions and d["suspensions"] >= pol.suspensions:
            why.append(f"{d['suspensions']} Watt suspension(s) (policy {pol.suspensions})")
            rules.append("suspensions")
        if pol.admission_failures and d["admission_failures"] >= pol.admission_failures:
            why.append(
                f"{d['admission_failures']} failed admission tests "
                f"(policy {pol.admission_failures})"
            )
            rules.append("admission_failures")
        if pol.rejections:
            r, n, ov = d["rejected"], d["assigned"], d["overturned"]
            if _ratio_fires(pol, r, n, fleet):
                why.append(
                    f"rejections: {r} of {n} assignments, over {pol.rejection_ratio}x the "
                    f"fleet's {fleet:.3f}"
                )
                rules.append("ratio")
            if pol.overturned and ov >= pol.overturned:
                why.append(f"rejections: {ov} overturned (policy {pol.overturned})")
                rules.append("overturned")
        basis = {
            "rules": rules,
            "rejected": d["rejected"],
            "assigned": d["assigned"],
            "overturned": d["overturned"],
            "fleet": fleet,
            "others": {k: now[k] for k in ("copies", "suspensions", "admission_failures")},
        }
        return why, basis

    def enforce(self) -> list[dict[str, Any]]:
        """The daemon's tick: disable every miner whose abuse counts, since its last strike,
        cross :attr:`abuse`. Answers what it did (hotkey, reason, block), each logged."""
        acted: list[dict[str, Any]] = []
        with self._mut():
            fleet = sum(self.rejected.values()) / (sum(self.assigned.values()) or 1)
            hotkeys = (
                set(self.copied)
                | set(self.suspensions)
                | set(self.admission_failed)
                | set(self.rejected)
                | set(self.overturned)
            )
            for hk in sorted(hotkeys - self.excluded):
                why, basis = self._abuse_rules(hk, fleet)
                if why:
                    acted.append(self._strike(hk, "; ".join(why), basis))
            acted += self._coldkey_strikes(fleet)
        for a in acted:
            self.log(
                f"disabled {a['hotkey']} for {a['for_s'] / 3600:g} h (strike {a['strike']}): "
                f"{a['reason']}"
            )
        if acted:
            self._spawn(self._close_grants)
        return acted

    def _strike(self, hk: str, reason: str, basis: dict[str, Any] | None = None) -> dict[str, Any]:
        """Inside a mutation: one strike, its block doubling the last. ``basis``: what a strike
        of the hotkey's own counts was built on (:meth:`_abuse_rules`), kept while its block
        runs so a void of the rejections it counted can lift it; a coldkey's strike gives none."""
        strike = self.strikes.get(hk, 0) + 1
        for_s = min(
            self.abuse.disable_s * 2 ** (strike - 1),
            max(self.abuse.max_disable_s, self.abuse.disable_s),
        )
        self.strikes[hk] = strike
        self.abuse_seen[hk] = self._abuse_counts(hk)
        self._disable(hk, for_s, reason)
        if basis is not None:
            m = self.miners[hk]
            self.strike_basis[hk] = {
                **basis,
                "at_ms": self.now_ms(),
                "until_ms": m.blocked_until_ms,
            }
        return {"hotkey": hk, "reason": reason, "strike": strike, "for_s": for_s}

    def _coldkey_strikes(self, fleet: float) -> list[dict[str, Any]]:
        """The rejection rule over each coldkey's hotkeys together (counted since each one's last
        strike): one owner spreading its rejections over many hotkeys stays under the per-hotkey
        rule. Every hotkey of a crossing coldkey that rejected since its last strike is disabled.
        Inside a mutation."""
        pol = self.abuse
        if not pol.rejections:
            return []
        cmap = self._cmap()
        by_ck: dict[str, list[str]] = {}
        for hk in sorted(set(self.assigned) - self.excluded):
            by_ck.setdefault(self.coldkey(hk, cmap), []).append(hk)
        out: list[dict[str, Any]] = []
        for ck, hks in sorted(by_ck.items()):
            if len(hks) < 2:
                continue
            delta: dict[str, dict[str, int]] = {}
            for hk in hks:
                now, seen = self._abuse_counts(hk), self.abuse_seen.get(hk, {})
                delta[hk] = {k: now[k] - int(seen.get(k, 0)) for k in now}
            r = sum(d["rejected"] for d in delta.values())
            n = sum(d["assigned"] for d in delta.values())
            ov = sum(d["overturned"] for d in delta.values())
            why = ""
            if r >= pol.rejections_min and n > 0 and r / n > pol.rejection_ratio * fleet:
                why = (
                    f"rejections by coldkey {ck[:16]}: {r} of {n} assignments over "
                    f"{len(hks)} hotkeys, over {pol.rejection_ratio}x the fleet's {fleet:.3f}"
                )
            elif pol.overturned and ov >= pol.overturned:
                why = f"rejections by coldkey {ck[:16]}: {ov} overturned (policy {pol.overturned})"
            if not why:
                continue
            for hk in hks:
                if delta[hk]["rejected"] > 0:
                    out.append(self._strike(hk, why))
        return out

    def _suspended(self, hotkey: str) -> None:
        """The platform says Watt suspended this miner (``agent_suspended``): it answers no key
        lookup and no grant for the hotkey while the suspension stands, so the miner is no longer
        keyed here, nor free for a job, until the block lifts."""
        with self._mut():
            m = self.miners.setdefault(hotkey, Miner(hotkey))
            m.key_id = ""
            m.blocked_until_ms = max(m.blocked_until_ms, self.now_ms() + 86_400_000)
            self.suspensions[hotkey] = self.suspensions.get(hotkey, 0) + 1
            self.strike_basis.pop(hotkey, None)  # a block of Watt's: never lifted by a void

    def _queue_revoke(self, hotkey: str) -> None:
        if hotkey not in self._revoke:
            self._revoke.append(hotkey)

    def _close_grants(self) -> None:
        """Ask the platform to freeze each queued hotkey's open job workspaces (the only place its
        key runs compute; the key itself is the miner's own and stays); what the platform did not
        take is kept and asked again on the next tick."""
        with self._lock:
            todo = list(self._revoke)
        for hk in todo:
            try:
                self.platform.close_grants(hk)
            except PlatformError as e:
                if e.status != 404:  # nothing of that hotkey there is what we wanted
                    continue
            with self._mut():
                if hk in self._revoke:
                    self._revoke.remove(hk)

    def sync_registered(self, hotkeys: Iterable[str]) -> list[str]:
        """After a metagraph read: every known miner no longer registered is deregistered here -- no
        longer keyed here, its open job workspaces frozen on the platform, its admission dropped,
        its job's attempt ended without a score and the job sent to another miner. Answers the
        hotkeys deregistered now."""
        reg = set(hotkeys)
        gone: list[str] = []
        with self._mut():
            for m in self.miners.values():
                if m.hotkey in reg or not (m.key_id or m.admitted or m.job):
                    continue
                gone.append(m.hotkey)
                m.key_id, m.admitted, m.admission_ms = "", False, 0
                self._queue_revoke(m.hotkey)
                job = self.jobs.get(m.job)
                a = job.current if job else None
                if job is not None and a is not None and a.hotkey == m.hotkey:
                    self._spawn(self._freeze_quietly, a.workspace)
                    self._fail(job, a, "the miner deregistered", kind="dereg")
                elif job is None or job.state != "judging":
                    m.job = ""
            # a pending key request of a hotkey that left is dropped (it asks again if it comes
            # back); a decision (approved, refused, revoked) is kept: a hotkey keeps its coldkey
            for hk in [h for h, r in self.approvals.items() if r.state == "pending"]:
                if hk not in reg:
                    del self.approvals[hk]
        if gone:
            self._spawn(self._close_grants)
        return gone

    # -- manual key approval (the operator) --------------------------------------------------------

    def key_requests(self, state: str = "pending") -> list[dict[str, Any]]:
        """The key requests in ``state`` (pending | approved | refused | revoked | all), oldest ask
        first, each with whether the hotkey is keyed here now, is admitted and is registered."""
        if state not in ("pending", "approved", "refused", "revoked", "all"):
            raise DeskError("state is pending, approved, refused, revoked or all")
        reg = set(self.registered())
        with self._lock:
            line = self._waitlist()
            rows = []
            for r in sorted(self.approvals.values(), key=lambda r: (r.first_ms, r.hotkey)):
                if state != "all" and r.state != state:
                    continue
                m = self.miners.get(r.hotkey)
                rows.append(
                    {
                        **asdict(r),
                        "registered": r.hotkey in reg,
                        "keyed": bool(m and m.key_id),
                        "admitted": bool(m and m.admitted),
                        "waitlist": line.get(r.hotkey),
                    }
                )
            return rows

    def _waitlist(self) -> dict[str, dict[str, Any]]:
        """Inside the lock: the waitlist (the subnet is full, new miners wait in
        line), computed afresh from the pending key requests on every read -- nothing of it is
        stored. Empty under ``auto`` approval (nobody waits).

        First come, first served: the pending requests in the order of their first ask (oldest
        first; the hotkey breaks a tie). One place per coldkey: a pending request whose coldkey
        already holds a place -- an earlier pending request, or a hotkey that is approved (keyed and
        admitted ones among them) -- is a duplicate and holds none; it is skipped, so everyone
        behind it moves up. A request leaves the line when it is approved, refused or revoked, or
        when its hotkey deregisters; the next read closes the gap (and an approval turns the
        coldkey's other pending hotkeys into duplicates). The coldkey is the last metagraph read's,
        else the one recorded at the hotkey's last ask; a hotkey whose coldkey is not known yet
        stands alone (``coldkey_known: false``) -- it keeps its place rather than lose it on a
        missing read, and is checked again on the next read.

        Answers, per pending hotkey, ``{position, of, coldkey_known}`` (``position`` from 1,
        ``of`` the places in line), or ``{position: null, of, duplicate_of, duplicate_kind}`` for
        a duplicate: ``duplicate_of`` the hotkey (of the same coldkey) that holds the place,
        ``duplicate_kind`` ``waiting`` (it is in line) or ``approved`` (it has its place
        already)."""
        if self.key_approval != "manual":
            return {}
        cmap = self._cmap()

        def cold_of(hk: str) -> str:
            r = self.approvals.get(hk)
            return str(cmap.get(hk) or (r.coldkey if r else "") or "")

        holder: dict[str, tuple[str, str]] = {}  # coldkey -> (hotkey, kind) holding its place
        # under manual approval a hotkey keyed or admitted here is an approved one (any other is
        # revoked at startup, :meth:`_unapproved_out`); one asking anew is pending, not placed
        placed = sorted(
            (r for r in self.approvals.values() if r.state == "approved"),
            key=lambda r: (r.first_ms or r.last_ms, r.hotkey),
        )
        for hk in (r.hotkey for r in placed):
            if hk in self.excluded:
                continue
            ck = cold_of(hk)
            if ck:
                holder.setdefault(ck, (hk, "approved"))
        waiting = sorted(
            (r for r in self.approvals.values() if r.state == "pending"),
            key=lambda r: (r.first_ms or r.last_ms, r.hotkey),
        )
        line: dict[str, dict[str, Any]] = {}
        places = 0
        for r in waiting:
            ck = cold_of(r.hotkey)
            if ck and ck in holder:
                hk, kind = holder[ck]
                line[r.hotkey] = {"position": None, "duplicate_of": hk, "duplicate_kind": kind}
                continue
            places += 1
            line[r.hotkey] = {"position": places, "coldkey_known": bool(ck)}
            if ck:
                holder[ck] = (r.hotkey, "waiting")
        for row in line.values():
            row["of"] = places
        return line

    def waitlist_places(self) -> list[tuple[str, int]]:
        """The places in line, ``(hotkey, position)`` from the front: the public Network page's
        waitlist (UIDs and their place only). Duplicates hold no place and are
        not listed; nothing else of a request (its note, address or coldkey) is."""
        with self._lock:
            line = self._waitlist()
        placed = [(hk, int(r["position"])) for hk, r in line.items() if r.get("position")]
        return sorted(placed, key=lambda x: x[1])

    def key_standing(self, hotkeys: Iterable[str]) -> dict[str, dict[str, Any] | None]:
        """Each hotkey's key request as its own miner may see it (the platform's Miner page): its
        state, first and last ask, a refusal's or revocation's reason and its place on the
        waitlist; never its note, address or anyone else's. None for a hotkey that never asked."""
        with self._lock:
            line = self._waitlist()
            out: dict[str, dict[str, Any] | None] = {}
            for hk in hotkeys:
                r = self.approvals.get(hk)
                out[hk] = (
                    None
                    if r is None
                    else {
                        "key_approval": self.key_approval,
                        "state": r.state,
                        "first_ms": r.first_ms,
                        "last_ms": r.last_ms,
                        "reason": r.reason,
                        "waitlist": line.get(hk),
                    }
                )
            return out

    def set_launch_equal(self, on: bool, *, by: str = "operator") -> dict[str, Any]:
        """Turn the launch rule on or off (persisted); the next hourly vector follows it. Answers
        the value before and after."""
        with self._mut():
            if on and self.lanes_open:
                raise DeskError(
                    "the lanes are open: the launch rule stays off (close the lanes first)",
                    409,
                    "lanes_open",
                )
            was, self.launch_equal = self.launch_equal, bool(on)
        if was != self.launch_equal:
            self.log(f"launch-equal {'on' if self.launch_equal else 'off'} (by {by})")
        return {"launch_equal": self.launch_equal, "was": was}

    def set_lanes_open(self, on: bool, *, by: str = "operator") -> dict[str, Any]:
        """Open or close the lanes (persisted). Opening them turns the launch rule off in the
        same act: the two are never on together. Answers the value before and after, and the
        launch rule's."""
        started = ""
        with self._mut():
            was, self.lanes_open = self.lanes_open, bool(on)
            launch_was = self.launch_equal
            if self.lanes_open and not was and self.ramp_from_ms is None and launch_was:
                # the first opening under the launch rule starts the weight ramp from the
                # launch rule's set, frozen (DESIGN.md section 14, "The weight ramp")
                self.ramp_cohort = self._launch_set()
                self.ramp_from_ms, self.ramp_ended_ms = self.now_ms(), None
                started = (
                    f"; weight ramp started: {len(self.ramp_cohort)} launch cohort hotkey(s), "
                    f"{self.ramp_days:g} day(s) to the formula"
                )
            if self.lanes_open:
                self.launch_equal = False
        if was != self.lanes_open:
            self.log(
                f"lanes {'OPEN' if self.lanes_open else 'closed'} (by {by})"
                + ("; launch-equal turned off with it" if launch_was and self.lanes_open else "")
                + started
            )
        return {"lanes_open": self.lanes_open, "was": was, "launch_equal": self.launch_equal}

    def _launch_set(self) -> list[str]:
        """Inside the lock: who the launch rule weights now -- the admitted, registered,
        reachable hotkeys (not the owner's or the validator's), or with none reachable the
        admitted ones (:func:`.scoring.vector`)."""
        now = self.now_ms()
        reg = set(self.registered())
        adm = {
            m.hotkey
            for m in self.miners.values()
            if m.admitted
            and self.approved(m.hotkey)
            and (m.hotkey in reg or not reg)  # before the first metagraph read: each hour checks
            and m.hotkey not in self.excluded
        }
        live = {h for h in adm if now - self.miners[h].last_seen_ms <= 86_400_000}
        return sorted(live or adm)

    def weight_ramp(self) -> dict[str, Any]:
        """The weight ramp as the operator reads it: its length, start, end, frozen cohort, how far
        it is (``p``) and whether this hour's vector is blended (``ramping``)."""
        now = self.now_ms()
        with self._lock:
            rec = self.ramp_for_report()
            live = ramp_record(rec, now, lanes_open=self.lanes_open, hold=self.hold)
            return {
                "days": self.ramp_days,
                "from_ms": self.ramp_from_ms,
                "ended_ms": self.ramp_ended_ms,
                "cohort": list(self.ramp_cohort),
                "p": (
                    None
                    if self.ramp_from_ms is None
                    else 1.0
                    if self.ramp_ended_ms is not None
                    else ramp_p(now, self.ramp_from_ms, self.ramp_days)
                ),
                "ramping": live is not None,
                "lanes_open": self.lanes_open,
            }

    def ramp_for_report(self) -> dict[str, Any] | None:
        """What the hourly report blends by (:meth:`.scoring.Ledger.report`): the ramp's start,
        length and cohort, or None when no ramp was started or the operator ended it. The ledger
        reads whether this hour is still inside it (the lanes open, not reached its end)."""
        if self.ramp_from_ms is None or self.ramp_ended_ms is not None:
            return None
        return {"from_ms": self.ramp_from_ms, "days": self.ramp_days, "cohort": self.ramp_cohort}

    def set_weight_ramp(
        self,
        *,
        days: float | None = None,
        end: bool = False,
        restart: bool = False,
        by: str = "operator",
    ) -> dict[str, Any]:
        """The operator's controls of the weight ramp (persisted): ``days`` sets its length (a
        running ramp keeps its start, so ``p`` follows the new length; 0 ends it at once),
        ``end`` ends a started ramp now (the formula alone from the next vector on), and
        ``restart`` -- only while the lanes are closed -- forgets the ramp, so the next opening
        under the launch rule starts a new one from the launch rule's set then. Answers
        :meth:`weight_ramp`."""
        if days is not None and (not math.isfinite(days) or days < 0 or days > 365):
            raise DeskError("days is a number from 0 to 365", 400)
        said: list[str] = []
        with self._mut():
            if restart:
                if self.lanes_open:
                    raise DeskError(
                        "the lanes are open: the ramp restarts only while they are closed "
                        "(close them, restart, open them again)",
                        409,
                        "lanes_open",
                    )
                if self.ramp_from_ms is not None:
                    said.append("restarted: the next opening starts a new one")
                self.ramp_from_ms, self.ramp_ended_ms, self.ramp_cohort = None, None, []
            if days is not None and float(days) != self.ramp_days:
                said.append(f"length {self.ramp_days:g} -> {float(days):g} day(s)")
                self.ramp_days = float(days)
            if end:
                if self.ramp_from_ms is None:
                    raise DeskError("no weight ramp was started", 409, "no_ramp")
                if self.ramp_ended_ms is None:
                    self.ramp_ended_ms = self.now_ms()
                    said.append("ended: the formula alone from the next vector on")
        if said:
            self.log(f"weight ramp {'; '.join(said)} (by {by})")
        return self.weight_ramp()

    def eligible(self) -> list[str]:
        """The hotkeys that may work once the lanes are open: approved, keyed, not blocked."""
        now = self.now_ms()
        with self._lock:
            return [
                m.hotkey
                for m in self.miners.values()
                if m.key_id and m.blocked_until_ms <= now and self.approved(m.hotkey)
            ]

    def weighted(self) -> list[str]:
        """The hotkeys the weights are made over (the report's ``admitted``): the admitted ones
        while the lanes are closed, every eligible one once they are open."""
        return self.eligible() if self.lanes_open else self.admitted()

    def _say_every(self, key: str, every_s: float, line: str) -> None:
        """Log ``line`` at most every ``every_s`` seconds per ``key``."""
        now = self.now_ms()
        with self._lock:
            if now - self._said_at.get(key, -(10**15)) < every_s * 1000:
                return
            self._said_at[key] = now
        self.log(line)

    def _request(self, hotkey: str) -> KeyRequest:
        """Inside the lock: the hotkey's request, made for a registered hotkey that never asked (an
        operator may decide before the ask)."""
        hotkey = str(hotkey or "").strip()
        if not hotkey:
            raise DeskError("hotkey required")
        if hotkey in self.excluded:
            raise DeskError("the subnet owner's and the validator's hotkeys do not mine")
        r = self.approvals.get(hotkey)
        if r is None:
            if hotkey not in set(self.registered()):
                raise DeskError("no key request from this hotkey, and it is not registered", 404)
            r = self.approvals[hotkey] = KeyRequest(hotkey)
        return r

    def approve(self, hotkey: str) -> dict[str, Any]:
        """The operator approves ``hotkey``: its next ``agent_key`` call looks its key up. The
        approval is bound to its coldkey now (or at its next ask, when unknown yet). It still
        passes the entry test before any job or weight."""
        with self._mut():
            r = self._request(hotkey)
            r.state, r.reason, r.decided_ms, r.by = "approved", "", self.now_ms(), "operator"
            r.approved_coldkey = self._real_coldkey(r.hotkey) or r.coldkey
            self.log(f"key request: {r.hotkey} approved by the operator")
            return asdict(r)

    def refuse(self, hotkey: str, reason: str) -> dict[str, Any]:
        """The operator refuses ``hotkey``'s request; the miner reads ``reason`` on its next ask.
        A hotkey that is keyed or admitted here is revoked instead (:meth:`revoke`)."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("a refusal says why, for the miner")
        with self._mut():
            r = self._request(hotkey)
            m = self.miners.get(r.hotkey)
            if m is not None and (m.key_id or m.admitted):
                raise DeskError("this hotkey is keyed or admitted: revoke it", 409)
            r.state, r.reason, r.decided_ms, r.by = "refused", why, self.now_ms(), "operator"
            self.log(f"key request: {r.hotkey} refused by the operator: {why}")
            return asdict(r)

    def revoke(self, hotkey: str, reason: str) -> dict[str, Any]:
        """The operator revokes ``hotkey``: it is no longer keyed here, its open job workspaces
        are frozen on the platform (queued and retried, as for a deregistration), its admission
        dropped, and the job it holds ends for it without scoring anyone (``revoked``, uncounted)
        and goes to another miner; an entry test it holds or waits for ends "not admitted" (not
        counted as a failed test). It is out of the weight vector from the next one on. Its key is
        not taken here until it is approved again, and then it takes the entry test again (at
        once: the daily limit restarts)."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("a revocation says why, for the miner")
        with self._mut():
            r = self._request(hotkey)
            r.state, r.reason, r.decided_ms, r.by = "revoked", why, self.now_ms(), "operator"
            m = self.miners.get(r.hotkey)
            freed = ""
            if m is not None:
                m.key_id, m.admitted, m.admission_ms = "", False, 0
                freed = self._free_job(m, "the operator revoked the miner's key", "revoked")
            self._queue_revoke(r.hotkey)
            for job in self.jobs.values():
                if job.kind == "admission" and job.target == r.hotkey and job.state == "queued":
                    job.state = "done"
                    job.result = {"label": "not admitted", "charge": False, "why": "revoked"}
                if job.kind == "improvement" and job.target == r.hotkey and job.state == "queued":
                    self._end_improvement(job, None, report="failed", why="revoked")
            self.log(f"key revoked by the operator: {r.hotkey}: {why}")
            out = asdict(r)
            out["freed_job"] = freed
        self._spawn(self._close_grants)
        return out

    def release(self, job_id: str, reason: str) -> dict[str, Any]:
        """The operator takes a client job back from the miner working it (a miner
        locked out of its own key held a client's job with no way to work it): the attempt ends
        without scoring anyone (``released``, uncounted), the miner is told to stop as for a cancel,
        and the job goes back to the queue for a miner that has not tried it, which gets the whole
        deadline from its own accept. The miner keeps its key and its admission."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("a release says why, for the record")
        with self._mut():
            job = self.jobs.get(str(job_id or ""))
            a = job.current if job else None
            if (
                job is None
                or a is None
                or job.kind != "client"
                or job.state not in ("assigned", "working")
            ):
                raise DeskError("no client job being worked by that id", 404)
            m = self.miners.get(a.hotkey)
            if m is None or m.job != job.job:
                raise DeskError("that job's miner does not hold it now", 409)
            m.cancelled_job, m.cancelled_ms, m.after_cancel = job.job, self.now_ms(), True
            self._free_job(m, f"taken back by the operator: {why}", "released")
            self.log(f"job {job.job} released from {a.hotkey} by the operator: {why}")
            out = {
                "job": job.job,
                "released_from": a.hotkey,
                "state": self.status(job.job)["state"],
            }
        self.tick()
        return out

    def clear(
        self,
        hotkeys: Iterable[str],
        reason: str,
        *,
        before_ms: int = 0,
        kinds: Iterable[str] = CLEAR_KINDS,
    ) -> dict[str, Any]:
        """The operator clears miners' failure record (failures the network caused, not the miners):
        for each hotkey,

        - every client-lane outcome of these ``kinds`` that did not pass and ended before
          ``before_ms`` (now when 0) is made VOID, at any age the ledger holds -- it counts for
          nothing in the rating, the weight and the record, stays on file with the reason, and a
          published report recomputes the same way (the void of :meth:`void`, beyond one job's
          rejections);
        - the lifetime failure counters (`CLEARED_COUNTERS`) are zeroed and the abuse policy's marks
          (``abuse_seen``) forgotten, so no strike follows from them; the stats' frozen day rows
          before ``before_ms`` lose their timeouts;
        - passes, deliveries, improvement tries, ``assigned``, a current block and the key are never
          touched.

        Answers, per hotkey, what was voided and what each counter read before."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("a clear says why, for the record")
        hks = list(dict.fromkeys(str(h).strip() for h in hotkeys if str(h or "").strip()))
        if not hks:
            raise DeskError("name the hotkeys to clear")
        if len(hks) > CLEAR_MAX_HOTKEYS:
            raise DeskError(f"at most {CLEAR_MAX_HOTKEYS} hotkeys at once")
        kinds = tuple(dict.fromkeys(str(k) for k in kinds))
        if not kinds or any(k not in CLEARABLE_KINDS for k in kinds):
            raise DeskError(f"kinds are some of {', '.join(CLEARABLE_KINDS)}")
        now = self.now_ms()
        before = int(before_ms or 0) or now
        if before > now:
            raise DeskError("before_ms is in the future")
        out: list[dict[str, Any]] = []
        with self._mut():
            for hk in hks:
                done = self.ledger.void_failures(
                    hk, f"operator clear: {why}", kinds, before_ms=before, at_ms=now
                )
                counters = {name: int(getattr(self, name).pop(hk, 0)) for name in CLEARED_COUNTERS}
                seen = self.abuse_seen.pop(hk, None)
                self.strike_basis.pop(hk, None)
                days = self._clear_day_timeouts(hk, before)
                m = self.miners.get(hk)
                out.append(
                    {
                        "hotkey": hk,
                        "voided": [
                            {"job": o.job, "kind": o.kind, "ended_ms": o.ended_ms}
                            for o in sorted(done, key=lambda o: (o.ended_ms, o.job))
                        ],
                        "counters_before": {k: v for k, v in counters.items() if v},
                        "abuse_seen_cleared": bool(seen),
                        "day_rows_cleared": days,
                        "blocked_until_ms": int(m.blocked_until_ms) if m is not None else 0,
                    }
                )
        for row in out:
            self.log(
                f"miner {row['hotkey']}: failures cleared by the operator"
                f" ({len(row['voided'])} voided,"
                f" counters {row['counters_before'] or 'already 0'}): {why}"
            )
        return {"reason": why, "before_ms": before, "kinds": list(kinds), "miners": out}

    def _clear_day_timeouts(self, hotkey: str, before_ms: int) -> int:
        """Inside a mutation: the stats' frozen day rows (`stats.MinerStats.roll`) of ``hotkey`` for
        days before ``before_ms`` lose their timeouts (the only failure a day row counts). Answers
        how many rows changed."""
        if self.store is None:
            return 0
        changed = 0
        for key, row in self.store.items("miner_day").items():
            day, _, hk = key.partition("/")
            if hk != hotkey or not int(row.get("timeouts") or 0):
                continue
            if calendar.timegm(time.strptime(day, "%Y-%m-%d")) * 1000 >= before_ms:
                continue
            self.store.put("miner_day", key, {**row, "timeouts": 0})
            changed += 1
        return changed

    def void(self, job_id: str, reason: str, kind: str = "reject") -> dict[str, Any]:
        """The operator voids every rejection of a client job (a miner rightly
        declined briefs that said nothing to build, and each still scored 0): each counts for
        nothing from now on -- out of its miner's record and weight -- and is taken out of the
        rejection counts (telemetry, :meth:`enforce`; one another miner had overturned is no longer
        counted overturned). Saved with the outcome, so a restart and a report's recompute agree.
        Only a rejection still in the ledger's window can be voided; voiding twice changes nothing.
        Deliveries and other failures are never touched.

        ``kind="copy"``: the copy verdicts of the job instead (the copy check judged an honest
        output a copy): each counts for nothing, and is taken out of its miner's copy count (the
        abuse policy and the stats) the same way.

        ``kind="gate"``: the gate failures of the job instead, client or improvement lane -- a
        failure the platform caused, not the miner (a storage cap that counted Watt's own cache,
        6 Dec 2026): each counts for nothing in the record, the weight and the stats, and a client
        job's is taken out of its miner's gate-failure count. One job, not a miner's whole record
        (that is :meth:`clear`)."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("a void says why, for the record")
        if kind not in VOID_KINDS:
            raise DeskError(
                "a void is of rejections (reject), copy verdicts (copy) or gate failures (gate)"
            )
        job_id = str(job_id or "")
        noun = {"reject": "rejection", "copy": "copy verdict", "gate": "gate failure"}[kind]
        with self._mut():
            mine = [o for o in self.ledger.outcomes if o.job == job_id and o.kind == kind]
            if not mine:
                raise DeskError(f"no {noun} of that job in the record", 404)
            if kind == "reject":
                done = self._void(job_id, f"operator: {why}", self._cmap())
            elif kind == "copy":
                done = self._void_copies(job_id, f"operator: {why}")
            else:
                done = self._void_gates(job_id, f"operator: {why}")
            out = {
                "job": job_id,
                "kind": kind,
                "voided": [{"hotkey": o.hotkey, "ended_ms": o.ended_ms} for o in done],
                "already_void": len(mine) - len(done),
            }
        hks = ", ".join(sorted({o.hotkey for o in done})) or "none new"
        self.log(f"job {job_id}: {noun}s voided by the operator ({hks}): {why}")
        return out

    def _tally(self, counts: dict[str, int], hotkey: str, job_id: str) -> None:
        """Inside a mutation: one more in ``hotkey``'s failure count ``counts`` (rejected, copied,
        failed), unless the platform excluded ``job_id`` (:meth:`exclude`): a job run on a release
        withdrawn for a fault is the network's failure, never the miner's. (Overturned reads the
        ledger's void rejections, :meth:`.scoring.Ledger.voided`, which an excluded job's are.)"""
        if job_id not in self.ledger.excluded:
            counts[hotkey] = counts.get(hotkey, 0) + 1

    def _void_copies(self, job_id: str, reason: str, at_ms: int = 0) -> list[JobOutcome]:
        """Inside a mutation: void ``job_id``'s copy verdicts in the ledger and take each newly void
        one out of its miner's copy count; a count a strike already acted on (``abuse_seen``) is
        lowered with it, so no later count reads below zero."""
        done = self.ledger.void(job_id, reason, ("copy",), at_ms=at_ms)
        for o in done:
            hk = o.hotkey
            left = max(0, self.copied.get(hk, 0) - 1)
            if left:
                self.copied[hk] = left
            else:
                self.copied.pop(hk, None)
            seen = self.abuse_seen.get(hk)
            if seen is not None and int(seen.get("copies", 0)) > left:
                seen["copies"] = left
        return done

    def _void_gates(self, job_id: str, reason: str, at_ms: int = 0) -> list[JobOutcome]:
        """Inside a mutation: void ``job_id``'s gate failures in the ledger and take each newly
        void client-lane one out of its miner's gate-failure count (``failed``, counted for client
        jobs only); never below zero."""
        done = self.ledger.void(job_id, reason, ("gate",), at_ms=at_ms)
        for o in done:
            if o.lane != "production":
                continue
            left = max(0, self.failed.get(o.hotkey, 0) - 1)
            if left:
                self.failed[o.hotkey] = left
            else:
                self.failed.pop(o.hotkey, None)
        return done

    def _void_confirmed(self, job: Job, cmap: Mapping[str, str]) -> list[JobOutcome]:
        """Inside a mutation, as ``job`` ends declined: when the decline is confirmed -- every
        substantive attempt a rejection, at least two of them, from ``second_opinion.coldkeys``
        distinct coldkeys -- its rejections are made void. A decline by one owner's hotkeys alone
        (the fleet ran out of other owners) is not confirmed: its rejections keep their 0."""
        if job.kind != "client":
            return []
        substantive = [x for x in job.attempts if x.kind in SUBSTANTIVE]
        owners = {self.coldkey(x.hotkey, cmap) for x in substantive}
        if (
            len(substantive) < 2
            or any(x.kind != "reject" for x in substantive)
            or len(owners) < max(1, self.second_opinion.coldkeys)
        ):
            return []
        done = self._void(job.job, "declined", cmap)
        if done:
            self._event("decline-confirmed", job.job, voided=len(done))
        return done

    def _void(
        self, job_id: str, reason: str, cmap: Mapping[str, str], at_ms: int = 0
    ) -> list[JobOutcome]:
        """Inside a mutation: void ``job_id``'s rejections in the ledger and take each newly void
        one out of the rejection counts (and the overturned ones, when another owner's miner
        delivered the job). A count a strike already acted on (``abuse_seen``) is lowered with it,
        so no later count reads below zero."""
        done = self.ledger.void(job_id, reason, ("reject",), at_ms=at_ms)
        job = self.jobs.get(job_id)
        deliverer = (
            str(job.result.get("hotkey") or "")
            if job is not None and job.state == "done" and job.result.get("label") == "delivered"
            else ""
        )
        delivered_ms = min(
            (
                x.ended_ms
                for x in self.ledger.outcomes
                if x.job == job_id and x.hotkey == deliverer and x.kind == "pass"
            ),
            default=0,
        )
        under: dict[str, list[int]] = {}  # per hotkey: [rejections, overturns] its strike counted
        for o in done:
            hk = o.hotkey
            basis = self.strike_basis.get(hk)
            counted = basis is not None and o.ended_ms <= int(basis.get("at_ms", 0))
            if counted:
                under.setdefault(hk, [0, 0])[0] += 1
            self.rejected[hk] = max(0, self.rejected.get(hk, 0) - 1)
            seen = self.abuse_seen.get(hk)
            if seen is not None and int(seen.get("rejected", 0)) > self.rejected[hk]:
                seen["rejected"] = self.rejected[hk]
            if (
                deliverer
                and job is not None
                and self.overturned.get(hk, 0) > 0
                and self._overturns(job, hk, deliverer, cmap)
            ):
                self.overturned[hk] -= 1
                if seen is not None and int(seen.get("overturned", 0)) > self.overturned[hk]:
                    seen["overturned"] = self.overturned[hk]
                if counted and basis is not None and delivered_ms <= int(basis["at_ms"]):
                    under[hk][1] += 1
        for hk, (rejections, overturns) in sorted(under.items()):
            self._lift_voided(hk, job_id, rejections, overturns)
        return done

    def _lift_voided(self, hk: str, job_id: str, rejections: int, overturns: int) -> None:
        """Inside a mutation, as a void takes ``rejections`` (``overturns`` of them overturned)
        out of the counts ``hk``'s running strike was built on (:attr:`strike_basis`): the block
        ends, as :meth:`unblock` ends it, when neither rejection rule would fire on what is left.
        Never a block another rule, a coldkey's rule or Watt's suspension took part in, one a
        later count would also have taken (copies, suspensions, failed entry tests since), nor a
        hotkey no longer approved for its key."""
        basis = self.strike_basis.get(hk)
        if basis is None:
            return
        basis["rejected"] = max(0, int(basis.get("rejected", 0)) - rejections)
        basis["overturned"] = max(0, int(basis.get("overturned", 0)) - overturns)
        m = self.miners.get(hk)
        now = self.now_ms()
        if m is None or m.blocked_until_ms <= now or m.blocked_until_ms != basis.get("until_ms"):
            return
        if not basis.get("rules") or set(basis["rules"]) - {"ratio", "overturned"}:
            return
        counts = self._abuse_counts(hk)
        others = basis.get("others") or {}
        if any(counts[k] > int(others.get(k, 0)) for k in others):
            return
        if not self.approved(hk):
            return
        pol = self.abuse
        r, n, ov = basis["rejected"], int(basis.get("assigned", 0)), basis["overturned"]
        if pol.rejections and (
            _ratio_fires(pol, r, n, float(basis.get("fleet", 0.0)))
            or (pol.overturned and ov >= pol.overturned)
        ):
            return
        strikes = self.strikes.get(hk, 0)
        readmit = (
            not m.admitted
            and m.admission_ms > 0
            and (m.admitted_when_blocked or self._passed_entry_test(hk))
        )
        out = self._lift(m, readmit=readmit)
        self.log(
            f"unblocked: {hk} (strike {strikes} -> {out['strikes']}"
            f"{', readmitted' if readmit else ''}): the rejections its disable counted were "
            f"voided (job {job_id})"
        )
        self._event(
            "unblocked-by-void", job_id, hotkey=hk, strikes=out["strikes"], readmitted=readmit
        )

    def _free_job(self, m: Miner, why: str, kind: str) -> str:
        """Inside a mutation: the job ``m`` holds ends for it without scoring anyone (``kind``,
        uncounted) and goes back to the queue for another miner (the way a deregistration does); a
        grant still being made is dropped by :meth:`_assign`; a verdict being reached at its
        deadline releases it. Answers the job's id ('' when it held none)."""
        job = self.jobs.get(m.job)
        a = job.current if job else None
        held = m.job
        if job is not None and a is not None and a.hotkey == m.hotkey:
            self._spawn(self._freeze_quietly, a.workspace)
            self._fail(job, a, why, kind=kind)
        elif job is None or job.state != "judging":
            m.job = ""
        return held

    def _freeze_quietly(self, ws: str) -> None:
        with contextlib.suppress(PlatformError):
            self.platform.freeze(ws)

    def work(self, hotkey: str, ack: Iterable[str] = ()) -> dict[str, Any]:
        """The miner's poll: its assignment, if it has one, and its lane, rating and the
        threshold between the lanes. With the lanes open, a free miner of the improvement lane
        that polls is asked a device for on the platform (off the lock: it reads the job on a
        later poll).

        ``verdicts`` (only when there are any): the verdicts on its submitted attempts it has not
        acknowledged yet, oldest first, at most :data:`VERDICTS_MAX` (:meth:`_attempt_view`).
        ``ack``: the ids of verdicts it read (a bare job id acknowledges that job's verdict as it
        stands), recorded before the answer is made, so an acknowledged verdict is never told
        again -- unless it changes (a pass the platform then refused, an outcome the operator made
        void: a new id). A miner that restarts is told again what it had not acknowledged."""
        ask = False
        with self._mut():
            m = self._miner(hotkey)
            verdicts = self._verdicts(m, ack)
            job = self.jobs.get(m.job)
            a = job.current if job else None
            # its last job, cancelled by the client: the miner stops working on it
            told: dict[str, Any] = {"cancelled": m.cancelled_job} if m.cancelled_job else {}
            rating = rating_of(self.ledger.ratings(self.now_ms()), hotkey)
            told.update(lane=lane_of(rating), rating=rating, threshold=THRESHOLD)
            if job is None or a is None or a.hotkey != hotkey:
                ask = self._improvement_due(m, told["lane"])
                out = {"job": None, **told}
            else:
                out = {**told, **self._work_view(job, a)}
            if verdicts:
                out["verdicts"] = verdicts
        if ask:
            self._spawn(self._improvement_ask, hotkey)
        return out

    def _verdicts(self, m: Miner, ack: Iterable[str]) -> list[dict[str, Any]]:
        """Inside a mutation: ``ack`` recorded, then the verdicts ``m`` is told on ``work``."""
        views = self._attempt_views(m.hotkey, submitted=True)
        ack = {str(x)[:300] for x in ack if isinstance(x, str) and x}
        if ack:
            seen = set(m.acked)
            for v in views:
                if v["id"] not in seen and (v["id"] in ack or v["job"] in ack):
                    m.acked.append(v["id"])
            m.acked = [x for x in m.acked if x.split("/", 1)[0] in self.jobs][-ACKED_MAX:]
        acked = set(m.acked)
        return [v for v in views if v["id"] not in acked][:VERDICTS_MAX]

    def _attempt_views(self, hotkey: str, *, submitted: bool) -> list[dict[str, Any]]:
        """Under the lock: ``hotkey``'s own attempts as it reads them, the last of each job, oldest
        first. ``submitted``: only the verdicts -- attempts it submitted (from
        :attr:`verdicts_from_ms`) that the validator has judged."""
        last: dict[str, tuple[Job, Attempt]] = {}
        for j in self.jobs.values():
            for x in j.attempts:
                if x.hotkey != hotkey:
                    continue
                if submitted and (not x.submitted_ms or x.submitted_ms < self.verdicts_from_ms):
                    continue
                last[j.job] = (j, x)
        if not last:
            return []
        outcomes = self.ledger.latest_of(hotkey)
        views = [self._attempt_view(j, x, outcomes.get(j.job)) for j, x in last.values()]
        if submitted:
            views = [v for v in views if v["state"] != "judging" and v["submitted_ms"]]
        return sorted(views, key=lambda v: (v["submitted_ms"] or v["assigned_ms"], v["job"]))

    def _attempt_view(self, job: Job, a: Attempt, o: JobOutcome | None) -> dict[str, Any]:
        """Under the lock: one attempt as its miner reads it (``work``'s ``verdicts``, ``POST
        /v1/jobs/verdict``) -- nothing of the client or of another miner beyond what its receipt
        shows. ``state``: assigned | working (its job in hand), judging (submitted, no verdict
        yet; an improvement try until the judge's word is in the ledger), passed, failed, or void
        (counted for nothing: the validator's or the network's side, the client's cancel, or the
        operator's void).
        ``why``: on a failure or a void, what ended it (a gate failure: what the gate found, the
        receipt's words). ``points``: its weight points now (``rating_points``: its rating points),
        None while it has no outcome. ``id``: the verdict's id, what ``work``'s ``ack`` echoes."""
        if not a.kind:
            state = job.state if job.current is a else "judging"
        elif job.kind == "improvement" and a.kind == "pass" and o is None:
            state = "judging"  # passed the gate: the judge compares it with the delivered version
        elif a.kind in UNCOUNTED or a.kind == "cancelled" or (o is not None and o.void):
            # a client's cancel scores nobody (:meth:`cancel` writes no outcome); it is not in
            # UNCOUNTED only because the job ends with it, so no attempt cap applies
            state = "void"
        elif (o.kind if o is not None else a.kind) == "pass":
            state = "passed"
        else:
            state = "failed"
        verdict = (o.kind if o is not None else a.kind) or state
        view: dict[str, Any] = {
            "id": f"{job.job}/{verdict}" + ("/void" if o is not None and o.void else ""),
            "job": job.job,
            "kind": job.kind,
            "state": state,
            "verdict": verdict,
            "passed": state == "passed",
            "points": round(o.w, 4) if o is not None else None,
            "rating_points": round(o.s, 4) if o is not None else None,
            "stage": (o.stage if o is not None and o.stage != "none" else "") or "",
            "assigned_ms": a.assigned_ms,
            "submitted_ms": a.submitted_ms,
        }
        if state in ("failed", "void"):
            why = a.outcome
            if o is not None and o.kind != a.kind and o.kind == "not_better":
                why = "the judge did not put it a level above the delivered version"
            view["why"] = why[:1200]
        if o is not None and o.void:
            view["void"] = o.void[:300]
        return view

    def mine(self, hotkey: str, job_id: str) -> dict[str, Any]:
        """``POST /v1/jobs/verdict {job}``, signed by a miner: its own last attempt at ``job_id``
        (:meth:`_attempt_view`); 404 when it has none, whether or not the job exists."""
        with self._lock:
            job = self.jobs.get(job_id)
            a = (
                next((x for x in reversed(job.attempts) if x.hotkey == hotkey), None)
                if job
                else None
            )
            if job is None or a is None:
                raise DeskError("no such job", 404)
            return self._attempt_view(job, a, self.ledger.latest_of(hotkey).get(job_id))

    def _work_view(self, job: Job, a: Attempt) -> dict[str, Any]:
        """An assignment as its miner reads it on ``work``."""
        return {
            "job": job.job,
            "workspace": a.workspace,
            "brief": job.brief,
            "accepted": bool(a.accepted_ms),
            "accept_by_ms": a.accept_by_ms,
            "deadline_ms": a.deadline_ms,
            # the builder clock (owner 2026-12-16): ``builder_s`` of the builder's own time from
            # ``accepted_ms``, Watt's runs set aside (the builder's harness reads its workspace's
            # clock), up to ``ceiling_ms``; ``deadline_ms`` moves later as the validator reads it
            **self._clock_view(a),
            # the client asked not to be asked questions: decide them, leave none open
            "no_questions": job.no_questions,
            # whether the client allows sub-projects (brief/job.toml; W0233 if false)
            **({"subprojects": job.subprojects} if job.subprojects is not None else {}),
            # a style round: printed shapes only; Watt refuses a change of function (W0220)
            **({"style": True} if job.style.get("baseline") else {}),
            # a round continuing an unfinished one: the workspace starts as that project; the
            # builder may continue it or start over from the base
            **(self._continuation_work(job, a) if job.continuation else {}),
            # an improvement job: the workspace starts as the delivered version; ``base`` is a
            # read-only copy of it, ``level`` and ``notes`` what the judge said of it
            **(self._improvement_work(job, a) if job.kind == "improvement" else {}),
        }

    @staticmethod
    def _improvement_work(job: Job, a: Attempt) -> dict[str, Any]:
        """``work``'s words for an improvement job."""
        level = job.improvement.get("level")
        return {
            "improvement": True,
            "base": {"kind": "delivered", "workspace": a.reference},
            "level": int(level) if isinstance(level, int) else None,
            "notes": dict(job.improvement.get("notes") or {"lines": [], "nudges": []}),
            "no_questions": True,
        }

    @staticmethod
    def _continuation_work(job: Job, a: Attempt) -> dict[str, Any]:
        """``work``'s words for a continuation: its base, the last delivered version (a read-only
        workspace granted beside the job's, ``workspace``) or the brief."""
        if job.continuation.get("base") and a.reference:
            return {"continuation": True, "base": {"kind": "delivered", "workspace": a.reference}}
        return {"continuation": True, "base": {"kind": "brief"}}

    def failures(self, hotkey: str, limit: int = 20) -> list[dict[str, Any]]:
        """The miner's own recent attempts that did not pass, with why (its receipt shows them): a
        gate failure says what the validator's gate found, e.g. a client answer left unrecorded."""
        with self._lock:
            rows = [
                {"job": j.job, "kind": a.kind, "why": a.outcome[:1200], "at_ms": a.submitted_ms}
                for j in self.jobs.values()
                for a in j.attempts
                if a.hotkey == hotkey and a.kind in ("gate", "timeout", "copy", "refused")
            ]
        return sorted(rows, key=lambda r: r["at_ms"])[-limit:]

    def accept(self, hotkey: str, job_id: str) -> dict[str, Any]:
        with self._mut():
            self._miner(hotkey)
            job = self.jobs.get(job_id)
            a = job.current if job else None
            if job is None or a is None or a.hotkey != hotkey or job.state != "assigned":
                self._gone(job, hotkey)
                raise DeskError("no such assignment", 404)
            now = self.now_ms()
            m = self.miners[hotkey]
            m.cancelled_job, m.after_cancel = "", False
            a.accepted_ms = now
            a.deadline_ms = now + self.deadline_s * 1000
            job.state = "working"
            self._event("accepted", job_id, hotkey=hotkey, deadline_ms=a.deadline_ms)
            self._leased_ms = 0  # the platform hears of the builder on the next beat
            return {
                "job": job_id,
                "workspace": a.workspace,
                "deadline_ms": a.deadline_ms,
                **self._clock_view(a),
            }

    def submit(
        self,
        hotkey: str,
        job_id: str,
        workspace: str,
        digest: str,
        summary: str = "",
        setup: str = "",
        host_refused: str = "",
    ) -> dict[str, Any]:
        """The hand-over. ``summary``, optional: the builder's own words on what blocks delivery
        (shown to the client when the round ends not finished). ``setup``, optional: the miner's
        own label for the setup it built with (a free label, kept with the attempt).
        ``host_refused``, optional: the builder stopped because the platform refused its Watt runs'
        results (the why a run answer's ``host_refused`` gave); the validator's own guard run on
        its fork reproduces it, and only then is the round blocked by the platform."""
        from .improvement import clean_setup  # noqa: PLC0415

        with self._mut():
            self._miner(hotkey)
            job = self.jobs.get(job_id)
            a = job.current if job else None
            if (
                job is None
                or a is None
                or a.hotkey != hotkey
                or job.state != "working"
                or a.workspace != workspace
            ):
                self._gone(job, hotkey)
                raise DeskError("no such job in progress for this hotkey", 404)
            a.submitted_ms, a.digest = self.now_ms(), str(digest or "")[:100]
            a.summary = " ".join(str(summary or "").split())[:SUMMARY_MAX]
            a.setup = clean_setup(setup)
            a.host_refused = " ".join(str(host_refused or "").split())[:500]
            job.state = "judging"
            # the miner's part is over: it is free for another job while the validator judges this
            # one (``max_inflight`` still counts the judgement)
            m = self.miners[hotkey]
            a.clock_before_ms = m.free_ms
            self._release(hotkey, job_id)
            a.clock_set_ms = m.free_ms
            self._leased_ms = 0
            self._event(
                "submitted",
                job_id,
                hotkey=hotkey,
                digest=a.digest,
                on_time=a.submitted_ms <= a.deadline_ms,
                summary_chars=len(a.summary),
                host_refused=bool(a.host_refused) or None,
            )
        self._start_judge(job, a)
        return {"job": job_id, "state": "judging"}

    @staticmethod
    def _gone(job: Job | None, hotkey: str) -> None:
        """410 for a call on a job its client cancelled, by a miner that worked on it."""
        if (
            job is not None
            and job.state == "done"
            and job.result.get("label") == "cancelled"
            and any(x.hotkey == hotkey for x in job.attempts)
        ):
            raise DeskError("the client cancelled this job: stop working on it", 410)

    def _start_judge(self, job: Job, a: Attempt) -> None:
        with self._lock:
            if job.job in self._judging:
                return
            self._judging.add(job.job)
        self._spawn(self._judge, job, a)

    def reject(self, hotkey: str, job_id: str, category: str, message: str) -> dict[str, Any]:
        """The agent declines the assignment (the scope guide: not allowed, or not capable), with
        a message the client reads if the job ends declined. The job goes to a second miner, which
        decides on its own and is not shown the first one's message. On a job whose client asked not
        to be asked questions the builder assumes and records what it can; a need the client asked
        for that no device can keep is declined here as not capable (Watt refuses a delivery that
        leaves it unmet, W0249), with what could be built instead.

        **An improvement job**: the miner rejects the device, and only BEFORE it accepts the job
        (409 ``improvement_accepted`` after: an accepted try ends with a result or a failure,
        which counts 0). It is never served that device again (the platform keeps the
        rejection), nothing is counted -- no outcome, no rejection telemetry -- and the miner is
        free at once. A category and a message are optional."""
        with self._lock:
            held = self.jobs.get(job_id)
            improvement = held is not None and held.kind == "improvement"
        if improvement:
            return self._reject_device(hotkey, job_id, category, message)
        if category not in CATEGORIES:
            raise DeskError("category is not-allowed or not-capable")
        text = " ".join(str(message or "").split())[:2000]
        if not text:
            raise DeskError("a rejection says why, for the client")
        with self._mut():
            self._miner(hotkey)
            job = self.jobs.get(job_id)
            a = job.current if job else None
            if job is None or a is None or a.hotkey != hotkey:
                self._gone(job, hotkey)
                raise DeskError("no such assignment", 404)
            self._spawn(self._freeze_quietly, a.workspace)
            a.category, a.message = category, text
            self._tally(self.rejected, hotkey, job_id)
            self._event("rejected", job_id, hotkey=hotkey, category=category)
            self._leased_ms = 0  # no builder now: the platform hears so on the next beat
            self._fail(job, a, f"rejected ({category})", kind="reject")
        self.tick()
        return {"job": job_id, "state": self.status(job_id)["state"]}

    def _reject_device(
        self, hotkey: str, job_id: str, category: str, message: str
    ) -> dict[str, Any]:
        """A miner rejects the device of its improvement job (:meth:`reject`), before accepting
        it: once accepted, a rejection would be a way round a failed try's 0."""
        with self._mut():
            self._miner(hotkey)
            job = self.jobs.get(job_id)
            a = job.current if job else None
            if job is None or a is None or a.hotkey != hotkey:
                raise DeskError("no such assignment", 404)
            if job.state != "assigned" or a.accepted_ms:
                raise DeskError(
                    "an improvement device is rejected before its job is accepted: an accepted "
                    "try ends with a result, or fails",
                    409,
                    "improvement_accepted",
                )
            self._spawn(self._freeze_quietly, a.workspace)
            a.category = category if category in CATEGORIES else ""
            a.message = " ".join(str(message or "").split())[:2000]
            a.outcome, a.kind = "rejected the device", "reject"
            self._event("device-rejected", job_id, hotkey=hotkey)
            self._end_improvement(job, a, report="reject", why="the miner rejected the device")
        return {"job": job_id, "state": "done", "rejected": True}

    def telemetry(self) -> dict[str, dict[str, Any]]:
        """Rejections per miner, and how many another miner then passed. A rate over twice the
        fleet's (with at least 5), or 3 overturned rejections, is flagged: a miner shedding hard
        work."""
        fleet = sum(self.rejected.values()) / (sum(self.assigned.values()) or 1)
        out: dict[str, dict[str, Any]] = {}
        for hk, n in self.assigned.items():
            r, ov = self.rejected.get(hk, 0), self.overturned.get(hk, 0)
            rate = r / n
            out[hk] = {
                "assigned": n,
                "rejected": r,
                "overturned": ov,
                "rate": round(rate, 3),
                "flagged": (r >= 5 and rate > 2 * fleet) or ov >= 3,
            }
        return out

    # -- watch (observability only: nothing here changes a score) --------------------------------

    def _watch_pair(self, pair: dict[str, Any]) -> None:
        """One copy comparison (inside the judging mutation): kept for the hourly report."""
        self.watch_pairs.append(pair)
        if len(self.watch_pairs) > WATCH_PAIRS:
            over = len(self.watch_pairs) - WATCH_PAIRS
            del self.watch_pairs[:over]
            self.watch_dropped += over

    def watch(self, coldkey_by_hotkey: Mapping[str, str]) -> dict[str, Any]:
        """Observations for calibrating the anti-abuse thresholds, published in the hourly report:

        - ``copy_pairs``: every copy comparison since the last report -- Jaccard ``similarity``
          and ``containment`` of the distinctive features, their ``sizes``, how many features the
          learned common set removed (``common``), what decided (``decided_by``) and the verdict
          (``copy``) -- and ``copy_policy``, the thresholds they were judged by;
        - ``endings_by_coldkey``: per coldkey, the declined, out-of-reach and not-finished endings
          its hotkeys took part in over the desk's 7-day memory, and ``same_coldkey_endings``:
          those whose ending attempts all came from one coldkey (colluding hotkeys; none can end so
          while ``second_opinion.coldkeys`` is 2 or more);
        - ``by_coldkey``: per coldkey, its hotkeys' assignments, rejections, overturned
          rejections, gate failures, copies and delivered jobs (the per-owner rejection rule);
        - ``admitted_by_coldkey``: the admitted hotkeys per coldkey, and ``proven``: the hotkeys
          with a delivered client job (genesis weights);
        - ``disabled``: the disables since the last report;
        - ``delivery_refusals``: delivered results the platform refused on provenance since the
          last report (a security ALERT each; their jobs' scores withdrawn).

        A hotkey with no known coldkey is grouped as ``unknown:<hotkey>``."""

        def ck(hk: str) -> str:
            return coldkey_by_hotkey.get(hk) or f"unknown:{hk}"

        with self._lock:
            endings: dict[str, dict[str, Any]] = {}
            same: list[dict[str, Any]] = []
            for j in self.jobs.values():
                label = str(j.result.get("label") or "") if j.state == "done" else ""
                if j.kind != "client" or label not in ENDINGS:
                    continue
                ending = [
                    a.hotkey
                    for a in j.attempts
                    if a.kind in SUBSTANTIVE or (a.kind == "timeout" and a.accepted_ms)
                ]
                key = ENDINGS[label]
                for c in sorted({ck(h) for h in ending}):
                    row = endings.setdefault(
                        c, {"declined": 0, "out_of_reach": 0, "not_finished": 0, "hotkeys": []}
                    )
                    row[key] += 1
                    row["hotkeys"] = sorted(set(row["hotkeys"]) | {h for h in ending if ck(h) == c})
                if len(ending) >= 2 and len({ck(h) for h in ending}) == 1:
                    same.append({"job": j.job, "label": label, "coldkey": ck(ending[0])})
            admitted: dict[str, list[str]] = {}
            for m in self.miners.values():
                if m.admitted:
                    admitted.setdefault(ck(m.hotkey), []).append(m.hotkey)
            tallies = {
                "assigned": self.assigned,
                "rejected": self.rejected,
                "overturned": self.overturned,
                "gate_failed": self.failed,
                "copies": self.copied,
                "delivered": self.delivered,
            }
            by_coldkey: dict[str, dict[str, Any]] = {}
            for name, counts in tallies.items():
                for hk, n in counts.items():
                    row = by_coldkey.setdefault(
                        ck(hk), {"hotkeys": [], **dict.fromkeys(tallies, 0)}
                    )
                    row[name] += n
                    if hk not in row["hotkeys"]:
                        row["hotkeys"].append(hk)
            for row in by_coldkey.values():
                row["hotkeys"].sort()
            return {
                "copy_pairs": list(self.watch_pairs),
                "copy_pairs_dropped": self.watch_dropped,
                "copy_policy": asdict(self.copies.policy),
                "endings_by_coldkey": endings,
                "same_coldkey_endings": same,
                "by_coldkey": dict(sorted(by_coldkey.items())),
                "proven": sorted(h for h, n in self.delivered.items() if n > 0),
                "admitted_by_coldkey": {k: sorted(v) for k, v in sorted(admitted.items())},
                "disabled": list(self.disabled_log),
                "delivery_refusals": list(self.delivery_refusals),
            }

    def clear_watch(self, pairs: int) -> None:
        """After the hour's report took :meth:`watch`: drop what it published (``pairs`` copy
        comparisons; ones recorded since stay for the next report)."""
        with self._mut():
            del self.watch_pairs[: max(0, pairs)]
            self.watch_dropped = 0
            self.disabled_log.clear()
            self.delivery_refusals.clear()

    # -- jobs --------------------------------------------------------------------------------------

    def create(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """A job the validator CLAIMED from the platform's queue (``claim``), ready to assign. Not
        an
        entry point for the platform: the platform does not push jobs, the validator pulls them."""
        privacy = str(body.get("privacy") or "public")
        if privacy not in ("public", "opt-in"):
            raise DeskError(
                "private jobs never reach miners unless the client opts in (DESIGN.md section 12)",
                403,
            )
        brief = str(body.get("brief") or "")
        seed = str(body.get("seed") or "")
        if not brief.strip() and not seed:
            raise DeskError("a job needs a brief (or a seed project to continue)")
        # an "effort" in the body (older platforms send one) is ignored: every job has one deadline
        job_id = str(body.get("job") or f"job-{secrets.token_hex(8)}")
        exclude = [str(x) for x in body.get("exclude") or []]
        rerun_of = str(body.get("rerun_of") or "")
        with self._mut():
            old = self.jobs.get(job_id)
            if old is not None and old.state == "done" and old.result.get("lost"):
                # claimed again after the platform took it back (a lapsed lease): a fresh round of
                # the same job -- its earlier attempts kept as history (the lost one uncounted)
                old.brief, old.seed = brief, seed
                old.no_questions = body.get("no_questions") is True
                old.subprojects = _flag(body.get("subprojects"))
                old.style = _style_of(body.get("style"))
                old.continuation = _continuation_of(body.get("continuation"))
                old.calibration = _calibration_of(body.get("calibration"))
                old.credit = self._credit_checked(job_id, body.get("remix_credit"))
                old.lineage = _lineage_of(body.get("lineage"))
                old.priority = body.get("priority") is True
                old.state, old.result, old.closed = "queued", {}, False
                old.queued_ms = self.now_ms()
                if job_id in self._outbox:
                    self._outbox.remove(job_id)
                self._outbox_retry.pop(job_id, None)
                self._final.discard(job_id)
                self._event("reclaimed", job_id, attempts=len(old.attempts))
                return self.status(job_id)
            if old is not None:
                return self.status(job_id)
            if rerun_of:
                # A re-run is a new job at the normal price, sent to a different miner; on the
                # first job it is recorded as the client's signal, not scored.
                old = self.jobs.get(rerun_of)
                if old is not None:
                    exclude += [a.hotkey for a in old.attempts]
                self.ledger.signal(rerun_of, {"kind": "rerun", "at_ms": self.now_ms()})
            self.jobs[job_id] = Job(
                job=job_id,
                brief=brief,
                privacy=privacy,
                seed=seed,
                prefer=str(body.get("prefer") or ""),
                exclude=exclude,
                created_ms=self.now_ms(),
                queued_ms=self.now_ms(),
                no_questions=body.get("no_questions") is True,
                subprojects=_flag(body.get("subprojects")),
                style=_style_of(body.get("style")),
                continuation=_continuation_of(body.get("continuation")),
                calibration=_calibration_of(body.get("calibration")),
                credit=self._credit_checked(job_id, body.get("remix_credit")),
                lineage=_lineage_of(body.get("lineage")),
                priority=body.get("priority") is True,
            )
        return self.status(job_id)

    def _credit_checked(self, job_id: str, value: Any) -> list[dict[str, str]]:
        """A claim's credit against this validator's own record (:func:`_credit_of` for its form):
        an entry naming a job this validator ran is kept only when that job was delivered by that
        hotkey. A job it does not know (before its state began) is the platform's word. A dropped
        entry is an ALERT: the platform's record and the validator's disagree."""
        kept: list[dict[str, str]] = []
        for entry in _credit_of(value):
            known = self.jobs.get(entry["job"])
            if known is not None and (
                known.result.get("label") != "delivered"
                or known.result.get("hotkey") != entry["hotkey"]
            ):
                self._event("credit-refused", job_id, of=entry["job"], hotkey=entry["hotkey"])
                logging.getLogger("cadmind_einstein.desk").warning(
                    "ALERT: claim %s credits %s for job %s, not seen delivered here",
                    job_id,
                    entry["hotkey"],
                    entry["job"],
                )
                continue
            kept.append(entry)
        return kept

    def admission(self, hotkey: str) -> dict[str, Any]:
        """A miner's entry test: a job assigned to it alone, once a day -- a small device from a
        client-style brief (``admission_brief``), with the one job deadline, and with no client to
        ask (``no_questions``: the builder decides every open
        question). It passes only through the client jobs' gate (:meth:`_gate`: deliverable on the
        validator's own guard run, no unproven must; and :meth:`_answers_gate`: no client decision
        left open), submitted before its deadline. Passing admits the miner; only admitted miners
        get client jobs and weight. Under manual approval only an approved key holder may ask.

        **With the lanes open the entry test is retired**: an approved, keyed hotkey is answered
        ``{"admitted": true, "retired": true, "lane", "rating"}`` and no test is made. Its rating
        decides its lane from then on."""
        with self._mut():
            m = self._miner(hotkey)
            if not self.approved(hotkey):
                raise DeskError("your agent key is not approved yet: ask for it first", 403)
            if not m.key_id:
                raise DeskError("ask for your agent key first")
            if self.lanes_open:
                rating = rating_of(self.ledger.ratings(self.now_ms()), hotkey)
                return {
                    "admitted": True,
                    "retired": True,
                    "lane": lane_of(rating),
                    "rating": rating,
                }
            if m.admitted:
                return {"admitted": True}
            now = self.now_ms()
            # On hold the entry test is still given: a miner is ready on the day
            # the subnet opens; client jobs and weight stay held.
            if now - m.admission_ms < 86_400_000:
                live = [
                    j for j in self.jobs.values() if j.kind == "admission" and j.target == hotkey
                ]
                if live:
                    return self.status(live[-1].job)
                raise DeskError("one admission test a day", 429)
            m.admission_ms = now
            job_id = f"admission-{secrets.token_hex(6)}"
            self.jobs[job_id] = Job(
                job=job_id,
                brief=self.admission_brief,
                kind="admission",
                no_questions=True,
                target=hotkey,
                created_ms=now,
                queued_ms=now,
            )
        self.tick()
        return self.status(job_id)

    # -- improvement jobs (a delivered device improved by a miner of the improvement lane) -------

    def _fallback(self, ratings: Mapping[str, float], now: int) -> bool:
        """Inside the lock, lanes open: whether NO eligible miner (registered, approved, keyed,
        not blocked) that polled within :data:`PRODUCTION_SEEN_S` has a production rating. Client
        jobs then go to the highest-rated free approved miner instead of waiting for a lane
        nobody is in. A production miner that stopped polling is not waited for; one that polls
        and is busy is."""
        reg = set(self.registered())
        return not any(
            m.key_id
            and now - m.last_seen_ms <= PRODUCTION_SEEN_S * 1000
            and (m.hotkey in reg or not reg)  # before the first metagraph read: each hour checks
            and m.hotkey not in self.excluded
            and m.blocked_until_ms <= now
            and self.approved(m.hotkey)
            and lane_of(rating_of(ratings, m.hotkey)) == "production"
            for m in self.miners.values()
        )

    def _improvement_due(self, m: Miner, lane: str) -> bool:
        """Inside a mutation: whether the platform is to be asked a device for ``m`` now -- the
        lanes are open, the validator has a judge (no judge, no filter), the subnet is not on
        hold, and ``m`` is a keyed, approved, unblocked miner of the improvement lane with no job
        and nothing of its own still being asked for. Improvement jobs run on spare places only.
        While no miner at all has a production rating, none is served while a client job waits
        (that job goes to one of these miners). True marks the ask as made."""
        hk, now = m.hotkey, self.now_ms()
        if not self.lanes_open or self.hold or lane != "improvement":
            return False
        if not self.improvement_book.active:
            return False
        if m.job or not m.key_id or m.blocked_until_ms > now or not self.approved(hk):
            return False
        if hk in self._improvement_asking or self._improvement_wait.get(hk, 0) > now:
            return False
        if self._held_off(hk, now) or now - m.cancelled_ms < self.cancel_cooloff_s * 1000:
            return False
        if now < self._grant_pause_ms or self._inflight(improvement=True) >= self.max_inflight:
            return False
        if any(
            j.kind == "improvement" and j.target == hk and j.state != "done"
            for j in self.jobs.values()
        ):
            return False
        waiting = any(j.kind == "client" and j.state == "queued" for j in self.jobs.values())
        if waiting and self._fallback(self.ledger.ratings(now), now):
            return False
        self._improvement_asking.add(hk)
        return True

    def _improvement_ask(self, hotkey: str) -> None:
        """In the pool, off the lock: ask the platform the next device for ``hotkey`` and queue
        the try as an improvement job assigned to it alone. A miner the platform has no device
        for, or whose open try is one this validator already holds (it is still being judged),
        is not asked for again for :data:`IMPROVEMENT_ASK_S`."""
        wait_s = IMPROVEMENT_ASK_S
        try:
            try:
                got = self.platform.improvement_next(hotkey)
            except PlatformError as e:
                if e.status not in (404, 429):
                    wait_s = IMPROVEMENT_PAUSE_S
                    self._say(
                        f"improvement-next:{e.code or e.status}",
                        f"improvement: no device for {hotkey[:10]} ({e.status} "
                        f"{e.code or 'no code'}: {' '.join(str(e).split())[:200]})",
                    )
                return
            tid, brief = str(got.get("try_id") or ""), str(got.get("brief") or "")
            device = str(got.get("job") or "")[:100]
            if not IMPROVEMENT_ID.match(tid) or not brief.strip() or not device:
                self._say("improvement-next:malformed", "improvement: a malformed device answer")
                return
            # the level and notes of the very base vote the result will be compared with (0.6.34),
            # else the lane's
            target = self.improvement_book.target_for(device, got.get("level"), got.get("finding"))
            level, notes = target["level"], target["notes"]
            with self._mut():
                m = self.miners.get(hotkey)
                if tid in self.jobs or self.improvement_book.known(tid):
                    return  # its open try, already here (being worked or judged)
                if m is None or m.job or not m.key_id or not self.lanes_open:
                    return  # no longer free: the platform frees a try that gets no grant
                now = self.now_ms()
                self.jobs[tid] = Job(
                    job=tid,
                    brief=brief,
                    kind="improvement",
                    no_questions=True,
                    target=hotkey,
                    created_ms=now,
                    queued_ms=now,
                    lineage=[device, *_lineage_of(got.get("lineage"))],
                    improvement={
                        "device": device,
                        "level": level if isinstance(level, int) else None,
                        "notes": notes,
                        "base": target["base"],
                    },
                )
                wait_s = 0.0
                self._event(
                    "improvement-queued",
                    tid,
                    hotkey=hotkey,
                    device=device,
                    level=level if isinstance(level, int) else None,
                    base=target["base"],
                    lane_level=got.get("level") if got.get("level") != level else None,
                    existing=got.get("existing") is True or None,
                )
        finally:
            with self._lock:
                self._improvement_asking.discard(hotkey)
                if wait_s:
                    self._improvement_wait[hotkey] = self.now_ms() + int(wait_s * 1000)
        self.tick()

    def _end_improvement(
        self,
        job: Job,
        a: Attempt | None,
        *,
        report: str,
        why: str,
        fork: str = "",
        verdict: Mapping[str, Any] | None = None,
        on_time: bool = False,
    ) -> None:
        """Inside a mutation: an improvement job ends on the desk -- never sent to another miner.
        ``report`` says what its record asks of the improvement book: ``judge`` (it passed the
        gate: its copy, ``fork``, is voted on beside the delivered version, and the result
        offered or reported not better), ``failed`` (reported failed: the device goes back on the
        lane), ``reject`` (its miner rejected the device) or ``none`` (nothing to say: the
        platform already let the try go). The ledger's outcome is not written here: a failed
        try's by :meth:`_fail`, a judged one's when the platform answered
        (:meth:`_improvement_outcome`)."""
        if a is not None:
            self._release(a.hotkey, job.job)
            self._drop_gate(job.job, a, keep_fork=report == "judge")
        job.state = "done"
        job.result = {"label": "improvement", "charge": False, "outcome": report, "why": why}
        end = (a.submitted_ms or a.deadline_ms or self.now_ms()) if a is not None else 0
        minutes, wall_s = None, 0.0
        if a is not None and a.accepted_ms:
            wall_s = max(0, end - a.accepted_ms) / 1000
            minutes = round(wall_s / 60, 1)
        if report != "none":
            self.improvement_book.ended(
                {
                    "try_id": job.job,
                    "hotkey": job.target,
                    "device": str(job.improvement.get("device") or ""),
                    "level": job.improvement.get("level"),
                    "report": report,
                    "kind": a.kind if a is not None else "",
                    "why": why[:1200],
                    "workspace": fork if report == "judge" else "",
                    "digest": str((verdict or {}).get("digest") or ""),
                    "stage": str((verdict or {}).get("stage") or ""),
                    "watt": str((verdict or {}).get("watt") or ""),
                    "minutes": minutes,
                    "wall_s": wall_s,
                    "on_time": on_time,
                    "created_ms": job.created_ms,
                    "ended_ms": self.now_ms(),
                }
            )
        self._event("ended", job.job, label="improvement", hotkey=job.target, outcome=report)

    def _improvement_outcome(
        self, row: Mapping[str, Any], kind: str, levels: Mapping[str, Any]
    ) -> None:
        """The improvement book's word on a judged try, once the platform answered: its outcome
        in the ledger. ``pass``: the platform took the offer (0.5 rating points and 0.25 weight
        points while it is pending). ``not_better`` (not a level above the delivered version)
        and ``refused`` (the platform refused the workspace) score 0. Written once per try."""
        tid, hk = str(row["try_id"]), str(row["hotkey"])
        # served one level and judged against another (`ImprovementBook._judge`): a result not a
        # level higher counts for nothing -- its miner improved toward a target that was not the one
        # it is compared with
        mismatch = bool(row.get("mismatch")) and kind == "not_better"
        with self._mut():
            if any(o.job == tid and o.hotkey == hk for o in self.ledger.outcomes):
                return
            self.ledger.add(
                JobOutcome(
                    job=tid,
                    hotkey=hk,
                    ended_ms=self.now_ms(),
                    accepted=True,
                    on_time=bool(row.get("on_time")),
                    deliverable=True,
                    stage=str(row.get("stage") or ""),
                    wall_s=float(row.get("wall_s") or 0.0),
                    kind=kind,
                    lane="improvement",
                    device=str(row.get("device") or ""),
                    levels=dict(levels),
                    void=(
                        f"served as level {row.get('level')},"
                        f" judged against level {levels.get('base')}"
                        if mismatch
                        else ""
                    ),
                    void_ms=self.now_ms() if mismatch else 0,
                )
            )
            if kind == "pass":
                self.improved[hk] = self.improved.get(hk, 0) + 1
            self._event(
                "improvement-judged",
                tid,
                hotkey=hk,
                kind=kind,
                base=levels.get("base"),
                result=levels.get("result"),
            )

    def signal(self, job_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """The client's reaction to a delivered job, from the platform: download, stars (1-5),
        change, or a refund the platform granted (``quality``: true when it was granted for the
        delivery's quality, false otherwise). The client's latest rating or quality refund decides
        the job's points, and a download only while there is neither
        (:func:`.scoring.client_points`); a change or another refund is recorded, not scored. A
        download by someone other than the job's client (``by: "visitor"``, a public project's
        reader) is recorded as that and never scored: only the job's own client scores. A
        ``trust`` the platform may send is ignored: free and paid
        clients count the same.

        **An improvement's offer** (``job``: its try id) takes the client's answer -- accepted,
        try_again, not_interested -- or withdrawn (the platform's); the first is final. Once
        accepted, the stars and refunds of the accepted version come with the same try id and
        are read as a delivered job's. Every signal is dated as it arrives: the change of
        points it makes is paid in the week it is dated, whatever the job's age. 404 for a job
        or a try this validator holds no passing outcome of; 400 for an offer's answer on a
        client job.

        ``forget`` (the client deleted the job: :meth:`forget`) and ``exclude`` (the job ran on a
        release withdrawn for a fault: :meth:`exclude`) are the platform's word on any job."""
        kind = str(body.get("kind") or "")
        if kind == "forget":
            return self.forget(job_id)
        if kind == "exclude":
            return self.exclude(job_id, body.get("release"), body.get("reason"))
        if kind not in (*CLIENT_SIGNALS, *OFFER_SIGNALS):
            raise DeskError(
                "kind is download, stars, change or refund (a re-run is a new job with "
                "rerun_of), an offer's answer: accepted, try_again, not_interested, withdrawn, "
                "or forget or exclude"
            )
        sig: dict[str, Any] = {"kind": kind, "at_ms": self.now_ms()}
        if kind == "download" and body.get("by") == "visitor":
            sig["by"] = "visitor"
        if kind == "stars":
            stars = int(body.get("stars") or 0)
            if not 1 <= stars <= 5:
                raise DeskError("stars are 1 to 5")
            sig["stars"] = stars
        if kind == "refund":
            if not isinstance(body.get("quality"), bool):
                raise DeskError("a refund says quality: true or false")
            sig["quality"] = body["quality"]
        with self._mut():
            o = self.ledger.find(job_id)
            if o is None:
                raise DeskError("no delivered job by that id", 404)
            if kind in OFFER_SIGNALS and o.lane != "improvement":
                raise DeskError("an offer's answer is for an improvement try, not a client job")
            first = kind == "accepted" and not any(
                x.get("kind") in OFFER_SIGNALS for x in o.signals
            )
            s = self.ledger.signal(job_id, sig)
            if first:
                self.improvements_accepted[o.hotkey] = (
                    self.improvements_accepted.get(o.hotkey, 0) + 1
                )
        return {"job": job_id, "score": s, "weight": o.w, "event": o.parts.get("event")}

    def forget(self, job_id: str) -> dict[str, Any]:
        """The platform says the job's client deleted it (the ``forget`` signal): its calibration
        archive goes, and nothing more is archived of it (:meth:`.archive.Archive.forget`). The
        store's own rows age out as before (``DONE_KEEP_MS``); its scores are in the reports."""
        gone = self.archive.forget(job_id) if self.archive is not None else False
        if self.shadow is not None:
            self.shadow.forget(job_id)
        self._event("forgotten", job_id, archive=bool(gone))
        return {"job": job_id, "forgotten": True}

    def exclude(self, job_id: str, release: Any, reason: Any) -> dict[str, Any]:
        """The platform excluded the job (the ``exclude`` signal): it was run on a release the
        operator withdrew for a fault, so it counts for nobody. Every outcome of it, recorded or
        still to come, is void (:meth:`.scoring.Ledger.exclude`), published with the release and
        the reason like any void. A job this validator does not know yet is remembered the same
        way; a second exclude changes nothing. The miners' failure counts lose it as an operator's
        void takes them (:meth:`void`: rejections, overturned, copies, gate failures; deliveries
        stay), and an attempt ending after it never adds to them (:meth:`_tally`), so it brings
        no strike."""
        job_id, rel = str(job_id or ""), _clean(release, 100)
        if not job_id or not rel:
            raise DeskError("an exclude names the job and the release")
        why = _clean(reason, REASON_MAX)
        void = f"excluded: release {rel}" + (f": {why}" if why else "")
        now = self.now_ms()
        with self._mut():
            void = str(self.ledger.excluded.get(job_id, {}).get("void") or void)  # the first stays
            done = [
                *self._void(job_id, void, self._cmap(), now),
                *self._void_copies(job_id, void, now),
                *self._void_gates(job_id, void, now),
                *self.ledger.exclude(job_id, void, at_ms=now),
            ]
        hks = sorted({o.hotkey for o in done})
        self._event("excluded", job_id, release=rel, voided=len(done), hotkeys=hks)
        return {"job": job_id, "excluded": True, "voided": len(done)}

    # -- the operator's gate override (docs/GATE-OVERRIDE.md) --------------------------------------

    def override(
        self,
        job_id: str,
        reason: str,
        *,
        deliver: bool = False,
        charge: str = "none",
        force: bool = False,
    ) -> dict[str, Any]:
        """The operator's gate override of a client job its builder did sound work on and that
        failed the gate for a reason on the network's side (docs/GATE-OVERRIDE.md): its builder's
        last version is verified on today's Watt by the platform (built and tested; only the guard
        is skipped), judged by the normal vote, and recorded as a pass worth the judge's value;
        with ``deliver`` the platform then hands it to the client, flagged, at the price ``charge``
        (``none`` or ``meter``). The work goes on in the background (:meth:`_override_step`); this
        answers the override's record.

        ``force``: the platform verifies the version past its design's errors (``verified`` with
        ``forced`` and the error codes it found), refusing only a version that built nothing for the
        judge; the pass is recorded as usual and published with ``forced`` and the codes. A forced
        override is never delivered: ``force`` with ``deliver`` is refused, and so is a later
        ``deliver`` of it (409 ``forced``). Asked forced over an override that ended ``refused``
        unforced, it is verified again, forced, with the new reason.

        Refused: no reason; a charge without a delivery; a forced delivery; a job with a pass in
        the record (409 ``already_passed``); a job still open here (409); no gate or timeout
        failure of a client round its builder accepted (404); a validator that runs no judge (409
        ``no_judge``).
        Asked again, it answers the same record (idempotent); a later ``deliver`` on an override
        that did not deliver hands it over then, and asking a delivered one again at another price
        is refused (409)."""
        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("an override says why, for the record")
        charge = str(charge or "none")
        if charge not in OVERRIDE_CHARGES:
            raise DeskError("charge is none or meter")
        if charge != "none" and not deliver:
            raise DeskError("a price is for a delivery: add --deliver, or --charge none")
        if force and deliver:
            raise DeskError(FORCED_NO_DELIVERY)
        job_id = str(job_id or "")
        if not job_id:
            raise DeskError("an override names the job")
        with self._mut():
            rec = self.overrides.get(job_id)
            if rec is not None:
                return self._override_again(
                    rec, deliver=deliver, charge=charge, force=force, reason=why
                )
            if self.reviewer is None or not getattr(self.reviewer, "active", False):
                raise DeskError(
                    "this validator runs no judge (--votes off): an override is judged",
                    409,
                    "no_judge",
                )
            open_job = self.jobs.get(job_id)
            if open_job is not None and open_job.state != "done":
                raise DeskError("that job is still open here: nothing to override yet", 409)
            mine = [o for o in self.ledger.outcomes if o.job == job_id]
            if any(o.kind == "pass" for o in mine):
                raise DeskError("that job passed: nothing to override", 409, "already_passed")
            failed = [
                o
                for o in mine
                if o.kind in ("gate", "timeout") and o.lane == "production" and o.accepted
            ]
            if not failed:
                raise DeskError("no gate failure of that job's builder in the record", 404)
            builder = str(open_job.result.get("hotkey") or "") if open_job is not None else ""
            if not any(o.hotkey == builder for o in failed):
                builder = max(failed, key=lambda o: o.ended_ms).hotkey
            now = self.now_ms()
            rec = {
                "job": job_id,
                "hotkey": builder,
                "reason": why,
                "deliver": bool(deliver),
                "charge": charge,
                "force": bool(force),
                "state": "verify",
                "asked_ms": now,
                "next_ms": now,
                "tries": 0,
                "why": "",
            }
            self.overrides[job_id] = rec
            out = self._override_view(rec)
        self._event(
            "override",
            job_id,
            step="asked",
            hotkey=builder,
            deliver=bool(deliver),
            force=bool(force),
        )
        self.log(
            f"job {job_id}: gate override{' (forced)' if force else ''} asked by the operator"
            f" ({builder}): {why}"
        )
        return out

    def _override_again(
        self,
        rec: dict[str, Any],
        *,
        deliver: bool,
        charge: str,
        force: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Inside a mutation: an override asked again. The same ask answers its record; a delivery
        asked of an override that did not deliver is handed over now (or once it is recorded); a
        delivery asked again at another price is refused; a delivery of a forced override is
        refused; a forced ask over an override refused unforced verifies it again, forced."""
        if deliver and rec.get("force"):
            raise DeskError(FORCED_NO_DELIVERY, 409, "forced")
        if force and not rec.get("force") and rec.get("state") == "refused":
            # refused unforced (its design's errors): the owner pays it past them -- verified again
            now = self.now_ms()
            rec.update(
                force=True,
                reason=reason or rec["reason"],
                state="verify",
                next_ms=now,
                tries=0,
                why="",
                forced_ms=now,
            )
            rec.pop("ended_ms", None)
            self._event("override", str(rec["job"]), step="asked", force=True)
            return {**self._override_view(rec), "again": True}
        if deliver and rec.get("state") == "deliver-refused":
            # the platform refused the delivery (the price not covered, the job changed): asked
            # again, at the price asked now
            rec["charge"], rec["state"], rec["next_ms"], rec["tries"] = (
                charge,
                "deliver",
                self.now_ms(),
                0,
            )
            self._event("override", str(rec["job"]), step="deliver-asked", charge=charge)
            return {**self._override_view(rec), "again": True}
        if deliver and rec.get("deliver") and charge != rec.get("charge"):
            raise DeskError(
                f"this override's delivery was asked with --charge {rec.get('charge')}: a job is"
                " priced once",
                409,
            )
        if deliver and not rec.get("deliver"):
            rec["deliver"], rec["charge"] = True, charge
            if rec.get("state") == "done":
                rec["state"], rec["next_ms"], rec["tries"] = "deliver", self.now_ms(), 0
            self._event("override", str(rec["job"]), step="deliver-asked", charge=charge)
        return {**self._override_view(rec), "again": True}

    @staticmethod
    def _override_view(rec: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in rec.items() if k not in ("next_ms", "tries")}

    def overrides_view(self) -> list[dict[str, Any]]:
        """Every override's record, newest first (the operator's read)."""
        with self._lock:
            rows = [self._override_view(r) for r in self.overrides.values()]
        return sorted(rows, key=lambda r: -int(r.get("asked_ms") or 0))

    def _spawn_overrides(self, now: int) -> None:
        """Work the overrides that are due, each in the pool, one at a time per job."""
        with self._lock:
            due = [
                k
                for k, r in self.overrides.items()
                if r.get("state") in OVERRIDE_OPEN
                and int(r.get("next_ms") or 0) <= now
                and k not in self._overriding
            ]
            self._overriding.update(due)
        for k in due:
            self._spawn(self._override_step, k)

    def _override_step(self, job_id: str) -> None:
        try:
            with self._lock:
                rec = self.overrides.get(job_id)
                state = str(rec.get("state") or "") if rec is not None else ""
            if state == "verify":
                self._override_verify(job_id)
            elif state == "judging":
                self._override_judged(job_id)
            elif state == "deliver":
                self._override_deliver(job_id)
        finally:
            with self._lock:
                self._overriding.discard(job_id)

    def _override_later(self, job_id: str, why: str, *, count: bool = True) -> None:
        """An override step to take again later: polled at once again when nothing failed
        (``count`` False), else backed off."""
        with self._mut():
            rec = self.overrides[job_id]
            if count:
                rec["tries"] = int(rec.get("tries") or 0) + 1
            wait = (
                min(OVERRIDE_RETRY_MAX_S, OVERRIDE_POLL_S * 2 ** max(0, int(rec["tries"]) - 1))
                if count
                else OVERRIDE_POLL_S
            )
            rec["next_ms"] = self.now_ms() + int(wait * 1000)
            rec["why"] = why[:300]

    def _override_end(self, job_id: str, state: str, why: str) -> None:
        with self._mut():
            rec = self.overrides[job_id]
            rec["state"], rec["why"], rec["ended_ms"] = state, why[:500], self.now_ms()
        self._event("override", job_id, step=state, why=why[:200])
        self.log(f"ALERT: job {job_id}: gate override {state}: {why[:300]}")

    def _override_call(self, job_id: str, body: Mapping[str, Any]) -> dict[str, Any] | None:
        """One call of the platform's override route; None after a failure handled here (the
        override is refused on a final answer about the job, else taken again later)."""
        try:
            return dict(self.platform.override(job_id, body))
        except PlatformError as e:
            final = e.status in OVERRIDE_REFUSALS and not e.ours
            if final:
                end = "deliver-refused" if body.get("action") == "deliver" else "refused"
                self._override_end(job_id, end, f"the platform refused: {e.status} {e.code} {e}")
            else:
                self._override_later(job_id, f"the platform: {e.status} {e.code} {e}")
            return None

    def _override_verify(self, job_id: str) -> None:
        """The platform verifies the builder's last version on today's Watt (a build and its tests;
        only the guard is skipped): ``verifying`` while it runs, then ``verified`` with the
        version's facts -- queued for the normal vote -- or ``refused``."""
        rec = self.overrides[job_id]
        body = {"action": "verify", "reason": rec["reason"], "hotkey": rec["hotkey"]}
        if rec.get("force"):
            body["force"] = True
        got = self._override_call(job_id, body)
        if got is None:
            return
        state = str(got.get("state") or "")
        if state == "refused":
            self._override_end(job_id, "refused", str(got.get("why") or "the version did not hold"))
            return
        if state == "error":
            # the platform's side failed on the way (Watt unreachable, a run past its time):
            # asked again later (each ask verifies again from the start), given up after a few
            if int(rec.get("tries") or 0) + 1 >= OVERRIDE_TRIES:
                self._override_end(job_id, "refused", f"the platform: {got.get('why') or 'error'}")
            else:
                self._override_later(job_id, f"the platform: {got.get('why') or 'error'}")
            return
        if state != "verified":
            self._override_later(job_id, f"the platform: {state or 'no state'}", count=False)
            return
        version = {k: str(got.get(k) or "") for k in ("digest", "commit", "release", "workspace")}
        if not version["digest"]:
            self._override_later(job_id, "the platform named no digest of the verified version")
            return
        forced = got.get("forced") is True
        if forced and not rec.get("force"):
            # a version verified past its errors that this override never asked to force
            self._override_end(job_id, "refused", "the platform forced a verification not forced")
            return
        errors = got.get("errors")
        with self._mut():
            rec = self.overrides[job_id]
            rec.update(version)
            rec["tests"] = got.get("tests")
            if forced:
                # paid past failing checks (a forced ask the platform verified clean is not)
                rec["forced"] = True
                rec["errors"] = sorted({str(e) for e in errors}) if isinstance(errors, list) else []
                # its failing tests too: a forced pass failing only tests never reads clean
                tests = got.get("tests")
                failed = tests.get("failed") if isinstance(tests, dict) else None
                rec["failed_tests"] = (
                    sorted({str(t) for t in failed}) if isinstance(failed, list) else []
                )
            rec["state"], rec["next_ms"], rec["tries"], rec["why"] = "judging", self.now_ms(), 0, ""
        self.reviewer.enqueue(job_id, rec["hotkey"])
        self._event(
            "override",
            job_id,
            step="verified",
            digest=version["digest"],
            release=version["release"],
            forced=forced,
            errors=list(rec.get("errors") or []),
            failed_tests=list(rec.get("failed_tests") or []),
        )

    def _override_judged(self, job_id: str) -> None:
        """The vote on the verified version: recorded as a pass worth its value (:meth:`_override_
        record`); a vote that cannot be made (the reviewer dropped it) ends the override
        ``refused``."""
        from .votes import vote_out  # noqa: PLC0415 -- votes imports this module

        votes = sorted(self.reviewer.votes_of(job_id), key=lambda v: int(v.get("at_ms") or 0))
        out = vote_out(votes[-1]) if votes else None
        if out is None:
            row = self.reviewer.kv.get("review", job_id) or {}
            if row.get("state") in ("failed", "expired"):
                self._override_end(
                    job_id, "refused", f"the judge could not vote: {row.get('why') or row['state']}"
                )
            else:
                self._override_later(job_id, "waiting for the vote", count=False)
            return
        self._override_record(job_id, votes[-1], out)

    def _override_record(
        self, job_id: str, vote: Mapping[str, Any], out: Mapping[str, Any]
    ) -> None:
        """In one mutation: the job's gate failures void (as ``void --kind gate``) and its
        builder's timeout failure, each ``operator override: <reason>``, out of the records,
        weights and failure counts; a pass for the builder, worth the judge's value
        (:attr:`.scoring.JobOutcome.override`), published with the override's facts."""
        with self._mut():
            rec = self.overrides[job_id]
            hk = str(rec["hotkey"])
            if any(o.job == job_id and o.kind == "pass" for o in self.ledger.outcomes):
                passed = True
            else:
                passed = False
                now = self.now_ms()
                why = f"operator override: {rec['reason']}"
                failed = [
                    o
                    for o in self.ledger.outcomes
                    if o.job == job_id and o.hotkey == hk and o.kind in ("gate", "timeout")
                ]
                base = max(failed, key=lambda o: o.ended_ms) if failed else None
                voided = [
                    *self._void_gates(job_id, why, now),
                    *self.ledger.void(job_id, why, ("timeout",), at_ms=now, hotkey=hk),
                ]
                facts = {
                    "reason": rec["reason"],
                    "score": int(out["score"]),
                    "value": float(out["value"]),
                    "judge": str(vote.get("judge") or ""),
                    "judge_version": str(vote.get("judge_version") or ""),
                    "digest": str(rec.get("digest") or ""),
                    "commit": str(rec.get("commit") or ""),
                    "release": str(rec.get("release") or ""),
                    "deliver": bool(rec.get("deliver")),
                    "at_ms": now,
                }
                if rec.get("forced"):
                    # paid past failing checks: the record says so, with what they found
                    facts["forced"] = True
                    facts["errors"] = list(rec.get("errors") or [])
                    facts["failed_tests"] = list(rec.get("failed_tests") or [])
                o = JobOutcome(
                    job=job_id,
                    hotkey=hk,
                    ended_ms=now,
                    accepted=True,
                    on_time=base.on_time if base is not None else True,
                    deliverable=True,
                    stage="override",
                    wall_s=base.wall_s if base is not None else 0.0,
                    kind="pass",
                    override=facts,
                )
                points = self.ledger.add(o)
                self.delivered[hk] = self.delivered.get(hk, 0) + 1
                left = max(0, self.not_finished.get(hk, 0) - 1)
                if left:
                    self.not_finished[hk] = left
                else:
                    self.not_finished.pop(hk, None)
                rec["score"], rec["value"], rec["points"] = facts["score"], facts["value"], points
                rec["voided"] = len(voided)
                rec["recorded_ms"] = now
            if passed:
                rec["state"], rec["why"] = "refused", "the job passed meanwhile: nothing recorded"
            else:
                rec["state"] = "deliver" if rec.get("deliver") else "done"
                rec["why"], rec["tries"] = "", 0
            rec["next_ms"] = self.now_ms()
        if passed:
            self._override_end(job_id, "refused", rec["why"])
            return
        self._event(
            "override",
            job_id,
            step="recorded",
            hotkey=hk,
            score=rec["score"],
            points=rec["points"],
            voided=rec["voided"],
        )
        self.log(
            f"job {job_id}: gate override recorded for {hk}: judged {rec['score']}/3, "
            f"{rec['points']:g} points: {rec['reason']}"
        )

    def _override_deliver(self, job_id: str) -> None:
        """The platform hands the verified version to the client, flagged, at the override's
        price; ``done`` once it says ``delivered``."""
        rec = self.overrides[job_id]
        got = self._override_call(
            job_id,
            {
                "action": "deliver",
                "reason": rec["reason"],
                "charge": rec["charge"],
                "hotkey": rec["hotkey"],
                "digest": rec.get("digest") or "",
            },
        )
        if got is None:
            return
        if str(got.get("state") or "") != "delivered":
            self._override_later(job_id, f"the platform: {got.get('state') or 'no state'}")
            return
        with self._mut():
            rec = self.overrides[job_id]
            rec["state"], rec["why"], rec["delivered_ms"] = "done", "", self.now_ms()
            rec["charged"] = int(got.get("charged") or 0)
            o = next(
                (x for x in self.ledger.outcomes if x.job == job_id and x.passed and x.override),
                None,
            )
            if o is not None and not o.override.get("deliver"):
                o.override["deliver"] = True
                self.ledger.add(o)
        self._event("override", job_id, step="delivered", charged=rec["charged"])
        self.log(f"job {job_id}: gate override delivered to its client ({rec['charged']} credits)")

    # -- the operator's rejudge (docs/REJUDGE.md) -----------------------------------------------

    def rejudge(self, job_id: str, reason: str) -> dict[str, Any]:
        """The operator's rejudge of a delivered job whose vote was made on wrong inputs (a fact
        sheet the platform made wrong, docs/REJUDGE.md): the platform forgets the job's review
        bundle (the next ask makes it again with today's code), audited; then the reviewer's row is
        taken again (:meth:`.votes.Reviewer.again`). The new vote replaces the old one where votes
        are keyed by job; the record (job, reason, the old vote's score and value, asked_ms, state,
        the new vote's once it is in) is logged at each step and published in the hourly report's
        ``votes.rejudged`` (:meth:`rejudged_report`).

        Refused: no reason (400); a validator that runs no judge (409 ``no_judge``); a job with an
        override (409 ``overridden``: its pass is worth the vote it was recorded with); a job with
        no vote of ours (404 ``no_vote``); a review that cannot be asked again (409
        ``not_again``: past the scoring window, or pending); the platform's refusal (its status and
        code; nothing changed here) or the platform unreachable (502, nothing changed: ask again).
        Asked again while one is pending, it answers the same record (idempotent); asked after one
        ended, it starts a new one (the ended one kept in ``earlier``)."""
        from .votes import vote_out  # noqa: PLC0415 -- votes imports this module

        why = _clean(reason, REASON_MAX)
        if not why:
            raise DeskError("a rejudge says why, for the record")
        job_id = str(job_id or "")
        if not job_id:
            raise DeskError("a rejudge names the job")
        rv = self.reviewer
        with self._mut():
            rec = self.rejudges.get(job_id)
            if rec is not None and rec.get("state") in REJUDGE_OPEN:
                return {**self._rejudge_view(rec), "again": True}
            if rv is None or not getattr(rv, "active", False):
                raise DeskError(
                    "this validator runs no judge (--votes off): there is no vote to make again",
                    409,
                    "no_judge",
                )
            if job_id in self.overrides:
                raise DeskError(
                    "that job's pass is an override's, worth the vote it was recorded with: it is"
                    " not judged again",
                    409,
                    "overridden",
                )
            if job_id in self._rejudging:
                raise DeskError("that job's rejudge is being asked now: ask again", 409, "busy")
            self._rejudging.add(job_id)
        try:
            old = rv.kv.get("vote", f"{job_id}|{rv.me}")
            out = vote_out(old) if isinstance(old, Mapping) else None
            if out is None:
                raise DeskError(
                    "no vote of this validator on that job: nothing to judge again", 404, "no_vote"
                )
            refusal = rv.again_refusal(job_id, self.now_ms())
            if refusal:
                raise DeskError(refusal, 409, "not_again")
            try:
                got = dict(self.platform.rejudge(job_id, {"reason": why}))
            except PlatformError as e:
                if e.ours or e.status not in OVERRIDE_REFUSALS:
                    raise DeskError(
                        f"the platform could not be asked ({e.status} {e.code} {e}): nothing"
                        " changed, ask again",
                        502,
                        "platform",
                    ) from None
                raise DeskError(
                    f"the platform refused: {e}", e.status, e.code or "platform_refused"
                ) from None
            with self._mut():
                now = self.now_ms()
                before = self.rejudges.get(job_id)
                earlier = list((before or {}).get("earlier") or [])
                if before is not None:
                    earlier.append({k: v for k, v in before.items() if k != "earlier"})
                rec = {
                    "job": job_id,
                    "hotkey": str(old.get("hotkey") or ""),
                    "reason": why,
                    "state": "judging",
                    "asked_ms": now,
                    "old": _vote_facts(old, out),
                    "bundle": bool(got.get("bundle")),
                    "why": "",
                }
                if earlier:
                    rec["earlier"] = earlier[-REJUDGE_KEEP:]
                # in the same transaction as the record (one store): the review taken again
                try:
                    rv.again(job_id, now)
                except ValueError as e:  # its row changed since: nothing recorded
                    raise DeskError(str(e), 409, "not_again") from None
                self.rejudges[job_id] = rec
                view = self._rejudge_view(rec)
        finally:
            with self._lock:
                self._rejudging.discard(job_id)
        self._event(
            "rejudge", job_id, step="asked", score=rec["old"]["score"], bundle=rec["bundle"]
        )
        self.log(
            f"job {job_id}: rejudge asked by the operator (was {rec['old']['score']}/3): {why}"
        )
        return view

    @staticmethod
    def _rejudge_view(rec: Mapping[str, Any]) -> dict[str, Any]:
        return dict(rec)

    def rejudges_view(self) -> list[dict[str, Any]]:
        """Every rejudge's record, newest first (the operator's read)."""
        with self._lock:
            rows = [self._rejudge_view(r) for r in self.rejudges.values()]
        return sorted(rows, key=lambda r: -int(r.get("asked_ms") or 0))

    def rejudged_report(self, jobs: Iterable[str]) -> list[dict[str, Any]]:
        """The hourly report's ``votes.rejudged``: the rejudge of each of these jobs (the window's)
        -- its reason, state, the vote it replaced and the one that replaced it (score, value,
        when, the judge's version, the signature: each vote's own published item), oldest ask
        first. A vote on such a job in the report is the new one once ``state`` is ``done``."""
        wanted = set(jobs)
        keys = ("job", "reason", "state", "asked_ms", "ended_ms", "old", "new", "why", "earlier")
        with self._lock:
            rows = [
                {k: r[k] for k in keys if r.get(k) not in (None, "")}
                for j, r in self.rejudges.items()
                if j in wanted
            ]
        return sorted(rows, key=lambda r: (int(r.get("asked_ms") or 0), r["job"]))

    def _watch_rejudges(self) -> None:
        """Each pending rejudge: ``done`` with the new vote once the reviewer recorded it,
        ``failed`` when the review was dropped (the old vote stands)."""
        from .votes import vote_out  # noqa: PLC0415 -- votes imports this module

        rv = self.reviewer
        if rv is None:
            return
        with self._lock:
            open_ = [
                (k, int(r.get("asked_ms") or 0))
                for k, r in self.rejudges.items()
                if r.get("state") in REJUDGE_OPEN
            ]
        for job_id, asked in open_:
            row = rv.kv.get("review", job_id)
            row = row if isinstance(row, Mapping) else {}
            if int(row.get("again_ms") or 0) != asked:
                state, why = "failed", "its review left the queue before it was judged again"
            elif row.get("state") in ("failed", "expired"):
                state, why = "failed", f"the judge could not vote: {row.get('why') or row['state']}"
            elif row.get("state") == "done":
                state, why = "done", ""
            else:
                continue
            new = rv.kv.get("vote", f"{job_id}|{rv.me}") if state == "done" else None
            out = vote_out(new) if isinstance(new, Mapping) else None
            if state == "done" and out is None:
                state, why = "failed", "the new vote is no score"
            with self._mut():
                rec = self.rejudges.get(job_id)
                if rec is None or int(rec.get("asked_ms") or 0) != asked:
                    continue
                rec["state"], rec["why"], rec["ended_ms"] = state, why[:300], self.now_ms()
                if out is not None and isinstance(new, Mapping):
                    rec["new"] = _vote_facts(new, out)
            if state == "done":
                self._event(
                    "rejudge",
                    job_id,
                    step="voted",
                    was=rec["old"]["score"],
                    score=rec["new"]["score"],
                )
                self.log(
                    f"job {job_id}: rejudged {rec['old']['score']}/3 -> {rec['new']['score']}/3:"
                    f" {rec['reason']}"
                )
            else:
                self._event("rejudge", job_id, step="failed", why=why[:200])
                self.log(f"ALERT: job {job_id}: rejudge failed, the old vote stands: {why[:300]}")

    def versions(self, job: Job) -> dict[str, Any]:  # noqa: ARG002 -- one deadline for every job
        """What the validator knows of the versions a job was run and judged under, as
        its result names them: this einstein, the job's deadline and the gate
        run's budget, and the judge its delivery is voted under. Watt's own installation is the
        platform's to stamp: the validator reaches Watt only through workspace commands."""
        out: dict[str, Any] = {
            "einstein": __version__,
            "deadline_s": self.deadline_s,
            "ceiling_s": self.ceiling_s,
            "gate_run_s": self.gate_run_s,
            "gate_run_max_s": self.gate_run_max_s,
        }
        if self.judge is not None:
            with contextlib.suppress(Exception):
                out["judge"] = dict(self.judge())
        return out

    def _archive_job(self, job_id: str, event: str, **extra: Any) -> None:
        """The job's row (every attempt: timeline, rejections, gate errors, retries) into its
        calibration archive."""
        if self.archive is None:
            return
        try:
            with self._lock:
                job = self.jobs.get(job_id)
                if job is None:
                    return
                row = asdict(job)
                versions = self.versions(job)
            self.archive.append(
                job_id, "job", {"event": event, "row": row, "versions": versions, **extra}
            )
        except Exception as e:  # noqa: BLE001 -- the archive never stops the desk
            self.log(f"archive: {job_id} {event}: {type(e).__name__}: {e}")

    def cancel(self, job_id: str, *, lost: bool = False) -> dict[str, Any]:
        """The client cancels (what it is charged is the platform's). A job in progress is frozen
        and its miner freed; nobody is scored on it. The miner is told on its next ``work``
        (``cancelled``), gets no new job for ``cancel_cooloff_s`` (time to stop its agent), and its
        first assignment after this one is not scored if it is not accepted in time. A job being
        judged has the validator's guard run stopped and its fork deleted. The miner's wait clock is
        left as it was (only its own submit, hand-back or timeout moves it).

        ``lost``: the platform no longer holds the job for this validator (its lease lapsed, and the
        platform queued the job again). The copy here stops the same way, but its open attempt is
        ``lost`` (uncounted; its miner may take the job again), its held failures are kept, and a
        later claim of the job reopens it (:meth:`create`)."""
        with self._mut():
            job = self.jobs.get(job_id)
            if job is None:
                raise DeskError("no such job", 404)
            if job.state == "done":
                return self.status(job_id)
            judging = job.state == "judging"
            a = job.current
            if a is None and judging and job.attempts:
                a = job.attempts[-1]
            if a is not None:
                self._spawn(self._freeze_quietly, a.workspace)
                a.outcome, a.kind = (
                    ("the validator's lease lapsed: the platform took the job back", "lost")
                    if lost
                    else ("cancelled by the client", "cancelled")
                )
                m = self.miners.get(a.hotkey)
                if m is not None and m.job == job_id:
                    # still working on it (a submitted attempt freed its miner, which may hold
                    # another job by now): told, and cooled off
                    m.cancelled_job, m.cancelled_ms, m.after_cancel = job_id, self.now_ms(), True
                # not the builder's doing: its place in the router's line is kept
                self._release(a.hotkey, job_id, clock=False)
                if judging:
                    self._drop_gate(job.job, a)
            self._event(
                "lease-lost" if lost else "cancelled",
                job_id,
                state="judging" if judging else job.state,
            )
            job.state = "done"
            job.result = {"label": "cancelled", "charge": False, "attempts": len(job.attempts)}
            if lost:
                job.result["lost"] = True
            return self.status(job_id)

    def capacity(self) -> dict[str, Any]:
        """What the platform's single queue needs for its ETA: the miners that take client jobs
        (the admitted ones; with the lanes open, those of the production lane) active now, how
        many are free, and the median wall time of the last 20 delivered client jobs (None before
        there are any). The platform computes positions; the validator keeps no waiting list."""
        now = self.now_ms()
        with self._lock:
            takes = self._takes_client(now)
            active = [
                m
                for m in self.miners.values()
                if takes(m)
                and m.key_id
                and now - m.last_seen_ms <= ALIVE_S * 1000
                and not self.hold
            ]
            free = sum(1 for m in active if not m.job)
            held = sum(
                1 for j in self.jobs.values() if j.state == "queued" and j.kind != "improvement"
            )
        recent = sorted(
            (o for o in self.ledger.outcomes if o.passed and o.lane == "production"),
            key=lambda o: o.ended_ms,
        )[-20:]
        return {
            "active_miners": len(active),
            "free_miners": max(0, free - held),
            "median_job_s": statistics.median(o.wall_s for o in recent) if recent else None,
        }

    def admitted(self) -> list[str]:
        with self._lock:
            return [
                m.hotkey for m in self.miners.values() if m.admitted and self.approved(m.hotkey)
            ]

    def reachable(self, within_s: float = 86_400.0) -> list[str]:
        now = self.now_ms()
        with self._lock:
            return [
                m.hotkey for m in self.miners.values() if now - m.last_seen_ms <= within_s * 1000
            ]

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise DeskError("no such job", 404)
            return {
                "job": job.job,
                "state": job.state,
                "attempts": [asdict(a) for a in job.attempts],
                "result": dict(job.result),
            }

    # -- routing (section 6) -----------------------------------------------------------------------

    def _takes_client(self, now: int) -> Callable[[Miner], bool]:
        """Inside the lock: which miners client jobs may go to. Lanes closed: the admitted ones.
        Lanes open: the approved, keyed miners whose rating puts them in the production lane --
        or, while no eligible miner has a production rating at all (:meth:`_fallback`), every
        approved, keyed one."""
        if not self.lanes_open:
            return lambda m: m.admitted
        ratings = self.ledger.ratings(now)
        if self._fallback(ratings, now):
            return lambda m: bool(m.key_id) and self.approved(m.hotkey)
        return lambda m: (
            bool(m.key_id)
            and self.approved(m.hotkey)
            and lane_of(rating_of(ratings, m.hotkey)) == "production"
        )

    def _available(self, job: Job) -> list[Miner]:
        now = self.now_ms()
        reg = set(self.registered())
        tried = self._tried(job)
        cmap = self._cmap()
        # A second opinion comes from another owner: the coldkeys that rejected or failed this job
        # do not get it again until it has waited ``second_opinion.wait_s``.
        opinions = {self.coldkey(a.hotkey, cmap) for a in job.attempts if a.kind in SUBSTANTIVE}
        if not opinions or now - job.queued_ms >= self.second_opinion.wait_s * 1000:
            opinions = set()
        return [
            m
            for m in self.miners.values()
            if m.key_id
            and not m.job
            and m.hotkey in reg
            and m.blocked_until_ms <= now
            and now - m.last_seen_ms <= ALIVE_S * 1000
            and now - m.cancelled_ms >= self.cancel_cooloff_s * 1000
            and not self._held_off(m.hotkey, now)
            and m.hotkey not in tried
            and self.coldkey(m.hotkey, cmap) not in opinions
        ]

    def _held_off(self, hotkey: str, now: int) -> bool:
        """Whether ``hotkey`` gets no job now for what its grants met: the platform refused one
        for the miner's own sake a moment ago (:data:`MINER_COOL_S`), or a sweep of its open job
        workspaces is still to be made (:meth:`_sweep_grants`)."""
        return self._miner_cool.get(hotkey, 0) > now or hotkey in self._sweep

    @staticmethod
    def _tried(job: Job) -> set[str]:
        """The hotkeys that may not take ``job``: those that tried it (a ``lost`` attempt aside: the
        platform took the job back from the validator, not from the miner) and its excluded ones."""
        return {a.hotkey for a in job.attempts if a.kind != "lost"} | set(job.exclude)

    def _exhausted(self, job: Job, reg: set[str]) -> bool:
        """Whether no miner that could ever take ``job`` is left: none registered, admitted (with
        the lanes open: in the production lane), keyed, not excluded and not yet tried. A busy,
        idle, cooling-off or second-opinion-waiting miner still counts (it may take the job
        later), so a job never ends while a miner of another coldkey -- or, after the wait, of
        the same one -- could still take it."""
        tried = self._tried(job)
        takes = self._takes_client(self.now_ms())
        return not any(
            takes(m) and m.key_id and m.hotkey in reg and m.hotkey not in tried
            for m in self.miners.values()
            if m.hotkey not in self.excluded
        )

    def _end_exhausted(self, job: Job) -> None:
        """Inside a mutation: every miner that could take ``job`` has tried it. It ends declined
        (every counted attempt a rejection: the miners' messages shown) or "didn't finish";
        uncharged either way. Its failed attempts scored 0 as they ended."""
        counted = [x for x in job.attempts if x.kind not in UNCOUNTED]
        label = "declined" if all(x.kind == "reject" for x in counted) else "didn't finish"
        if label == "declined":
            self._void_confirmed(job, self._cmap())
        job.state = "done"
        last = job.attempts[-1]
        job.result = {
            "label": label,
            "charge": False,
            "review": label == "declined",
            "why": "every miner that could take the job has tried it",
            "messages": [
                {"category": x.category, "message": x.message}
                for x in job.attempts
                if x.kind == "reject"
            ],
            "hotkey": last.hotkey,
            "workspace": "",
            "attempts": len(job.attempts),
        }
        self._outbox.append(job.job)
        self._event("ended", job.job, label=label, attempts=len(job.attempts), exhausted=True)

    def route(self, job: Job) -> Miner | None:
        """One miner. An admission job: its own miner. A client job: an ADMITTED, available miner
        -- the miner ``job.prefer`` names (a revision's previous builder) if it is available; else

        - **the top three by record, the longest wait among them**: the available miners are ranked
          by record (:func:`.scoring.record`: points per job over the window, a miner with few jobs
          read as unrated), the best :data:`.scoring.ROUTE_TOP` are kept (with every miner tied
          with the third's record), and the job goes to the one of them that waited longest, so
          the best miners take turns and no single one gets every client job;
        - **one job in** :data:`.scoring.TRIAL_EVERY` (every fifth client assignment, counted over
          all miners), **the longest wait** whatever the record, so a newcomer gets real jobs
          to make a record on. The wait is the owner's: a coldkey's clock is the latest of its
          hotkeys' (``free_ms``: when a miner's last client assignment ended, 0 before its
          first), so registering more hotkeys buys no more turns.

        Equal waits are drawn at random. A miner that hands a job back restarts its clock at the
        hand-back. A job the operator tagged as calibration (``job.calibration``) always goes to
        the longest wait: those briefs go round in turn. Votes play no part. There is no team
        miner: with no miner free the job waits in the queue -- never rejected for lack of miners
        -- until a miner is free or the client cancels.

        An improvement job: its own miner. **With the lanes open** a client job is routed by
        :meth:`_route_open` instead: to the production lane, the top three by rating."""
        free = self._available(job)
        if job.kind in ("admission", "improvement"):
            return next((m for m in free if m.hotkey == job.target), None)
        if self.lanes_open:
            return self._route_open(job, free)
        free = [m for m in free if m.admitted]
        if not free:
            return None
        for m in free:
            if m.hotkey == job.prefer:
                return m
        cmap = self._cmap()
        owner_clock: dict[str, int] = {}
        for m in self.miners.values():
            if m.admitted:
                ck = self.coldkey(m.hotkey, cmap)
                owner_clock[ck] = max(owner_clock.get(ck, 0), m.free_ms)

        def wait(m: Miner) -> tuple[int, int]:
            return owner_clock.get(self.coldkey(m.hotkey, cmap), m.free_ms), m.free_ms

        # the operator's calibration briefs go round in turn, to the longest wait whatever the
        # record: every miner gets its share of them and is judged on similar
        # briefs, and the record decides only the clients' jobs. Every TRIAL_EVERY-th client
        # assignment, counted over all miners (kept across restarts), goes to the longest wait.
        # The others go to the longest wait among the top ROUTE_TOP records (ties at the last
        # place all in), so the best miners take turns.
        if not job.calibration and sum(self.assigned.values()) % TRIAL_EVERY != TRIAL_EVERY - 1:
            records = self.ledger.records(self.now_ms())
            free = _top(free, lambda m: record_of(records, m.hotkey))
        oldest = min(wait(m) for m in free)
        return self.rng.choice(sorted((m for m in free if wait(m) == oldest), key=_hotkey))

    def _route_open(self, job: Job, free: list[Miner]) -> Miner | None:
        """A client job's miner with the lanes open (DESIGN.md "Open lanes").

        The candidates are the available, approved miners whose rating puts them in the
        **production lane** (:func:`.scoring.lane_of`). With none free the job waits, said at
        most every :data:`NO_PRODUCTION_LOG_S`. Among them:

        - the miner ``job.prefer`` names (a revision's previous builder), if it is a candidate;
        - a **priority** job (``job.priority``, the claim's word on the client's plan): the best
          rating, outside the one-in-five rule -- it neither reads nor advances the counter;
        - a calibration job: the longest wait;
        - otherwise every :data:`.scoring.TRIAL_EVERY`-th assignment (``trial_count``, counted
          over the client assignments that are neither priority nor calibration, kept across
          restarts) goes to **the longest wait**, so a miner just over the threshold gets work;
          the others to **the longest wait among the top three ratings**: the best
          :data:`.scoring.ROUTE_TOP` candidates by rating, with every candidate tied with the
          third's rating, so the best miners take turns and no single one gets every client job.

        The wait is the owner's (a coldkey's clock is the latest of its hotkeys'); equal ratings
        among a priority job's best fall to the longest wait; equal waits are drawn at random.

        **No production miner at all**: while no eligible miner (registered, approved, keyed,
        not blocked) seen polling in the last :data:`PRODUCTION_SEEN_S` has a production rating,
        a client job does not wait for a lane nobody is
        in: it goes to the highest-rated free approved miner (ties: the longest wait). Each such
        assignment is logged, and an ALERT is raised at most every :data:`FALLBACK_ALERT_S`.
        While at least one production miner is polling and all of them are busy, the job waits."""
        now = self.now_ms()
        ratings = self.ledger.ratings(now)
        free = [m for m in free if self.approved(m.hotkey)]
        cmap = self._cmap()
        owner_clock: dict[str, int] = {}
        for m in self.miners.values():
            if m.key_id and self.approved(m.hotkey):
                ck = self.coldkey(m.hotkey, cmap)
                owner_clock[ck] = max(owner_clock.get(ck, 0), m.free_ms)

        def wait(m: Miner) -> tuple[int, int]:
            return owner_clock.get(self.coldkey(m.hotkey, cmap), m.free_ms), m.free_ms

        def rate(m: Miner) -> float:
            return rating_of(ratings, m.hotkey)

        def longest(pool: list[Miner]) -> Miner:
            oldest = min(wait(m) for m in pool)
            return self.rng.choice(sorted((m for m in pool if wait(m) == oldest), key=_hotkey))

        def best(pool: list[Miner]) -> Miner:
            top = max(rate(m) for m in pool)
            return longest([m for m in pool if rate(m) == top])

        candidates = [m for m in free if lane_of(rate(m)) == "production"]
        if not candidates:
            if not self._fallback(ratings, now):
                self._say_every(
                    "no-production",
                    NO_PRODUCTION_LOG_S,
                    f"no production miner free: job {job.job} waits",
                )
                return None
            if not free:
                return None
            m = best(free)
            self._say_every(
                "no-production-at-all",
                FALLBACK_ALERT_S,
                "ALERT: the lanes are open and no approved miner has a production rating "
                f"(threshold {THRESHOLD:g}): client jobs go to the highest-rated free approved "
                "miner until one has",
            )
            self.log(
                f"job {job.job}: no production miner at all: routed to {m.hotkey[:10]} "
                f"(rating {rate(m):.3f})"
            )
            return m
        for m in candidates:
            if m.hotkey == job.prefer:
                return m
        if job.priority:
            return best(candidates)
        if job.calibration or self.trial_count % TRIAL_EVERY == TRIAL_EVERY - 1:
            return longest(candidates)
        return longest(_top(candidates, rate))

    def tick(self) -> None:
        """Assign queued jobs, enforce the acceptance windows and deadlines, claim new jobs for
        free admitted miners. Call every few seconds; it never waits on a grant or a judgement
        (they run in the pool)."""
        now = self.now_ms()
        late: list[tuple[Job, Attempt]] = []
        with self._mut():
            for job in self.jobs.values():
                a = job.current
                if job.state == "assigned" and a and now > a.accept_by_ms:
                    self._spawn(self._freeze_quietly, a.workspace)
                    m = self.miners.get(a.hotkey)
                    if m is not None and m.after_cancel:
                        # the first job after a cancel, missed while the miner stopped the
                        # cancelled one: nobody is scored, nothing counted
                        m.after_cancel = False
                        if job.kind != "improvement" and self.assigned.get(a.hotkey, 0) > 0:
                            self.assigned[a.hotkey] -= 1
                        self._fail(
                            job, a, "not accepted in time, just after a cancel", kind="stale"
                        )
                    else:
                        self._fail(job, a, "not accepted in time", kind="timeout")
                elif job.state == "working" and a and now > a.deadline_ms:
                    why = self._past_deadline(job, a, now)
                    if why:
                        job.state = "judging"
                        late.append((job, a))
                        self._forget_clock(job.job)
                        self._event("deadline", job.job, hotkey=a.hotkey, why=why)
            for job in self.jobs.values():
                if (
                    job.kind == "improvement"
                    and job.state == "queued"
                    and now - job.created_ms > IMPROVEMENT_PAUSE_S * 1000
                ):
                    # no workspace in all this time: the platform has let the try go
                    self._end_improvement(job, None, report="none", why="never granted")
            for key in [
                k
                for k, j in self.jobs.items()
                if j.state == "done" and now - j.created_ms > DONE_KEEP_MS and k not in self._outbox
            ]:
                self._archive_job(key, "dropped")
                del self.jobs[key]
            want = (
                0 if self.hold else self._want(now)
            )  # on hold, the jobs stay in the platform's queue
        # The claim loop: one job from the platform's queue per free admitted miner, assigned at
        # once. A job held for a reassignment takes a free miner first; with no free miner, nothing
        # is claimed and the jobs stay in the platform's queue.
        for _ in range(want):
            try:
                payload = self.platform.claim()
            except PlatformError:
                break
            if not payload:
                break
            try:
                self.create(payload)
            except DeskError as e:  # a job the platform should not have queued for einstein
                with self._mut():
                    job_id = str(payload.get("job"))
                    self.jobs[job_id] = Job(
                        job=job_id,
                        brief="",
                        state="done",
                        created_ms=self.now_ms(),
                        result={"label": "refused", "charge": False, "why": str(e)},
                    )
                    self._outbox.append(job_id)
        if self._heart is None:
            self._lease(now)
        with self._mut():
            inflight = self._inflight()
            # improvement runs on spare places only: it never takes one a client job could use
            spare = self._inflight(improvement=True)
            reg = set(self.registered())
            for job in [
                j
                for j in self.jobs.values()
                if j.state == "queued"
                and j.kind == "client"
                and any(x.kind not in UNCOUNTED for x in j.attempts)
            ]:
                if self._exhausted(job, reg):
                    self._end_exhausted(job)
            # client work first: an improvement job is routed after every client and entry-test
            # job
            queued = sorted(
                (j for j in self.jobs.values() if j.state == "queued"),
                key=lambda j: (j.kind == "improvement", j.created_ms),
            )
            plan: list[tuple[Job, Miner]] = []
            now = self.now_ms()
            for job in queued if now >= self._grant_pause_ms else ():
                if (spare if job.kind == "improvement" else inflight) >= self.max_inflight:
                    continue
                if self.hold and job.kind == "client":
                    continue  # on hold, no client job is handed to a miner
                if int(self._grant_retry.get(job.job, {}).get("next_ms", 0)) > now:
                    continue  # its grant was refused a moment ago: offered again later
                m = self.route(job)
                if m is None:
                    continue
                if not self._grant_token(now):
                    break  # the grants' rate, all jobs together: the rest on a later tick
                m.job = job.job
                job.state, job.granting = "assigning", m.hotkey
                plan.append((job, m))
                spare += 1
                if job.kind != "improvement":
                    inflight += 1
        with self._lock:
            stalled = [
                (j, j.attempts[-1])
                for j in self.jobs.values()
                if j.state == "judging"
                and j.attempts
                and j.job not in self._judging
                and self._retry_at.get(j.job, 0.0) <= time.monotonic()
            ]
        for job, a in [*late, *stalled]:
            self._start_judge(job, a)
        for job, m in plan:
            self._spawn(self._assign, job, m)
        self._spawn_overrides(now)
        self._watch_rejudges()
        self._spawn_flush()
        self._spawn_shadow()
        with self._lock:
            revoke = bool(self._revoke)
            sweep = any(int(r.get("next_ms", 0)) <= now for r in self._sweep.values())
        if revoke:
            self._spawn(self._close_grants)
        if sweep:
            self._spawn(self._sweep_grants)

    # -- the builder clock (owner 2026-12-16) -------------------------------------------------

    def _ceiling_ms(self, a: Attempt) -> int:
        return a.accepted_ms + self.ceiling_s * 1000 if a.accepted_ms else 0

    def _clock_view(self, a: Attempt) -> dict[str, Any]:
        """What the miner is told of the builder clock once it accepted: its hours of builder time
        (``builder_s``) from ``accepted_ms``, and the wall-clock ``ceiling_ms``."""
        if not a.accepted_ms:
            return {}
        return {
            "accepted_ms": a.accepted_ms,
            "builder_s": self.deadline_s,
            "ceiling_ms": self._ceiling_ms(a),
        }

    def _past_deadline(self, job: Job, a: Attempt, now: int) -> str:
        """Called under the lock once ``now`` is past ``a.deadline_ms`` (the builder deadline known
        so far): why the attempt is over -- ``ceiling`` (the wall-clock ceiling), ``builder_time``
        (a fresh read of its builder clock confirmed it), ``deadline`` (it has no clock, or its
        clock could not be read for :data:`CLOCK_GIVE_UP_S`: the deadline as before the clock) --
        or '' while it is not known yet: the clock is then read in the worker pool
        (:meth:`_read_clock`), never here."""
        if now >= self._ceiling_ms(a):
            return "ceiling"
        if not callable(getattr(self.platform, "state", None)):
            return "deadline"  # a platform client that reads no workspace: today's deadline
        said = self._clock_said.get(job.job)
        if said == (a.workspace, "past"):
            return "builder_time"
        if said == (a.workspace, "none"):
            return "deadline"
        if job.job not in self._clock_asking and now >= self._clock_next.get(job.job, 0):
            self._clock_asking.add(job.job)
            self._spawn(self._read_clock, job.job, a.workspace)
        return ""

    def _forget_clock(self, job_id: str) -> None:
        self._clock_next.pop(job_id, None)
        self._clock_failed.pop(job_id, None)
        self._clock_said.pop(job_id, None)

    def _read_clock(self, job_id: str, ws: str) -> None:
        """Read the builder clock of ``ws`` (the job's current workspace) with the validator's own
        key -- the platform relays Watt's own record of the workspace's runs; nothing the miner says
        -- and move the attempt's deadline by the Watt time: the accept, plus the builder's hours,
        plus the union of the times its Watt runs were going or waiting, at most the ceiling. While
        a run goes (the clock is paused) the deadline is at least a moment away, and read again
        then. A platform or Watt that answers no clock leaves today's deadline (``none``). An
        attempt this read finds past its deadline is judged at once, as ``tick`` does."""
        clock: Any = None
        failed = ""
        state = getattr(self.platform, "state", None)
        try:
            clock = state(ws).get("clock") if callable(state) else None
        except PlatformError as e:
            failed = str(e)[:200]
        except Exception as e:  # noqa: BLE001 -- never left asking: read again later
            failed = f"{type(e).__name__}: {str(e)[:200]}"
        now = self.now_ms()
        late: tuple[Job, Attempt] | None = None
        with self._mut():
            self._clock_asking.discard(job_id)
            job = self.jobs.get(job_id)
            a = job.current if job is not None else None
            if job is None or a is None or job.state != "working" or a.workspace != ws:
                return
            if failed:
                first = self._clock_failed.setdefault(job_id, now)
                if now - first >= CLOCK_GIVE_UP_S * 1000:
                    self._clock_said[job_id] = (ws, "none")
                    self.log(f"ALERT: job {job_id}: its builder clock could not be read ({failed})")
                else:
                    self._clock_next[job_id] = now + int(CLOCK_RECHECK_S * 1000)
                    return
            else:
                self._clock_failed.pop(job_id, None)
                watt_ms = clock.get("watt_ms") if isinstance(clock, Mapping) else None
                if (
                    not isinstance(watt_ms, (int, float))
                    or isinstance(watt_ms, bool)
                    or watt_ms < 0
                ):
                    self._clock_said[job_id] = (ws, "none")
                else:
                    self._move_deadline(job_id, a, int(watt_ms), clock.get("running") is True, now)
            if now > a.deadline_ms:
                why = self._past_deadline(job, a, now)
                if why:
                    job.state = "judging"
                    self._forget_clock(job.job)
                    self._event("deadline", job.job, hotkey=a.hotkey, why=why)
                    late = (job, a)
        if late is not None:
            self._start_judge(*late)

    def _move_deadline(
        self, job_id: str, a: Attempt, watt_ms: int, running: bool, now: int
    ) -> None:
        """The attempt's deadline from a fresh clock read (under the lock): never earlier than it
        was, at most the ceiling; past it, the attempt is over (``past``)."""
        ceiling = self._ceiling_ms(a)
        due = min(ceiling, a.accepted_ms + self.deadline_s * 1000 + watt_ms)
        if running:  # the clock is paused: read again in a moment
            due = max(due, min(ceiling, now + int(CLOCK_RECHECK_S * 1000)))
        if due > a.deadline_ms:
            a.deadline_ms = due
            self._event(
                "clock", job_id, hotkey=a.hotkey, watt_ms=watt_ms, running=running, deadline_ms=due
            )
        if now > a.deadline_ms:
            self._clock_said[job_id] = (a.workspace, "past")
        else:
            self._clock_next.pop(job_id, None)

    def _want(self, now: int) -> int:
        """How many jobs to claim now: one per free miner that takes client jobs (the admitted
        ones; with the lanes open, those of the production lane), after the held jobs, within
        ``max_inflight`` (improvement jobs take none of it)."""
        inflight = self._inflight()
        held = sum(1 for j in self.jobs.values() if j.state == "queued" and j.kind == "client")
        reg = set(self.registered())
        takes = self._takes_client(now)
        free = sum(
            1
            for m in self.miners.values()
            if takes(m)
            and m.key_id
            and not m.job
            and m.hotkey in reg
            and m.blocked_until_ms <= now
            and now - m.last_seen_ms <= ALIVE_S * 1000
            and now - m.cancelled_ms >= self.cancel_cooloff_s * 1000
            and not self._held_off(m.hotkey, now)
        )
        return max(0, min(free - held, self.max_inflight - inflight - held))

    def _inflight(self, *, improvement: bool = False) -> int:
        """Inside a mutation: the jobs being granted, worked or judged -- client and entry-test
        jobs only, unless ``improvement``. ``max_inflight`` bounds the client work; an
        improvement job holds none of it, and is handed out only while the count with the
        improvement jobs is under it."""
        return sum(
            1
            for j in self.jobs.values()
            if j.state in ("assigning", "assigned", "working", "judging")
            and (improvement or j.kind != "improvement")
        )

    def _lease(self, now: int) -> None:
        """Renew the lease on every claimed job not yet done (the platform re-queues a job whose
        lease lapses); a job the platform no longer holds for us (cancelled, re-queued) is dropped
        here. Run by the heartbeat thread (or by ``tick`` when there is none)."""
        if not self._lease_lock.acquire(blocking=False):
            return
        try:
            if now - self._leased_ms < self.lease_every_s * 1000:
                return
            self._leased_ms = now
            with self._lock:
                open_jobs = [
                    j.job
                    for j in self.jobs.values()
                    if j.kind == "client" and (j.state != "done" or self._held_for_review(j))
                ]
                # a builder accepted these: the platform charges a client's cancel from then on
                working = [
                    j.job
                    for j in self.jobs.values()
                    if j.kind == "client"
                    and j.attempts
                    and j.attempts[-1].accepted_ms
                    and j.state in ("working", "judging")
                ]
            if not open_jobs:
                return
            try:
                out = self.platform.lease(open_jobs, working=working)
            except PlatformError:
                return
            for job_id in out.get("lost") or []:
                job = self.jobs.get(str(job_id))
                if job is not None and self._held_for_review(job):
                    with self._mut():  # the platform let it go (cancelled, re-queued): stop leasing
                        job.result = {**job.result, "released": True}
                    continue
                with contextlib.suppress(DeskError):
                    self.cancel(str(job_id), lost=True)
        finally:
            self._lease_lock.release()

    def reconcile(self) -> int:
        """After a restart: the jobs the platform says we hold that the store does not know are
        taken again from scratch (with a store, the ones it knows keep their attempts). Returns how
        many were new."""
        n = 0
        for payload in self.platform.claimed():
            if str(payload.get("job")) not in self.jobs:
                self.create(payload)
                n += 1
        return n

    def _spawn_flush(self) -> None:
        with self._lock:
            if not self._outbox:
                return
        self._spawn(self._flush)

    def _flush(self) -> None:
        """Ended jobs' results go back to the platform, which charges (delivered) or not, and
        releases the hold; a result the platform did not take stays in the outbox (persisted) and
        is sent again later.

        **No result starves the others.** A refused result backs off on its own
        (:meth:`_outbox_refused`: 10 s, doubling to 5 min) and is not sent again before then; the
        results due are sent fewest refusals first, so a result the platform keeps refusing (one
        job's delivery it cannot keep) goes last, after every other job's. Only a refusal that
        holds the whole queue role (the platform's load, a frozen key: ``held``) stops the walk,
        since every later call would fail the same way; a refusal raised locally by that hold is
        not the job's and does not back it off."""
        if not self._flushing.acquire(blocking=False):
            return
        try:
            now = self.now_ms()
            with self._lock:
                for k in [k for k in self._outbox_retry if k not in self._outbox]:
                    del self._outbox_retry[k]
                retry = {k: dict(v) for k, v in self._outbox_retry.items()}
                todo = sorted(
                    (k for k in self._outbox if int(retry.get(k, {}).get("next_ms", 0)) <= now),
                    key=lambda k: int(retry.get(k, {}).get("tries", 0)),
                )
            for job_id in todo:
                with self._lock:
                    job = self.jobs.get(job_id)
                    result = dict(job.result) if job else None
                if result is not None:
                    with self._lock:
                        if job is not None:
                            result["versions"] = self.versions(job)
                    try:
                        answer = self.platform.complete(job_id, result)
                    except PlatformError as e:
                        if e.code in REFUSED_DELIVERY:
                            self._refused_delivery(job_id, e)
                            continue
                        if e.code in REFUSED_BUILD and result.get("label") == "delivered":
                            self._refused_build(job_id, e)
                            continue
                        local = e.code == "backoff" or isinstance(e, RoleFrozenError)
                        if not local:  # the platform answered THIS result: it backs off alone
                            self._outbox_refused(job_id, e)
                        if e.held:
                            break  # the whole queue role waits: the rest on a later tick
                        continue  # anything else: sent again later, the others go on now
                    if (
                        result.get("label") == "delivered"
                        and result.get("charge")
                        and isinstance(answer, Mapping)
                        and answer.get("charged") is False
                    ):
                        self._uncharged(job_id, answer)
                    elif (
                        result.get("label") == "delivered"
                        and result.get("charge")
                        and self.on_delivered is not None
                    ):
                        try:
                            self.on_delivered(job_id, str(result.get("hotkey") or ""))
                        except Exception as e:  # noqa: BLE001 -- a review never blocks a delivery
                            self.log(f"review queue: {type(e).__name__}: {e}")
                    self._archive_job(
                        job_id,
                        "ended",
                        answer=dict(answer) if isinstance(answer, Mapping) else None,
                        sent=result,
                    )
                with self._mut():
                    if job_id in self._outbox:
                        self._outbox.remove(job_id)
                    self._outbox_retry.pop(job_id, None)
        finally:
            self._flushing.release()

    def _outbox_refused(self, job_id: str, e: PlatformError) -> None:
        """The platform did not take a job's result: it is sent again after a delay that doubles
        with each refusal (``OUTBOX_RETRY_S`` up to ``OUTBOX_RETRY_MAX_S``), persisted with the
        outbox. Refused for ``OUTBOX_ALERT_AFTER_S`` or more, an ALERT names the job and the
        platform's words, at most every ``OUTBOX_ALERT_EVERY_S`` per job."""
        now = self.now_ms()
        with self._mut():
            if job_id not in self._outbox:
                return
            row = self._outbox_retry.setdefault(job_id, {"tries": 0, "first_ms": now})
            row["tries"] = int(row.get("tries", 0)) + 1
            delay = min(OUTBOX_RETRY_MAX_S, OUTBOX_RETRY_S * 2 ** min(row["tries"] - 1, 30))
            row["next_ms"] = now + int(delay * 1000)
            row.update(status=e.status, code=e.code, error=str(e)[:300])
            first, said = int(row.get("first_ms", now)), int(row.get("said_ms", 0) or 0)
            alert = now - first >= OUTBOX_ALERT_AFTER_S * 1000 and (
                not said or now - said >= OUTBOX_ALERT_EVERY_S * 1000
            )
            if alert:
                row["said_ms"] = now
            tries = row["tries"]
        if alert:
            self.log(
                f"ALERT: job {job_id}: the platform has refused its result for "
                f"{(now - first) / 60_000:.0f} min ({tries} tries; last {e.status} "
                f"{e.code or 'no code'}: {str(e)[:200]}); sent again every "
                f"{delay:.0f} s, the other results are not held back"
            )

    @staticmethod
    def _held_for_review(job: Job) -> bool:
        """A job whose delivery the platform refused: still claimed there, so still leased."""
        return job.result.get("label") == "delivery refused" and not job.result.get("released")

    def _refused_delivery(self, job_id: str, e: PlatformError) -> None:
        """The platform refused a delivered result on provenance (409 ``delivery_not_of_job`` or
        ``delivery_digest_mismatch``): nothing was kept or charged and the job stays claimed for
        review. A security ALERT; the result is never sent again (the same bytes would be refused
        again).

        **Whose failure.** The validator's (or the platform's), never the miner's: the result names
        the validator's own fork, made from the miner's workspace AFTER it was frozen, which only
        the validator's key can write, and its digest is the one the validator's gate read on that
        fork. A miner can neither substitute the workspace (``submit`` takes only its own granted
        one) nor move the fork's digest. So the job's scores are withdrawn -- the pass is not
        rewarded for a delivery that did not happen, and the held failures it turned into zeros
        are not counted either -- and nobody is penalised. The job keeps its lease (the platform
        holds it claimed) until the platform drops it or the client cancels."""
        with self._mut():
            job = self.jobs.get(job_id)
            if job is None:
                return
            if job_id in self._outbox:
                self._outbox.remove(job_id)
            self._outbox_retry.pop(job_id, None)
            gone = self.ledger.withdraw(job_id)
            self._unscore(job, gone)
            row = {
                "job": job_id,
                "code": e.code,
                "error": str(e)[:300],
                "hotkey": str(job.result.get("hotkey") or ""),
                "workspace": str(job.result.get("workspace") or ""),
                "digest": str(job.result.get("digest") or ""),
                "withdrawn": len(gone),
                "at_ms": self.now_ms(),
            }
            job.result = {
                **job.result,
                "label": "delivery refused",
                "charge": False,
                "refused": row,
            }
            self.delivery_refusals.append(row)
            del self.delivery_refusals[:-500]
        self.log(
            f"ALERT: the platform refused job {job_id}'s delivery ({e.code}: {e}); not sent again, "
            f"its scores withdrawn, the job held for review"
        )

    def _refused_build(self, job_id: str, e: PlatformError) -> None:
        """The platform refused a delivered result for what the builder did (:data:`REFUSED_BUILD`:
        an assembly round that dropped a part it was given, or a change request its failing check
        does not reproduce). Nothing was kept or charged; the result is not sent again.

        **Whose failure.** The builder's: its attempt fails (``refused``, counted toward the job's
        attempt cap, scored 0 at once like a timeout), the platform's words are its ``outcome``
        (the miner's ``failures`` show them), and the job goes back to the queue for ANOTHER miner,
        from scratch (its brief or seed). The job's pass is withdrawn -- the delivery did not
        happen -- and what the pass had settled is undone (an overturned rejection is not overturned
        any more); every failed attempt keeps its 0. Past the cap the job ends "didn't finish"."""
        with self._mut():
            job = self.jobs.get(job_id)
            if job is None or job.state != "done" or job.result.get("label") != "delivered":
                return
            if job_id in self._outbox:
                self._outbox.remove(job_id)
            self._outbox_retry.pop(job_id, None)
            fork = str(job.result.get("workspace") or "")
            a = next(
                (x for x in reversed(job.attempts) if x.kind == "pass" and x.fork == fork), None
            )
            if a is None:
                a = next((x for x in reversed(job.attempts) if x.kind == "pass"), None)
            gone = self.ledger.withdraw(job_id)
            self._unscore(job, gone)
            for o in gone:
                if o.kind != "pass":
                    self.ledger.add(o)  # a failed attempt keeps its 0
            parts = e.detail.get("parts") if isinstance(e.detail, Mapping) else None
            words = " ".join(str(e).split())[:1000]
            if isinstance(parts, list) and parts:
                named = ", ".join(str(p)[:60] for p in parts[:12])
                words += f" (parts: {named})" if named not in words else ""
            why = f"the platform refused the delivery ({e.code}): {words}"
            hotkey = str(job.result.get("hotkey") or (a.hotkey if a else ""))
            if a is not None:
                a.outcome, a.kind = why, "refused"
                self.ledger.add(
                    JobOutcome(
                        job=job.job,
                        hotkey=a.hotkey,
                        ended_ms=self.now_ms(),
                        accepted=True,
                        on_time=bool(job.result.get("on_time")),
                        deliverable=False,
                        stage=e.code,
                        kind="refused",
                    )
                )
            if fork:
                self._spawn(self._drop_quietly, "", fork)
            self._final.discard(job_id)
            self._event("delivery-refused", job_id, hotkey=hotkey, code=e.code, why=words[:200])
            counted = [x for x in job.attempts if x.kind not in UNCOUNTED]
            if len(counted) < self.max_attempts:
                job.state, job.result = "queued", {}
                job.queued_ms = self.now_ms()
                self._event("requeued", job_id, attempts=len(job.attempts))
            else:
                job.state = "done"
                job.result = {
                    "label": "didn't finish",
                    "charge": False,
                    "review": False,
                    "why": why,
                    "messages": [
                        {"category": x.category, "message": x.message}
                        for x in job.attempts
                        if x.kind == "reject"
                    ],
                    "hotkey": hotkey,
                    "workspace": "",
                    "attempts": len(job.attempts),
                }
                self._outbox.append(job_id)
                self._event("ended", job_id, label="didn't finish", attempts=len(job.attempts))
        self.log(f"job {job_id}: the platform refused {hotkey[:10]}'s delivery ({e.code}): {words}")

    def _uncharged(self, job_id: str, answer: Mapping[str, Any]) -> None:
        """The platform took a delivered result and charged nothing (the client cancelled while it
        was sent, or the delivery could not be kept): no delivery happened, so the job's scores are
        withdrawn as for a refused delivery, and nobody is penalised. Not sent again."""
        with self._mut():
            job = self.jobs.get(job_id)
            if job is None:
                return
            gone = self.ledger.withdraw(job_id)
            self._unscore(job, gone)
            job.result = {
                **job.result,
                "label": str(answer.get("label") or "not charged")[:40],
                "charge": False,
                "uncharged": True,
                "withdrawn": len(gone),
            }
        self.log(
            f"job {job_id}: the platform charged nothing for its delivery "
            f"({answer.get('label') or 'no label'}); its scores withdrawn"
        )

    # -- refused grants ----------------------------------------------------------------------------

    def _grant_token(self, now: int) -> bool:
        """Inside a mutation: one grant call from the bucket of :attr:`grant_per_min` a minute
        (all jobs together), or False when it is empty: the validator's workspaces key keeps its
        headroom for judging however many grants are refused."""
        rate = max(1, self.grant_per_min)
        if self._grant_tokens_ms:
            gained = (now - self._grant_tokens_ms) / 60_000 * rate
            self._grant_tokens = min(float(rate), self._grant_tokens + max(0.0, gained))
        self._grant_tokens_ms = now
        if self._grant_tokens < 1.0:
            return False
        self._grant_tokens -= 1.0
        return True

    def _live_grants(self, hotkey: str) -> bool:
        """Inside the lock: whether this validator holds a live grant of ``hotkey``'s -- one being
        made, an attempt assigned or worked, or one judged at its deadline (its miner's
        workspace) -- so a sweep of the miner's open job workspaces would cut live work."""
        return any(
            (j.state == "assigning" and j.granting == hotkey) or self._live_workspaces(hotkey, j)
            for j in self.jobs.values()
        )

    @staticmethod
    def _live_workspaces(hotkey: str, job: Job) -> list[str]:
        """Inside the lock: the workspaces of ``job`` that ``hotkey`` is working for this
        validator now -- its attempt assigned or worked, or judged at its deadline: what a
        job-scoped close of its grants keeps open."""
        last = job.attempts[-1] if job.attempts else None
        if last is None or last.hotkey != hotkey or not last.workspace:
            return []
        if job.state in ("assigned", "working") or (
            job.state == "judging" and not last.submitted_ms
        ):
            return [last.workspace]
        return []

    def _note_maybe(self, hotkey: str, job_id: str) -> None:
        """Inside a mutation: a grant of ``job_id`` to ``hotkey`` may have been made with its
        answer lost; its grants to the miner are closed at a quota refusal and when it ends."""
        jobs = self._maybe.setdefault(hotkey, [])
        if job_id not in jobs:
            jobs.append(job_id)
            del jobs[:-SWEEP_JOBS_MAX]

    def _forget_maybe(self, hotkey: str, job_id: str) -> None:
        jobs = self._maybe.get(hotkey)
        if jobs and job_id in jobs:
            jobs.remove(job_id)
        if hotkey in self._maybe and not self._maybe[hotkey]:
            del self._maybe[hotkey]

    def _queue_sweep(self, hotkey: str, why: str, job: str = "") -> None:
        """Inside a mutation: ``hotkey``'s grants are to be closed on the platform
        (:meth:`_sweep_grants`): those of ``job`` (a grant a restart cut off), or, without one
        (a quota refusal), of each job whose work here it no longer holds live. It gets no job
        until then."""
        row = self._sweep.setdefault(hotkey, {"why": why, "tries": 0, "next_ms": 0, "jobs": []})
        jobs = row.setdefault("jobs", [])
        if job and job not in jobs:
            jobs.append(job)
        if not job:
            row["quota"] = True

    def _sweep_jobs(self, hotkey: str, row: Mapping[str, Any]) -> list[tuple[str, list[str]]]:
        """Inside the lock: the jobs a sweep of ``hotkey`` closes, each with the workspaces it
        keeps (the attempt live here, if any): the jobs it names (a grant cut off by a restart)
        and, after a quota refusal, each job whose grant to it may have been made with the answer
        lost, then every open job here -- one in which it holds no live work -- the newest first,
        :data:`SWEEP_JOBS_MAX` at most. A job whose grant to it is being made is never closed."""
        named = [str(j) for j in row.get("jobs") or []]
        if row.get("quota"):
            named += self._maybe.get(hotkey, [])
            open_jobs = sorted(
                (j for j in self.jobs.values() if j.state != "done"),
                key=lambda j: j.created_ms,
                reverse=True,
            )
            named += [j.job for j in open_jobs if not self._live_workspaces(hotkey, j)]
        out: list[tuple[str, list[str]]] = []
        for job_id in dict.fromkeys(named):
            job = self.jobs.get(job_id)
            if job is not None and job.state == "assigning" and job.granting == hotkey:
                continue
            out.append((job_id, self._live_workspaces(hotkey, job) if job is not None else []))
        return out[:SWEEP_JOBS_MAX]

    def _may_close_job(self, hotkey: str) -> bool:
        """Inside the lock: whether a job-scoped close of ``hotkey``'s grants may be sent: the
        platform takes them, or it is not known yet and the miner holds no live work here (a
        platform from before them freezes every open job workspace of the hotkey instead)."""
        if getattr(self.platform, "close_job_grants", None) is None:
            self._job_close = False  # a platform client from before job-scoped closes
        if self._job_close is None:
            return not self._live_grants(hotkey)
        return self._job_close

    def _job_close_unsupported(self, why: str) -> None:
        self._job_close = False
        if not self._job_close_said:
            self._job_close_said = True
            self.log(
                f"the platform does not take a job-scoped close of a miner's grants ({why}): a "
                "sweep freezes all of a miner's open job workspaces, and only while it holds no "
                "live work here"
            )

    def _ask_close_job(self, hotkey: str, job_id: str, keep: list[str]) -> list[str] | None:
        """One job-scoped close (``close_job_grants``): the workspaces frozen, or None when the
        platform does not take one (it answered 400/422; nothing was closed) or refused it
        otherwise (:class:`PlatformError` re-raised for the caller, but 404: nothing there). A
        platform from before them answers the whole-hotkey close it made instead (no ``job``):
        its frozen list is what it did, and it is never sent one again."""
        try:
            out = self.platform.close_job_grants(hotkey, job_id, keep)
        except PlatformError as e:
            if e.status in JOB_CLOSE_UNSUPPORTED and not e.ours:
                self._job_close_unsupported(f"{e.status} {e.code or 'no code'}")
                return None
            if e.status == 404:
                return []
            raise
        frozen = [str(w) for w in (out.get("frozen") or [])]
        if "job" not in out:
            self._job_close_unsupported("it answered a whole-hotkey close")
        else:
            self._job_close = True
        return frozen

    def _sweep_grants(self) -> None:
        """Close the grants of each miner queued for a sweep: the job-scoped close of each job it
        names (:meth:`_sweep_jobs`), keeping its live attempts here -- workspaces granted for work
        the validator no longer tracks (a grant cut off by a restart, or a timeout, whose id it
        never learned). Only where the platform does not take a job-scoped close is the miner's
        every open job workspace frozen instead (``close_grants``), once it holds no live work
        here -- the sweep waits until then. A sweep the platform did not take is asked again later
        (:data:`SWEEP_RETRY_S`, doubling). The miner gets no job until it is done; a quota hold
        lifts at once when the sweep freed something."""
        if not self._sweeping.acquire(blocking=False):
            return
        try:
            now = self.now_ms()
            with self._lock:
                due = [hk for hk, r in self._sweep.items() if int(r.get("next_ms", 0)) <= now]
            for hk in due:
                self._sweep_one(hk, now)
        finally:
            self._sweeping.release()

    def _sweep_one(self, hk: str, now: int) -> None:
        with self._lock:
            row = self._sweep.get(hk)
            if row is None:
                return
            why = str(row.get("why") or "")
            jobs = self._sweep_jobs(hk, row)
            usable = self._may_close_job(hk)
        frozen: list[str] = []
        done: list[str] = []
        whole = False
        try:
            if usable:
                for job_id, keep in jobs:
                    got = self._ask_close_job(hk, job_id, keep)
                    if got is None:
                        break  # not taken: the whole-hotkey sweep below, when it is safe
                    frozen += got
                    done.append(job_id)
                    if self._job_close is False:  # an older platform closed every one of them
                        whole = True
                        break
            if self._job_close is False and not whole:
                with self._lock:
                    live = self._live_grants(hk)
                if live:
                    return  # it would cut live work here: asked again once there is none
                try:
                    out = self.platform.close_grants(hk)
                except PlatformError as e:
                    if e.status != 404:  # nothing of that hotkey there is a sweep done
                        raise
                    out = {}
                frozen += [str(w) for w in (out.get("frozen") or [])]
                whole = True
            elif self._job_close is None and not usable:
                return  # unknown, and it holds live work here: asked again once it holds none
        except PlatformError as e:
            with self._mut():
                row = self._sweep.get(hk)
                if row is not None:
                    row["tries"] = int(row.get("tries", 0)) + 1
                    delay = min(GRANT_RETRY_MAX_S, SWEEP_RETRY_S * 2 ** min(row["tries"] - 1, 30))
                    row["next_ms"] = now + int(delay * 1000)
                    left = [j for j in row.get("jobs") or [] if j not in done]
                    row["jobs"] = left
                for job_id in done:
                    self._forget_maybe(hk, job_id)
            self._say(
                f"sweep:{hk}:{e.code or e.status}",
                f"miner {hk[:10]}: the close of its grants was refused "
                f"({e.status} {e.code or 'no code'}: {str(e)[:200]}); asked again later",
            )
            return
        with self._mut():
            self._sweep.pop(hk, None)
            for job_id in list(self._maybe.get(hk, [])) if whole else done:
                self._forget_maybe(hk, job_id)
            if frozen:
                self._miner_cool.pop(hk, None)
        scope = "every open job workspace" if whole else f"the grants of {len(done)} job(s)"
        self.log(
            f"miner {hk[:10]}: {len(frozen)} open job workspace(s) frozen on the platform "
            f"({why}; {scope})"
        )

    def _say(self, key: str, line: str) -> None:
        """Log ``line`` the first time ``key`` happens, then at most every
        :data:`GRANT_LOG_EVERY_S`, saying how many times it happened since the last line."""
        now = self.now_ms()
        with self._lock:
            row = self._grant_said.get(key)
            if row is not None and now - row["said_ms"] < GRANT_LOG_EVERY_S * 1000:
                row["n"] += 1
                return
            if len(self._grant_said) > 2000:  # forget the kinds not seen for a day
                day = now - 86_400_000
                self._grant_said = {k: v for k, v in self._grant_said.items() if v["said_ms"] > day}
            n = row["n"] if row is not None else 0
            self._grant_said[key] = {"said_ms": now, "n": 0}
        since = f" [{n} more since the last line]" if n else ""
        self.log(line + since)

    @staticmethod
    def _grant_refusal(e: PlatformError) -> str:
        """``miner`` (about the miner: :data:`MINER_REFUSALS`), ``busy`` (the workspace a
        revision forks has a run going on it: :data:`WORKSPACE_BUSY`, or its words), ``permanent``
        (the platform can never make this job's workspace: a 400, 404 or 410 that is not the
        validator's own side -- a revision's seed workspace swept away) or ``transient`` (its
        rate, its load, a timeout: asked again later)."""
        if e.code in MINER_REFUSALS:
            return "miner"
        words = " ".join(str(e).split())
        if (
            e.code == WORKSPACE_BUSY
            or (e.code == "busy" and e.status == 409)
            or any(w in words for w in WORKSPACE_BUSY_WORDS)
        ):
            return "busy"
        if e.code == SEED_NOT_FOUND:
            return "permanent"  # the seed workspace is gone: no grant of this job can be made
        if not e.ours and e.status in (400, 404, 410):  # an older platform: a bare 404
            return "permanent"
        return "transient"

    def _grant_refused(self, job: Job, m: Miner, e: PlatformError) -> None:
        """The platform refused the grant of ``job`` to ``m``. The job goes back to the queue,
        and never straight back to the same refusal:

        - **about the miner** (:data:`MINER_REFUSALS`): a suspended miner is blocked and an
          unlinked one loses its key here, as before; one at its quota of open job workspaces, or
          of another network, is offered no job for :data:`MINER_COOL_S`. The job goes to another
          miner on the next tick. A miner at its quota while this validator holds none of its
          live work holds workspaces nobody tracks (a grant whose answer was lost): they are
          swept (:meth:`_sweep_grants`).
        - **about the job**: it is not offered again for :data:`GRANT_RETRY_S`, doubling up to
          :data:`GRANT_RETRY_MAX_S`; a 429 (the validator's own rate) also stops every grant for
          :data:`GRANT_RATE_PAUSE_S`. A refusal that can never succeed (:meth:`_grant_refusal`)
          ends a client job "didn't finish" at its :data:`GRANT_PERMANENT_TRIES`-th: nobody
          scored, the platform told.
        - **a busy source workspace** (``busy``: a revision forks the delivered workspace, and a
          run is still going on it): a wait, never counted toward those tries. Offered again
          after :data:`GRANT_RETRY_S`, doubling up to :data:`GRANT_BUSY_RETRY_MAX_S`, until the
          job's own deadline (:attr:`deadline_s` from its claim); a client job still refused then
          ends "didn't finish", as above.

        **An improvement job** is never held for a grant that cannot be made: a refusal that is
        not a passing one (the validator's rate, the platform's load, a busy workspace) ends it
        with no outcome -- the try is gone, taken, or over the miner's quota there -- and its
        miner is asked nothing for :data:`IMPROVEMENT_PAUSE_S`.

        One log line per refusal kind, throttled (:meth:`_say`)."""
        if e.code == SUSPENDED:
            self._suspended(m.hotkey)
        kind = self._grant_refusal(e)
        if job.kind == "improvement" and (
            kind in ("miner", "permanent") or e.code.startswith("improvement_")
        ):
            with self._mut():
                if e.code == NOT_LINKED:
                    m.key_id = ""
                if m.job == job.job:
                    m.job = ""
                job.granting = ""
                self._improvement_wait[m.hotkey] = self.now_ms() + int(IMPROVEMENT_PAUSE_S * 1000)
                # a try the platform no longer holds (404, 410) needs no report
                gone = e.status in (404, 410)
                self._end_improvement(
                    job, None, report="none" if gone else "failed", why=f"no workspace: {e.code}"
                )
            self._say(
                f"improvement-grant:{e.code or e.status}",
                f"improvement {job.job}: grant to {m.hotkey[:10]} refused ({e.status} "
                f"{e.code or 'no code'}: {' '.join(str(e).split())[:200]}): dropped",
            )
            return
        now = self.now_ms()
        words = " ".join(str(e).split())[:200]
        head = (
            f"job {job.job}: grant to {m.hotkey[:10]} refused ({e.status} {e.code or 'no code'}: "
            f"{words})"
        )
        ended = busy_out = 0
        with self._mut():
            if e.code == NOT_LINKED:  # its key is gone there: not available until it asks
                m.key_id = ""
            if m.job == job.job:
                m.job = ""
            job.granting = ""
            if job.state == "assigning":
                job.state = "queued"
            if kind == "miner":
                then = "the job goes to another miner"
                if e.code in (MINER_QUOTA, HOTKEY_NETWORK, MINER_STORAGE):
                    self._miner_cool[m.hotkey] = now + int(MINER_COOL_S * 1000)
                    then = f"the miner gets no job for {MINER_COOL_S / 60:g} min; " + then
                if e.code == MINER_QUOTA and (
                    self._job_close is True or not self._live_grants(m.hotkey)
                ):
                    # its places may be held by grants this validator no longer tracks (an
                    # answer lost): those of the jobs it holds no live work on are closed
                    self._queue_sweep(m.hotkey, "at its quota")
                    then += "; its grants for jobs it holds no live work on here are closed"
                key = f"miner:{m.hotkey}:{e.code}"
            else:
                if kind != "busy" and (
                    e.status == 0 or e.status == 409 or (e.status >= 500 and not e.held)
                ):
                    # no answer (a timeout, the platform unreachable, a gateway's 5xx), or the
                    # same grant still being made: it may exist on the platform, unlearned
                    self._note_maybe(m.hotkey, job.job)
                row = self._grant_retry.setdefault(
                    job.job, {"tries": 0, "permanent": 0, "first_ms": now}
                )
                row["tries"] = int(row.get("tries", 0)) + 1
                if kind == "permanent":
                    row["permanent"] = int(row.get("permanent", 0)) + 1
                if kind == "busy":
                    self._shadow_give_way()  # should the run on that workspace be a shadow run
                cap = GRANT_BUSY_RETRY_MAX_S if kind == "busy" else GRANT_RETRY_MAX_S
                delay = min(cap, GRANT_RETRY_S * 2 ** min(row["tries"] - 1, 30))
                row["next_ms"] = now + int(delay * 1000)
                row.update(status=e.status, code=e.code, error=str(e)[:300])
                if e.status == 429:
                    pause = now + int(GRANT_RATE_PAUSE_S * 1000)
                    self._grant_pause_ms = max(self._grant_pause_ms, pause)
                permanent = int(row.get("permanent", 0))
                if (
                    kind == "permanent"
                    and permanent >= GRANT_PERMANENT_TRIES
                    and job.kind == "client"
                    and job.state == "queued"
                ):
                    self._end_ungrantable(job, e)
                    ended = permanent
                since = int(job.created_ms or row.get("first_ms") or now)
                until = since + self.deadline_s * 1000
                if (
                    kind == "busy"
                    and now >= until
                    and job.kind == "client"
                    and job.state == "queued"
                ):
                    self._end_ungrantable(job, e, busy=True)
                    busy_out = int(row["tries"])
                then = f"offered again in {delay:.0f} s (refusal {row['tries']})"
                if kind == "permanent":
                    then += f", a permanent one ({permanent} of {GRANT_PERMANENT_TRIES})"
                elif kind == "busy":
                    left = max(0, until - now) // 60_000
                    then += (
                        ", the workspace it forks is busy: a wait, not counted "
                        f"(the job's deadline in {left} min)"
                    )
                key = f"job:{job.job}:{e.code or e.status}"
        if ended:
            self.log(
                f"ALERT: {head}: the platform cannot make this job's workspace ({ended} refusals): "
                "it ends didn't finish, not charged, nobody scored"
            )
            return
        if busy_out:
            self.log(
                f"ALERT: {head}: the workspace this job forks stayed busy until the job's deadline "
                f"({busy_out} refusals): it ends didn't finish, not charged, nobody scored"
            )
            return
        self._say(key, f"{head}; {then}")
        if kind == "miner" and m.hotkey in self._sweep:
            self._spawn(self._sweep_grants)

    def _end_ungrantable(self, job: Job, e: PlatformError, *, busy: bool = False) -> None:
        """Inside a mutation: no grant of ``job`` can succeed (its seed workspace is gone, ...),
        or (``busy``) the workspace it forks stayed busy until the job's deadline. It ends
        "didn't finish", not charged, nobody scored (its earlier attempts keep what they scored
        as they ended), and the platform is told with the reason."""
        said = f"({e.status} {e.code or 'no code'}: {' '.join(str(e).split())[:300]})"
        why = (
            f"the workspace this job forks stayed busy until the job's deadline {said}"
            if busy
            else f"the platform cannot make this job's workspace {said}"
        )
        job.state = "done"
        job.result = {
            "label": "didn't finish",
            "charge": False,
            "review": False,
            "why": why,
            "messages": [
                {"category": x.category, "message": x.message}
                for x in job.attempts
                if x.kind == "reject"
            ],
            "hotkey": "",
            "workspace": "",
            "attempts": len(job.attempts),
        }
        self._outbox.append(job.job)
        self._event("ended", job.job, label="didn't finish", ungrantable=e.code or str(e.status))

    def _assign(self, job: Job, m: Miner) -> None:
        reference = ""
        try:
            if job.kind == "improvement":
                ws, reference = self.platform.grant_improvement(m.hotkey, job.job)
            elif job.continuation:
                ws, reference = self.platform.grant_continuation(
                    m.hotkey,
                    seed=job.seed,
                    base=str(job.continuation.get("base") or ""),
                    name=job.job,
                )
            else:
                # an entry test has no client to ask: its workspace says so, or Watt (W0753) wants a
                # citation or an open client decision for every estimate, which the gate refuses
                no_q = {"no_questions": True} if job.kind == "admission" else {}
                ws = self.platform.grant(
                    m.hotkey, brief=job.brief, seed=job.seed, name=job.job, **no_q
                )
        except PlatformError as e:
            self._grant_refused(job, m, e)
            return
        now = self.now_ms()
        if getattr(ws, "existing", False):
            self.log(
                f"job {job.job}: the platform answered {m.hotkey[:10]}'s open workspace for it "
                f"again ({ws}): a grant whose answer was lost, used as this attempt's"
            )
        with self._mut():
            job.granting = ""
            self._forget_maybe(m.hotkey, job.job)
            if any(a.workspace == ws for a in job.attempts):
                # an earlier attempt's workspace, still open there (its freeze was lost): never
                # worked again -- frozen, and the job offered again after a back-off
                self._spawn(self._freeze_quietly, ws)
                self._grant_retry[job.job] = {
                    "tries": 1,
                    "permanent": 0,
                    "first_ms": now,
                    "next_ms": now + int(GRANT_RETRY_S * 1000),
                }
                if m.job == job.job:
                    m.job = ""
                if job.state == "assigning":
                    job.state = "queued"
                return
            if job.state != "assigning" or m.job != job.job:
                # cancelled, or the miner left, while the workspace was being made
                self._spawn(self._freeze_quietly, ws)
                if m.job == job.job:
                    m.job = ""
                if job.state == "assigning":
                    job.state = "queued"
                return
            if job.kind != "improvement":  # the client work's telemetry
                self.assigned[m.hotkey] = self.assigned.get(m.hotkey, 0) + 1
            counted = job.kind == "client" and not job.priority and not job.calibration
            if self.lanes_open and counted:
                self.trial_count += 1  # the one-in-five counter of the open lanes
            if m.cancelled_job == job.job:  # its job again, after a lapsed lease: not "cancelled"
                m.cancelled_job = ""
            job.attempts.append(
                Attempt(
                    hotkey=m.hotkey,
                    workspace=ws,
                    assigned_ms=now,
                    accept_by_ms=now + int(self.accept_s * 1000),
                    reference=str(reference or ""),
                )
            )
            job.state = "assigned"
            self._event(
                "assigned",
                job.job,
                hotkey=m.hotkey,
                attempt=len(job.attempts),
                workspace=ws,
                kind=job.kind,
                no_questions=job.no_questions or None,
            )

    def _fail(
        self,
        job: Job,
        a: Attempt,
        why: str,
        *,
        kind: str,
        outcome: JobOutcome | None = None,
        fork: str = "",
        verdict: Mapping[str, Any] | None = None,
    ) -> None:
        """An attempt that ended without a passing project. Called inside a mutation.

        - ``timeout`` (not accepted, or late and failing), ``copy``, ``reject`` and ``gate`` score 0
          at once.
        - ``dereg`` (the miner left the subnet) scores nobody and does not count toward the cap.
        - An attempt the builder WORKED (accepted) that does not deliver -- a gate failure, or a
          late attempt that fails -- ends the round "not finished": its project (the validator's
          fork, ``fork``) is kept for the client, who may pay for a round that continues it.
        - Two rejections (from ``second_opinion.coldkeys`` coldkeys) end the job "declined"; past
          ``max_attempts`` it is "didn't finish". None is charged.
        """
        a.outcome, a.kind = why, kind
        if kind != "reject":  # a rejection logged its own line
            self._event("attempt-failed", job.job, hotkey=a.hotkey, kind=kind, why=why[:200])
        if job.kind == "improvement":
            # a try that failed: the gate, a copy, or accepted and not delivered by the deadline
            # score 0 (``improvement_failed``); any other end (not accepted in time, the miner
            # gone, the validator's side) makes no outcome. Either way the platform is told, and
            # the device goes back on the lane
            if kind in ("gate", "copy") or (kind == "timeout" and bool(a.accepted_ms)):
                o = outcome or JobOutcome(
                    job=job.job, hotkey=a.hotkey, ended_ms=self.now_ms(), accepted=True
                )
                o.kind, o.lane = kind, "improvement"
                o.device = str(job.improvement.get("device") or "")
                self.ledger.add(o)
            elif kind == "timeout":
                # its acceptance window passed: released, and asked nothing for a while
                self._improvement_wait[a.hotkey] = self.now_ms() + int(IMPROVEMENT_PAUSE_S * 1000)
            self._end_improvement(job, a, report="failed", why=why)
            return
        if job.kind == "admission":
            self._release(a.hotkey, job.job)
            self._event("ended", job.job, label="not admitted", hotkey=a.hotkey)
            job.state = "done"
            job.result = {"label": "not admitted", "charge": False, "why": why}
            if kind in ("gate", "timeout"):
                self.admission_failed[a.hotkey] = self.admission_failed.get(a.hotkey, 0) + 1
            return
        if kind == "gate":
            self._tally(self.failed, a.hotkey, job.job)
        if kind not in UNCOUNTED:
            o = outcome or JobOutcome(
                job=job.job,
                hotkey=a.hotkey,
                ended_ms=self.now_ms(),
                accepted=bool(a.accepted_ms) or kind == "reject",
            )
            o.kind = kind
            self.ledger.add(o)
        self._release(a.hotkey, job.job)
        substantive = [x for x in job.attempts if x.kind in SUBSTANTIVE]
        counted = [x for x in job.attempts if x.kind not in UNCOUNTED]
        cmap = self._cmap()
        owners = {self.coldkey(x.hotkey, cmap) for x in substantive}
        independent = len(owners) >= max(1, self.second_opinion.coldkeys)
        # The builder worked it and it did not deliver: the round ends here, its project kept
        # (DESIGN.md "Continuing an unfinished round"), never handed to another miner from scratch.
        worked = kind in ("gate", "timeout") and bool(a.accepted_ms)
        ends = (len(substantive) >= 2 and independent) or worked
        if not ends and len(counted) < self.max_attempts:
            job.state = "queued"
            job.queued_ms = self.now_ms()
            self._event("requeued", job.job, attempts=len(job.attempts))
            return
        if worked:
            label = "not finished"
            self.not_finished[a.hotkey] = self.not_finished.get(a.hotkey, 0) + 1
        elif ends:
            label = "declined" if all(x.kind == "reject" for x in substantive) else "out of reach"
        else:
            label = "didn't finish"
        if label == "declined":
            self._void_confirmed(job, cmap)
        job.state = "done"
        job.result = {
            "label": label,
            "charge": False,
            "review": label == "declined",
            "why": why,
            "messages": [
                {"category": x.category, "message": x.message}
                for x in job.attempts
                if x.kind == "reject"
            ],
            "hotkey": a.hotkey,
            "workspace": fork,
            "attempts": len(job.attempts),
            **dict(verdict or {}),
        }
        if worked:
            job.result.pop("copy", None)
            job.result["summary"] = a.summary or _gate_summary(kind, verdict or {})
            job.result["summary_by"] = "builder" if a.summary else "gate"
        self._outbox.append(job.job)
        self._event("ended", job.job, label=label, hotkey=a.hotkey, attempts=len(job.attempts))

    def _release(self, hotkey: str, job_id: str, *, clock: bool = True) -> None:
        """Free ``hotkey`` of ``job_id`` -- only of that job: a miner freed at its submit may hold
        another job by the time this one ends. A client job's end restarts the miner's wait clock
        (``free_ms``): it goes to the back of the router's line, a hand-back (reject) included.
        ``clock`` False: an end that is not the builder's doing (a client's cancel, a lapsed lease,
        a round blocked by the platform) frees it with its place in the line kept."""
        m = self.miners.get(hotkey)
        if m is not None and m.job == job_id:
            m.job = ""
            job = self.jobs.get(job_id)
            if clock and job is not None and job.kind == "client":
                m.free_ms = self.now_ms()

    def _event(self, event: str, job: str, **fields: Any) -> None:
        """One structured line per job event (:func:`job_event`)."""
        with contextlib.suppress(Exception):  # a log line never breaks the desk
            self.log(job_event(event, job, **fields))

    # -- judging (section 4) -----------------------------------------------------------------------

    def _judge(self, job: Job, a: Attempt) -> None:
        try:
            self._judge_once(job, a)
        except Exception as e:  # noqa: BLE001 -- never a silent dead judgement, never a hot loop
            self._retry(job, a, f"{type(e).__name__}: {e}", RETRY_FIRST_S)
        finally:
            with self._lock:
                self._judging.discard(job.job)
        self._spawn_flush()
        self._shadow_after(job, a)

    # -- the shadow spot check (:mod:`.shadow`) ----------------------------------------------------

    def _shadow_after(self, job: Job, a: Attempt) -> None:
        """Once a judgement has returned: when it left a final verdict (delivered, or a worked
        attempt that did not pass) on a calibration job whose fork is kept, queue the job's
        shadow spot check at the gate's digest (not where the miner's record was a spot check). The
        verdict, the score and the result are saved by then, and nothing here changes them; it
        never raises."""
        if self.shadow is None:
            return
        with contextlib.suppress(Exception):
            with self._lock:
                result = job.result if isinstance(job.result, Mapping) else {}
                fork = str(result.get("workspace") or "")
                digest = str(result.get("digest") or "")
                final = (
                    job.kind == "client"
                    and bool(job.calibration)
                    and job.state == "done"
                    and bool(job.attempts)
                    and job.attempts[-1] is a
                    and a.kind in ("pass", "gate", "timeout")
                    and bool(fork)
                    and fork == a.fork
                    and not a.gate_spot  # the gate ran the spot check itself
                )
                verdict = "pass" if a.kind == "pass" else "fail"
            if final:
                self.shadow.queue(job.job, digest, fork, verdict)

    def _shadow_ready(self, row: Mapping[str, Any]) -> bool:
        """Whether a queued shadow check may start (under the lock): the platform took the job's
        result, and a delivery's vote is no longer pending where this validator votes -- the
        platform reads the fork for both."""
        job = self.jobs.get(str(row.get("job") or ""))
        if job is None or job.state != "done" or job.job in self._outbox:
            return False
        reviewer = self.reviewer
        if row.get("verdict") == "pass" and reviewer is not None and reviewer.active:
            mine = [r for r in reviewer.queue() if r.get("job") == job.job]
            return bool(mine) and all(r.get("state") != "pending" for r in mine)
        return True

    def _spawn_shadow(self) -> None:
        """Start the next shadow check, one at a time and only while no job is being judged (the
        lowest priority: it takes no lane a judgement could use). Rows that waited a day are
        dropped, old ones pruned (:meth:`.shadow.Shadow.take`, :meth:`.shadow.Shadow.prune`)."""
        if self.shadow is None:
            return
        with contextlib.suppress(Exception):
            self.shadow.prune()
            with self._lock:
                judging = bool(self._judging) or any(
                    j.state == "judging" for j in self.jobs.values()
                )
                # asked even while judging, with nothing ready: the rows that waited are dropped
                key = self.shadow.take((lambda _row: False) if judging else self._shadow_ready)
            if key:
                self._spawn(self.shadow.work, key)

    def _shadow_give_way(self) -> None:
        """A judgement or a grant found the validator's lane or a workspace busy: a shadow run
        that is going is stopped and goes back to its queue."""
        if self.shadow is not None:
            with contextlib.suppress(Exception):
                self.shadow.give_way()

    # -- the validator's fork and its guard run --------------------------------------------------

    def _drop_gate(self, job_id: str, a: Attempt, *, keep_fork: bool = False) -> None:
        """Stop the validator's guard run on ``a``'s fork and delete the fork, in the worker pool
        (a job that ended without a delivery: the fork serves nothing). ``keep_fork``: a round that
        ends not finished keeps its fork, the project the client may continue. Under the lock."""
        stop = self._gate_stop.get(job_id)
        if stop is not None:
            stop.set()
        run, fork = a.gate_run, ("" if keep_fork else a.fork)
        a.gate_run = ""
        if run or fork:
            self._spawn(self._drop_quietly, run, fork)

    def _drop_quietly(self, run: str, fork: str) -> None:
        if run:
            with contextlib.suppress(PlatformError):
                self.platform.cancel_run(run)
        if fork:
            with contextlib.suppress(PlatformError):
                self.platform.delete(fork)

    def _retry(self, job: Job, a: Attempt, why: str, first_s: float) -> None:
        """A judgement that failed on OUR side: judged again after a back-off (doubling from
        ``first_s``, at most ``RETRY_MAX_S``, with jitter) -- never scored, never sent to another
        miner. Past ``judge_max_retries`` retries, or ``judge_give_up_s`` since the first, the
        job ends "didn't finish": not charged, nobody scored."""
        with self._mut():
            if job.state != "judging" or not job.attempts or job.attempts[-1] is not a:
                return  # ended meanwhile (a cancel)
            now = self.now_ms()
            a.retries += 1
            a.first_retry_ms = a.first_retry_ms or now
            a.outcome = f"judging retried: {why[:200]}"
            a.last_retry = why[:200]
            if a.retries > self.judge_max_retries or (
                now - a.first_retry_ms >= self.judge_give_up_s * 1000
            ):
                self._give_up(job, a, why)
                return
            delay = min(RETRY_MAX_S, first_s * 2 ** (a.retries - 1))
            delay *= 0.8 + 0.4 * self.rng.random()
            self._retry_at[job.job] = time.monotonic() + delay
            self._event(
                "judge-retry",
                job.job,
                hotkey=a.hotkey,
                retry=a.retries,
                in_s=round(delay, 1),
                gate_run=a.gate_run,
                why=why[:200],
            )

    def _give_up(self, job: Job, a: Attempt, why: str) -> None:
        """Inside a mutation: the validator could not judge this attempt on its own side. The job
        ends "didn't finish", charged nothing (the platform releases the hold); this attempt scores
        nobody; the miner is freed and the fork deleted."""
        a.outcome = f"the validator could not judge it: {why[:200]}"
        a.kind = "ours"
        if job.kind == "improvement":
            self._end_improvement(job, a, report="failed", why=a.outcome)
            self.log(f"improvement {job.job} ended without a judgement on the validator's side")
            return
        self._event("ended", job.job, label="didn't finish", hotkey=a.hotkey, ours=True)
        self._release(a.hotkey, job.job)
        self._drop_gate(job.job, a)
        job.state = "done"
        if job.kind == "admission":
            job.result = {"label": "not admitted", "charge": False, "why": a.outcome}
        else:
            job.result = {
                "label": "didn't finish",
                "charge": False,
                "why": "the validator could not judge the delivery",
                "attempts": len(job.attempts),
            }
            self._outbox.append(job.job)
        self.log(
            f"ALERT: job {job.job} ended without a judgement after {a.retries} retries on the "
            f"validator's side ({why[:200]}): not charged, nobody scored"
        )

    def _host_blocked(self, job: Job, a: Attempt, fork: str, why: str) -> None:
        """A Watt run of the gate answered ``host_refused``: the platform (the host) refused a run's
        result for a reason of its own, not the design's. The round ends **blocked by the
        platform**: its project (the validator's fork) is kept and named, nothing is charged, the
        platform is told (result ``host_blocked`` with the why), and an ALERT is logged. The
        attempt is UNCOUNTED (:data:`UNCOUNTED`): no 0 in the ledger, not toward the job's attempt
        cap, not "not finished" nor a gate failure against the miner, and the miner's wait clock
        is put back where its submit found it. An entry test so blocked may be asked for again at
        once; an improvement job ends without an outcome."""
        why = " ".join(str(why or "").split())[:500] or "the platform refused a run's result"
        with self._mut():
            if job.state != "judging" or not job.attempts or job.attempts[-1] is not a:
                self._drop_gate(job.job, a)
                return  # cancelled (or lost) while it was judged
            a.outcome, a.kind = f"blocked by the platform: {why}", HOST_BLOCKED
            self._event(
                "host-blocked",
                job.job,
                hotkey=a.hotkey,
                why=why[:200],
                reported=bool(a.host_refused) or None,
            )
            m = self.miners.get(a.hotkey)
            if m is not None and m.job == job.job:  # judged at its deadline: still held
                self._release(a.hotkey, job.job, clock=False)
            elif m is not None and a.clock_set_ms and m.free_ms == a.clock_set_ms:
                m.free_ms = a.clock_before_ms  # its submit moved it, nothing since
            if job.kind == "improvement":
                self._end_improvement(job, a, report="failed", why=a.outcome)
                return
            if job.kind == "admission":
                self._drop_gate(job.job, a)
                if m is not None:
                    m.admission_ms = 0  # not the miner's failure: it may ask again at once
                job.state = "done"
                job.result = {"label": "not admitted", "charge": False, "why": a.outcome}
                return
            self._drop_gate(job.job, a, keep_fork=True)
            job.state = "done"
            job.result = {
                "label": HOST_BLOCKED,
                "kind": HOST_BLOCKED,
                "charge": False,
                "review": False,
                "why": why,
                "host_refused": {"code": "host_refused", "why": why},
                "hotkey": a.hotkey,
                "workspace": fork,
                "digest": a.gate_digest or a.digest,
                "attempts": len(job.attempts),
            }
            if a.summary:
                job.result["summary"], job.result["summary_by"] = a.summary, "builder"
            self._outbox.append(job.job)
            self._event("ended", job.job, label=HOST_BLOCKED, hotkey=a.hotkey)
        self.log(
            f"ALERT: job {job.job} blocked by the platform: a Watt run's result was refused by the "
            f"host ({why[:200]}); the round ends uncharged, its project kept, nobody scored"
        )

    @staticmethod
    def _ours(e: PlatformError) -> bool:
        """Whether a platform failure while judging is the validator's side (its credential, its
        quotas, the platform's or Watt's load), never the miner's."""
        return e.ours or e.status in (0, 408, 429) or e.status >= 500 or e.code in OURS_BUSY

    def _guard_run(
        self,
        fork: str,
        full: bool,
        started: Callable[[str], None],
        stop: threading.Event,
        budget_s: float = 0.0,
    ) -> dict[str, Any]:
        """The gate's ``watt report`` on ``fork``, waited for at most ``budget_s``
        (:meth:`_gate_budget`): the files only when the miner's record is a full guard (``full``),
        else the guard and the files. The guard is asked for in full (``full``,
        every mutant): only a full record proves a design, and Watt's bench runs one by itself only
        where it is set to (``WATT_GUARD_FULL``). A platform or bench that refuses ``full`` (an
        older platform, an account that is not the operator's) is asked the earlier way, and not
        asked for ``full`` again."""
        budget_s = budget_s or self.gate_run_s
        if full:
            args: dict[str, Any] = {}
        elif self._full_refused:
            args = {"mutate": True}
        else:
            args = {"mutate": True, "full": True}
        try:
            return self.platform.run(
                fork, "report", args, budget_s=budget_s, on_run=started, stop=stop
            )
        except PlatformError as e:
            if "full" not in args or e.status not in (400, 403, 422):
                raise
            self._full_refused = True
            self.log(f"gate: full guard refused ({e.status} {e.code}): asking the earlier way")
            return self.platform.run(
                fork,
                "report",
                {"mutate": True},
                budget_s=budget_s,
                on_run=started,
                stop=stop,
            )

    def _status(self, fork: str) -> dict[str, Any]:
        return _status_of(self.platform.run(fork, "status", {}))

    def _gate_ran_s(self, a: Attempt | None) -> int:
        """How long the attempt's guard run has been going, in whole seconds (0: not known)."""
        if a is None or not a.gate_started_ms:
            return 0
        return max(0, round((self.now_ms() - a.gate_started_ms) / 1000))

    def _gate_max_s(self, a: Attempt | None = None) -> float:
        """The most one validator guard run is given: ``gate_run_max_s`` (3 h), or more, up to the
        job's wall-clock ceiling when that is further (owner 2026-12-16: the gate's guard is not
        killed by the old 3 h; the job's ceiling bounds it, and it is outside the builder's
        compute budget, owner 2026-12-17). A builder that submits near its ceiling still gets the
        3 h."""
        most = max(self.gate_run_s, self.gate_run_max_s)
        if a is not None and a.accepted_ms:
            most = max(most, (self._ceiling_ms(a) - self.now_ms()) / 1000)
        return most

    def _gate_budget(
        self,
        fork: str,
        digest: str,
        jid: str = "",
        a: Attempt | None = None,
        least_s: float = 0.0,
    ) -> float:
        """The budget of the validator's guard run on ``fork``: ``gate_run_s``, or
        ``GATE_RUN_SCALE`` times the miner's own guard run on this digest when that is longer
        (Watt's trace in the fork, :func:`_miner_run_s`), at most ``gate_run_max_s``. A trace
        that cannot be read gives the least budget: the miner's time is then unknown, never a
        reason to fail. ``least_s``: what a spot check is given at least (its own allowance)."""
        miner_s = 0.0
        if digest:
            try:
                miner_s = _miner_run_s(self.platform.raw(fork, GATE_TRACE), digest)
            except (PlatformError, ValueError, TypeError):
                miner_s = 0.0
        least = max(self.gate_run_s, least_s)
        budget = min(self._gate_max_s(a), max(least, GATE_RUN_SCALE * miner_s))
        self._event("gate-budget", jid, fork=fork, miner_s=round(miner_s), budget_s=round(budget))
        return budget

    def _gate_run(
        self,
        fork: str,
        jid: str,
        a: Attempt | None,
        digest: str,
        resume: str,
        *,
        full: bool = False,
        spot: Mapping[str, Any] | None = None,
        least_s: float = 0.0,
    ) -> dict[str, Any]:
        """One run of the gate on ``fork``, to its end, taking the run ``resume`` up again when one
        is named: the guard and the delivery's files in ONE run (``watt report --mutate``: one
        machine start, and the files are made from the very design it guards, 2026-10-16), the
        files only (``full``), or ``watt test`` with the arguments ``spot``. Its budget, its stop
        and what is raised for a run that did not end by itself: :meth:`_gate`."""
        what = "spot check" if spot else "report run"
        ended = "spot check" if spot else "guard run"
        stop = threading.Event()
        if jid:
            with self._lock:
                self._gate_stop[jid] = stop

        def started(run_id: str) -> None:
            if a is not None:
                with self._mut():
                    a.gate_run = str(run_id)
                    a.gate_digest, a.gate_started_ms = digest, self.now_ms()
            self._event(
                "gate-start",
                jid,
                run=str(run_id),
                fork=fork,
                digest=digest,
                mutate=not full and not spot,
                **({"spot": True} if spot else {}),
            )

        budget = a.gate_budget_s if a is not None and a.gate_budget_s > 0 else 0.0
        if budget <= 0:
            budget = self._gate_budget(fork, digest, jid, a, least_s)
            if a is not None:
                with self._mut():
                    a.gate_budget_s = budget
        try:
            run: dict[str, Any] | None = None
            if resume and a is not None:
                spent = (self.now_ms() - a.gate_started_ms) / 1000 if a.gate_started_ms else 0.0
                left = max(1.0, budget - max(0.0, spent))
                self._event("gate-attach", jid, run=resume, fork=fork, left_s=round(left))
                try:
                    run = self.platform.attach(resume, budget_s=left, stop=stop)
                except PlatformError as e:
                    if e.status != 404:
                        raise
                    # the platform no longer knows it: a run of our own, started again
                    self._event("gate-lost", jid, run=resume)
                    with self._mut():
                        a.gate_run = ""
            if run is None:
                try:
                    run = (
                        self.platform.run(
                            fork, "test", spot, budget_s=budget, on_run=started, stop=stop
                        )
                        if spot
                        else self._guard_run(fork, full, started, stop, budget)
                    )
                except PlatformError as e:
                    if e.code != COMPUTE_BUDGET:
                        raise
                    raise _GateTimeoutError(
                        f"the job's compute budget was used up before the validator's own {what}"
                        f" could start ({str(e)[:300]})",
                        budget_s=budget,
                        wall=True,
                        limit="compute",
                    ) from None
        finally:
            if jid:
                with self._lock:
                    self._gate_stop.pop(jid, None)
        state, stopped = run.get("state"), str(run.get("stopped") or "")
        if stop.is_set():
            raise _GateRetryError("the job ended while its guard ran")
        if state == "running":
            # past its budget: stopped here, so it no longer holds the validator's lane
            run_id = str(run.get("run") or "")
            if run_id:
                with contextlib.suppress(PlatformError):
                    self.platform.cancel_run(run_id)
            if a is not None:
                with self._mut():
                    a.gate_run = ""
            raise _GateTimeoutError(
                f"the validator's own {what} did not finish within {budget:g} s",
                budget_s=budget,
            )
        if a is not None:
            with self._mut():
                a.gate_run = ""
        self._event(
            "gate-run",
            jid,
            run=str(run.get("run") or resume or ""),
            state=str(state or ""),
            ok=bool(run.get("ok")),
            stopped=stopped,
        )
        if stopped == COMPUTE_BUDGET:
            raise _GateTimeoutError(
                f"the validator's own {what} was stopped: the job's compute budget was used up",
                budget_s=budget,
                wall=True,
                limit="compute",
            )
        if stopped == "wall" or (state == "done" and run.get("limit") == "wall"):
            ran = self._gate_ran_s(a)
            raise _GateTimeoutError(
                f"the validator's own {what} did not finish within "
                + (f"{ran:g} s, " if ran else "")
                + "Watt's wall-clock limit",
                budget_s=budget,
                wall=True,
            )
        refused = host_refusal(run)
        if refused:
            raise _HostBlockedError(refused)
        if state != "done" or stopped in ("cancelled", "frozen"):
            why = stopped or str(run.get("error") or state)
            raise _GateRetryError(f"the validator's {ended} did not end on its own: {why[:200]}")
        return run

    def _gate_spot(
        self,
        fork: str,
        jid: str,
        a: Attempt | None,
        digest: str,
        verdict: Mapping[str, Any],
        resume: str,
        musts: int,
    ) -> tuple[dict[str, Any] | None, str]:
        """The validator's own ``watt test --spot`` on ``fork``, every serving feature asked for:
        the failing verdict, or None and its draw's name, kept on the attempt. The operator's lane
        has a secret of its own, so its draw is not the miner's. A check whose allowance ended
        before it settled the design did not finish (:class:`_GateTimeoutError`): it is run once
        more with the most allowance."""
        if a is not None:
            with self._mut():
                a.gate_spot = SPOT_RUNNING
        allowance = MOST_S if a is not None and a.gate_timeouts else spot_budget(musts)
        args: dict[str, Any] = {SPOT_ARG: True}
        if allowance:
            args[SPOT_BUDGET_ARG] = allowance
        least = (allowance or MOST_S) + RUN_EXTRA_S
        run = self._gate_run(fork, jid, a, digest, resume, spot=args, least_s=least)
        data = run.get("data") if isinstance(run.get("data"), Mapping) else {}
        found = (data or {}).get("guard_spot")
        found = found if isinstance(found, Mapping) else {}
        floor = found.get("floor") if isinstance(found.get("floor"), Mapping) else {}
        seed = str(found.get("seed") or "")
        if (
            run.get("ok")
            and found.get("recorded") is True
            and (floor or {}).get("clean") is True
            and str(found.get("digest") or "") == digest
            and seed
        ):
            if a is not None:
                with self._mut():
                    a.gate_spot = seed
            return None, seed
        codes, said = _run_errors(data)
        if not codes and found.get("ended") == "budget":
            budget = a.gate_budget_s if a is not None else self.gate_run_s
            raise _GateTimeoutError(
                "the validator's own spot check used up its allowance before it had settled "
                "every must",
                budget_s=budget,
            )
        limit = str(run.get("stopped") or run.get("limit") or "")
        if limit:
            error = f"the validator's own spot check stopped at its {limit} limit"
        elif codes:
            error = f"the validator's own spot check found errors in this design: {said}"
        else:
            error = "the validator's own spot check did not record this design"
        cause = {"stage": "test", "limit": limit, **({"codes": codes[:8]} if codes else {})}
        return {
            **verdict,
            "deliverable": False,
            "stage": "test",
            "error": error,
            "cause": cause,
        }, ""

    def _gate(self, fork: str, job: Job | None = None, a: Attempt | None = None) -> dict[str, Any]:
        """The Watt gate on the validator's fork of a frozen workspace.

        1. ``watt status``: the miner's own record must say deliverable (its checks clean, a guard
           recorded for this digest); otherwise the attempt fails here, at no further cost --
           unless the miner reported that the platform refused its runs' results (its submit's
           ``host_refused``): then the validator's own run (step 3) reproduces the refusal, or
           delivers, or the record's verdict stands. Then ``watt check --as-delivered`` (Watt's
           check of the tree as a delivery carries it, without ``.watt/`` and ``build/``): a design
           that passes only with its local records fails here (:meth:`_as_delivered`).
        2. When the miner's record is a full guard (`_full_draw`: every mutant, the digest's order),
           ``watt report`` without ``--mutate``: the delivery's files only, and step 3 checks the
           record is still a full guard of this digest (owner 2026-11-14). Otherwise
           ``watt report --mutate`` on the fork, the validator's own run (the guard, and the
           delivery's files made from the design it guards, in one run) (the operator's lane: the
           bench seeds its draw with a key the miners' lane never sees, so the mutants it builds
           are not the ones the miner's record drew). The fork's guard outcomes and build are
           reused, so only the mutants the miner's run did not build are built.
           When the record is a spot check (`_spot_draw`; a Watt release that takes one in place
           of the guard), the validator's own ``watt test --spot`` first (:meth:`_gate_spot`: its
           own draw, never the guard), then ``watt report`` for the files, and step 3 checks the
           record is that spot check.
        3. ``watt status`` again: deliverable, the same digest, and the guard record's draw is the
           one this run reports (``guard_draw.seed``). A guard run that refuses leaves the miner's
           record in place, so ``deliverable`` alone would still read the miner's draw: the run's
           own success and its draw are what pass the gate. (A Watt that does not sample names no
           draw on either side: its guard is the full one, in a fixed order, which no re-roll
           changes.) The validator's draw of a digest is the same on every run, so a design
           delivered before and submitted unchanged draws as it did then.

        The guard run has a budget (:meth:`_gate_budget`: ``gate_run_s``, more for a design whose
        miner's own run was long, kept on the attempt): still going at it, the validator stops it
        -- freeing its lane for the other judgements -- and raises :class:`_GateTimeoutError`, as
        for a run Watt stopped at its own wall-clock limit. A cancel of the job stops it too.

        **A judgement retried on our side** (a poll that failed past the client's own retries, a
        validator restart mid-run) takes the attempt's ``gate_run`` up again -- waiting for it, or
        reading the result it already has -- with what is left of its budget, instead of starting
        another: the fork cannot even be read while that run holds it, and a second run repeats
        minutes of guard work. A run the platform no longer knows (404) is started again.

        Any run answer that carries ``host_refused`` (the platform refused the run's result for
        a reason of its own) raises :class:`_HostBlockedError`: the round ends blocked by the
        platform (:meth:`_host_blocked`), never against the miner.

        A passing verdict carries ``size_counts``: Watt's size block from this run's own answer
        (``run["data"]["size"]``, :func:`.size.run_counts`), {} when it has none that holds.

        Raises :class:`_GateRetryError` (and lets :class:`PlatformError` through) on our side.
        """
        jid = job.job if job is not None else ""
        resume = a.gate_run if a is not None else ""
        claim = a.host_refused if a is not None else ""
        unproven: dict[str, Any] = {}
        """a miner's record that is not deliverable, gated only to reproduce the host refusal the
        miner reported: the verdict, unless the validator's own run delivers or is refused too"""
        checked = False
        full = False
        """the miner's record is a full guard (every mutant, the digest's order): the validator's
        run makes the delivery's files only, no guard of its own (owner 2026-11-14)"""
        spot, musts = "", 0
        """the miner's record is a spot check: ``run``, then the validator's own check's draw"""
        if resume and a is not None and a.gate_digest:
            # the miner's record said deliverable (or the miner reported a host refusal) when this
            # run was started, at this digest
            digest = a.gate_digest
            verdict: dict[str, Any] = {
                "deliverable": False,
                "stage": "deliverable",
                "digest": digest,
            }
        else:
            asked = self.platform.run(fork, "status", {})
            refused = host_refusal(asked)
            if refused:
                raise _HostBlockedError(refused)
            before = _status_of(asked)
            digest = str(before.get("digest") or "")
            musts = musts_of(before)
            verdict = {
                "deliverable": False,
                "stage": str(before.get("stage") or "none"),
                "digest": digest,
            }
            spot = _spot_draw(before)
            if spot and not (a is not None and a.gate_spot == spot and a.gate_digest == digest):
                spot = SPOT_RUNNING  # the miner's record, not one the validator's own check left
            if a is not None and a.gate_spot != spot:
                with self._mut():
                    a.gate_spot = spot
            if not before.get("deliverable"):
                if not claim:
                    return {**verdict, **_not_deliverable(asked, before)}
                # the miner says the platform refused its runs' results: the validator's own guard
                # run reproduces that, or the record's verdict stands
                unproven = {**verdict, **_not_deliverable(asked, before)}
            else:
                failed = self._as_delivered(fork, verdict)
                if failed is not None:
                    return failed
                checked = True
                full = _full_draw(before)
        spot = a.gate_spot if a is not None and resume else spot
        if spot == SPOT_RUNNING:
            failed, spot = self._gate_spot(fork, jid, a, digest, verdict, resume, musts)
            if failed is not None:
                return failed
            resume = ""
        run = self._gate_run(fork, jid, a, digest, resume, full=full or bool(spot))
        if unproven and _guard_replaced(run):
            # nothing was recorded, so nothing said which check this release takes: the spot check
            failed, spot = self._gate_spot(fork, jid, a, digest, verdict, "", musts)
            if failed is not None:
                return _not_reproduced(unproven)
            unproven = {}
            run = self._gate_run(fork, jid, a, digest, "", full=True)
        data = run.get("data")
        guard = (data.get("guard") if isinstance(data, dict) else None) or {}
        drawn = (guard.get("sampled") or {}).get("seed") if isinstance(guard, dict) else None
        if not guard and run.get("ok") and not unproven:
            # the files only (a full record, or a resumed run that was one): the miner's full guard
            # stands when the record still says so at this digest
            after = self._status(fork)
            stands = _spot_draw(after) == spot if spot else _full_draw(after)
            if (
                not after.get("deliverable")
                or str(after.get("digest") or "") != digest
                or not stands
            ):
                kind = "the validator's own spot check" if spot else "a full guard"
                verdict["error"] = (
                    f"the guard record is not {kind} of this design "
                    f"(digest {after.get('digest')}, draw {after.get('guard_draw')})"
                )
                return verdict
            if not checked:
                failed = self._as_delivered(fork, verdict)
                if failed is not None:
                    return failed
            return {
                "deliverable": True,
                "stage": str(after.get("stage") or "deliverable"),
                "digest": digest,
                "size_counts": run_counts(data, digest),
            }
        if not run.get("ok") or not isinstance(guard, dict) or not guard or guard.get("scope"):
            # named from what failed: the run's limit, else the errors its report found, else the
            # guard's survivors, else the guard as a whole
            limit = str(run.get("stopped") or run.get("limit") or "")
            codes, found = _run_errors(data)
            survivors = _survivors(guard)
            verdict["stage"] = "test"
            if limit:
                verdict["error"] = (
                    f"the validator's own guard run stopped at its {limit} limit" + survivors
                )
            elif codes:
                verdict["error"] = (
                    f"the validator's own report run found errors in this design: {found}"
                    + (f" (its mutation guard{survivors})" if survivors else "")
                )
            else:
                verdict["error"] = (
                    "the validator's own mutation guard did not pass on this design" + survivors
                )
            verdict["cause"] = {
                "stage": "test",
                "limit": limit,
                **({"codes": codes[:8]} if codes else {}),
            }
            if unproven:
                return _not_reproduced(unproven)
            return verdict
        after = self._status(fork)
        draw = after.get("guard_draw") or {}
        recorded = draw.get("seed") if isinstance(draw, dict) else None
        if (
            not after.get("deliverable")
            or str(after.get("digest") or "") != digest
            or guard.get("digest") != digest
            or recorded != drawn
        ):
            verdict["error"] = (
                "the guard record is not the validator's own run "
                f"(digest {after.get('digest')}, draw {recorded}, the validator's {drawn})"
            )
            if unproven:
                return _not_reproduced(unproven)
            return verdict
        if not checked:
            failed = self._as_delivered(fork, verdict)
            if failed is not None:
                return failed
        return {
            "deliverable": True,
            "stage": str(after.get("stage") or "deliverable"),
            "digest": digest,
            "size_counts": run_counts(data, digest),
        }

    def _as_delivered(self, fork: str, verdict: dict[str, Any]) -> dict[str, Any] | None:
        """Watt's check of the tree as a delivery carries it (``watt check --as-delivered``: no
        ``.watt/``, no ``build/``), on the validator's fork: what a project importing this one, or
        the client's own copy, will build. None when it passes; the failing verdict (stage
        ``as-delivered``) when it reports errors. A run that ends without saying either (an error of
        the bench, a Watt that does not know the mode) is our side: :class:`_GateRetryError`."""
        run = self.platform.run(fork, "check", {"as_delivered": True})
        refused = host_refusal(run)
        if refused:
            raise _HostBlockedError(refused)
        data = run.get("data") if isinstance(run.get("data"), Mapping) else {}
        errors = [
            d
            for d in (data or {}).get("diagnostics") or []
            if isinstance(d, Mapping) and d.get("severity") == "error" and d.get("code")
        ]
        if errors:
            codes = sorted({str(d["code"]) for d in errors})
            found = " ".join(str(errors[0].get("found") or "").split())
            where = str(errors[0].get("file") or errors[0].get("path") or "")
            return {
                **verdict,
                "deliverable": False,
                "stage": "as-delivered",
                "error": "the design does not build as it is delivered (without its local records, "
                f".watt/ and build/): {', '.join(codes[:8])}"
                + (f" ({where + ': ' if where else ''}{found[:200]})" if found else ""),
                "cause": {"stage": "as-delivered", "codes": codes[:8]},
            }
        if run.get("state") == "done" and run.get("ok") is True:
            return None
        why = str(run.get("stopped") or run.get("error") or run.get("state") or "no answer")
        if _mode_unknown(why):
            # The workspace runs on a Watt release from before the check (a release keeps the
            # workspaces it began, ADR-037): the job is gated as it would have been when it started.
            logging.getLogger("cadmind_einstein.desk").warning(
                "as-delivered check skipped on %s: its Watt release predates it (%s)",
                fork,
                why[:160],
            )
            return None
        raise _GateRetryError(f"the as-delivered check did not answer: {why[:200]}")

    @staticmethod
    def _answers_gate(
        job: Job,
        a: Attempt,
        verdict: dict[str, Any],
        export: bytes,
        kept_open: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """The client's answers, checked on the validator's own export of its fork
        (:mod:`.answers`): every answer the platform wrote into the workspace's ``brief/`` before
        the hand-over (the submit, or the deadline) is recorded in its decision, and a no-questions
        job leaves no client decision open. Otherwise the attempt fails the gate, with the reason
        the miner reads."""
        why = answers_check(
            export,
            before_ms=a.submitted_ms or a.deadline_ms,
            no_questions=job.no_questions,
            kept_open=kept_open,
        )
        if not why:
            return verdict
        return {**verdict, "deliverable": False, "stage": "answers", "error": why}

    def _settled_open(self, job: Job) -> frozenset[str]:
        """A style round's client decisions that stay open (cadmind-watt ADR-020: deciding one would
        change the contract it keeps): exactly the baseline's ``settled_decisions``, as Watt's
        ``style begin`` answers them. A baseline without them exempts nothing (the stricter gate).
        Empty on any other job."""
        baseline = job.style.get("baseline") if job.style else None
        if not isinstance(baseline, Mapping):
            return frozenset()
        named = baseline.get("settled_decisions")
        if not isinstance(named, list):
            return frozenset()
        return frozenset(str(d) for d in named)

    @staticmethod
    def _style_gate(job: Job, verdict: dict[str, Any], export: bytes) -> dict[str, Any]:
        """A style round's delivery keeps the settled contract it began from (:mod:`.style`), read
        from the validator's own export of its fork, after its own ``watt report``."""
        why = style_check(export, job.style.get("baseline"))
        if not why:
            return verdict
        return {**verdict, "deliverable": False, "stage": "style", "error": why}

    def _judge_once(self, job: Job, a: Attempt) -> None:
        """Freeze, fork, gate the fork (:meth:`_gate`), copy-check, score. An error on our side --
        the platform unreachable, 5xx, a timeout, our own key busy or over its rate or quota, our
        guard run not ending on its own -- leaves the job judging, judged again after a back-off
        on the same fork (:meth:`_retry`): never scored against the miner, never sent to another
        miner, and bounded. A guard run past its budget is run once more with the most budget
        (``gate_run_max_s``) when it had less, and otherwise fails the attempt, as a run stopped at
        Watt's own wall-clock limit does at once: either would be as slow again.
        A fork that delivers nothing is deleted."""
        on_time = bool(a.submitted_ms) and a.submitted_ms <= a.deadline_ms
        verdict: dict[str, Any] = {"deliverable": False, "stage": "none", "digest": ""}
        fork, export = a.fork, b""
        try:
            self.platform.freeze(a.workspace)
            if not fork:
                fork = self.platform.fork(a.workspace)
                with self._mut():
                    a.fork = fork
                    if job.state != "judging" or not job.attempts or job.attempts[-1] is not a:
                        self._drop_gate(job.job, a)  # cancelled while the fork was made
                        return
            verdict = self._gate(fork, job, a)
            if verdict["deliverable"]:
                export = self.platform.export(fork)
                if job.kind in ("client", "admission", "improvement"):
                    # an entry test or an improvement job has no client: no_questions, so no
                    # client decision left open
                    kept_open = self._settled_open(job)
                    verdict = self._read_export(
                        verdict, lambda: self._answers_gate(job, a, verdict, export, kept_open)
                    )
                if job.kind == "client" and verdict["deliverable"] and job.style.get("baseline"):
                    verdict = self._read_export(
                        verdict, lambda: self._style_gate(job, verdict, export)
                    )
        except _GateTimeoutError as e:
            # never run again as it ran: a design this slow is as slow the next time. Only a run
            # the validator stopped short of its most is given that, once
            larger = self._gate_max_s(a)
            with self._mut():
                a.gate_timeouts += 1
                again = not e.wall and e.budget_s < larger
                if again:
                    a.gate_budget_s = larger
                self._event(
                    "gate-timeout",
                    job.job,
                    limit=e.limit,
                    budget_s=round(e.budget_s),
                    timeouts=a.gate_timeouts,
                    again=again,
                )
            if again:
                self._retry(job, a, f"{e}; run again within {larger:g} s", RETRY_FIRST_S)
                return
            verdict["stage"] = "test"
            verdict["error"] = str(e)
            verdict["cause"] = {"stage": "test", "limit": e.limit}
            # machine-readable: the platform does not send such a round again by itself
            verdict["gate_code"] = GUARD_TIMEOUT
        except _GateRetryError as e:
            self._retry(job, a, str(e), RETRY_FIRST_S)
            return
        except _HostBlockedError as e:
            self._host_blocked(job, a, fork, str(e))
            return
        except PlatformError as e:
            if self._ours(e):
                if e.code in OURS_BUSY:
                    self._shadow_give_way()
                first = RETRY_BUSY_FIRST_S if e.code == "run_in_progress" else RETRY_FIRST_S
                self._retry(job, a, str(e), first)
                return
            verdict["error"] = str(e)
        end = a.submitted_ms or self.now_ms()
        outcome = JobOutcome(
            job=job.job,
            hotkey=a.hotkey,
            ended_ms=self.now_ms(),
            accepted=True,
            on_time=on_time,
            deliverable=verdict["deliverable"],
            stage=verdict["stage"],
            wall_s=max(0.0, (end - a.accepted_ms) / 1000),
        )
        base: frozenset[bytes] = frozenset()
        mine: frozenset[bytes] = frozenset()
        # what the round started from, for the copy check: attempts that share one are not
        # compared (they began from the same files)
        origins: list[str] = []
        no_change = False
        if verdict["deliverable"] and job.kind == "client":
            seeded, started = b"", b""
            try:
                seeded = self.platform.export(job.seed) if job.seed else b""
                base = fingerprint(seeded).features if seeded else base
            except Exception:  # noqa: BLE001 -- the seed is ours: unread, nothing is subtracted
                base = frozenset()
            start = str(job.continuation.get("base") or "")
            if start:
                # a continuation's builder may have started over from the last delivered version:
                # its features are subtracted too, as the seed's are
                with contextlib.suppress(Exception):  # ours too: unread, nothing more subtracted
                    started = self.platform.export(start)
                    base = base | fingerprint(started).features
            origins = _origins(job.seed, start, seeded, started)
            if self._built_nothing(job, str(verdict["digest"]), seeded, started):
                no_change = self._answers_changed_nothing(job, seeded, export)
                if not no_change:
                    verdict = {
                        **verdict,
                        "deliverable": False,
                        "stage": "unchanged",
                        "error": "what the client asked for was not built: the project is still at"
                        " the digest of the version this round started from",
                    }
                    outcome.deliverable, outcome.stage = False, "unchanged"
        compared = job.kind == "client"
        if verdict["deliverable"] and job.kind == "improvement":
            # what the try started from: the delivered version. Its features are subtracted, as
            # a seed's are, and a result still at its digest improved nothing
            began = self._improvement_base(job, a)
            if began:
                base = fingerprint(began).features
                device = str(job.improvement.get("device") or "")
                origins = sorted({f"device:{device}", *_origins("", "", began, b"")})
                compared = True
                if report_digest(began) == str(verdict["digest"]):
                    verdict = {
                        **verdict,
                        "deliverable": False,
                        "stage": "unchanged",
                        "error": "nothing was improved: the project is still at the digest of "
                        "the delivered version",
                    }
                    outcome.deliverable, outcome.stage = False, "unchanged"
        if verdict["deliverable"] and compared and not no_change:
            try:
                mine = fingerprint(export).features
            except Exception as e:  # noqa: BLE001 -- the miner's export: unreadable fails it
                verdict = {
                    **verdict,
                    "deliverable": False,
                    "stage": "export",
                    "error": f"the delivered project could not be read ({type(e).__name__})",
                }
                outcome.deliverable, outcome.stage = False, "export"
        if verdict["deliverable"] and job.kind == "client":
            # the size facts (DESIGN.md section 5): Watt's counts from the data of the validator's
            # OWN gate run (:meth:`_gate`), never a file in the workspace, never the miner's word
            counted = verdict.get("size_counts")
            outcome.size_counts = dict(counted) if isinstance(counted, Mapping) else {}
            outcome.revision = is_revision(job)
            outcome.brief = calibration_brief(job.calibration)
        cmap = self._cmap()
        cold = self.coldkey(a.hotkey, cmap)
        with self._mut():
            if job.state != "judging" or not job.attempts or job.attempts[-1] is not a:
                self._drop_gate(job.job, a)
                return  # cancelled (or lost) while it was judged: nobody is scored
            self._event(
                "verdict",
                job.job,
                hotkey=a.hotkey,
                deliverable=bool(verdict["deliverable"]),
                stage=str(verdict.get("stage") or ""),
                digest=str(verdict.get("digest") or ""),
                error=str(verdict.get("error") or "")[:200],
                on_time=on_time,
                retries=a.retries,
                last_retry=a.last_retry,
            )
            if no_change:
                self._end_no_change(job, a, fork, verdict, on_time)
                return
            copy = None
            if verdict["deliverable"] and compared:
                copy = self.copies.check(
                    job.job,
                    a.hotkey,
                    verdict["digest"],
                    mine,
                    base,
                    on_pair=self._watch_pair,
                    coldkey=cold,
                    origins=origins,
                    lineage=job.lineage,
                )
                self._remember_copy(self.copies.recent[-1])
                outcome.copy_of = str(copy["job"]) if copy else ""
                if copy:
                    self._tally(self.copied, a.hotkey, job.job)
            if job.kind == "admission" and verdict["deliverable"] and not on_time:
                verdict = {
                    **verdict,
                    "deliverable": False,
                    "error": "the entry test was not submitted before its deadline",
                }
            m = self.miners.get(a.hotkey)
            if (
                job.kind == "admission"
                and verdict["deliverable"]
                and (m is None or not m.key_id or not self.approved(a.hotkey))
            ):
                # its key was revoked (or it deregistered) while the test was judged
                self._release(a.hotkey, job.job)
                self._drop_gate(job.job, a)
                a.outcome, a.kind = "the miner's key was revoked while it was judged", "revoked"
                job.state = "done"
                job.result = {"label": "not admitted", "charge": False, "why": "revoked"}
                return
            if job.kind == "admission" and verdict["deliverable"]:
                if m is not None:
                    m.admitted = True
                a.outcome, a.kind = "admitted", "pass"
                self._release(a.hotkey, job.job)
                self._drop_gate(job.job, a)  # an entry test delivers nothing
                job.state = "done"
                job.result = {"label": "admitted", "charge": False}
                return
            if not verdict["deliverable"] or copy is not None:
                kind = "copy" if copy else ("gate" if on_time else "timeout")
                # a worked attempt that does not deliver ends the round not finished: its fork is
                # the project kept for the client (a copy's never is: it is another job's work)
                if job.kind == "improvement":
                    outcome.lane = "improvement"
                self._drop_gate(job.job, a, keep_fork=copy is None and job.kind == "client")
                self._fail(
                    job,
                    a,
                    "copy"
                    if copy
                    else "did not pass the Watt gate"
                    + (f": {verdict['error']}" if verdict.get("error") else ""),
                    kind=kind,
                    outcome=outcome,
                    fork=fork,
                    verdict={**verdict, "copy": copy},
                )
                return
            if job.kind == "improvement":
                # it passed the gate: the judge compares it with the delivered version next, and
                # only a result a level higher is offered (:mod:`.improvement`)
                a.outcome, a.kind = "passed the gate: the judge compares it now", "pass"
                self._end_improvement(
                    job, a, report="judge", why="", fork=fork, verdict=verdict, on_time=on_time
                )
                return
            void = self.ledger.voided(job.job)  # the operator's voids are not overturned
            for x in job.attempts:  # another miner passed: its rejections are overturned
                if (
                    x.kind == "reject"
                    and x.hotkey not in void
                    and self._overturns(job, x.hotkey, a.hotkey, cmap)
                ):
                    self.overturned[x.hotkey] = self.overturned.get(x.hotkey, 0) + 1
            outcome.kind = "pass"
            s = self.ledger.add(outcome)
            if job.kind == "client":
                self.delivered[a.hotkey] = self.delivered.get(a.hotkey, 0) + 1
            a.outcome, a.kind = "judged", "pass"
            self._release(a.hotkey, job.job)
            job.state = "done"
            job.result = {
                "label": "delivered",
                "charge": True,
                "hotkey": a.hotkey,
                "workspace": fork,
                "digest": verdict["digest"],
                "digest_claimed": a.digest,
                "stage": verdict["stage"],
                "score": s,
                "on_time": on_time,
                "attempts": len(job.attempts),
            }
            if a.summary:  # the builder's notes on what it delivered
                job.result["summary"], job.result["summary_by"] = a.summary, "builder"
            self._outbox.append(job.job)
            self._event("ended", job.job, label="delivered", hotkey=a.hotkey, score=s)

    def _improvement_base(self, job: Job, a: Attempt) -> bytes:
        """The export of the delivered version an improvement job started from: the validator's
        own copy of that delivery when it still knows it, else the read-only copy granted beside
        the miner's workspace. Empty when neither can be read (ours: nothing is subtracted, and
        the copy check is not run on what it cannot tell apart from its start)."""
        known = self.jobs.get(str(job.improvement.get("device") or ""))
        own = str((known.result if known is not None else {}).get("workspace") or "")
        for ws in (own, a.reference):
            if not ws:
                continue
            with contextlib.suppress(Exception):
                data = self.platform.export(ws)
                if data:
                    return bytes(data)
        return b""

    @staticmethod
    def _built_nothing(job: Job, digest: str, seeded: bytes, started: bytes) -> bool:
        """Whether a passing attempt leaves the design where its round began: at the digest of the
        delivered version it was forked from, or, on a continuation (whose seed is an unfinished
        project, never delivered: handing that in unchanged is a first delivery), of its base."""
        began = started if job.continuation else seeded
        return bool(digest) and bool(began) and report_digest(began) == digest

    @staticmethod
    def _answers_changed_nothing(job: Job, seeded: bytes, export: bytes) -> bool:
        """Whether a round that built nothing owes nothing: the client only answered questions, each
        by picking an offered option (:func:`.answers.answers_only`). Watt's digest stays only when
        such an answer picks the assumption the device was built on; any other choice moves it. A
        change request, a photo or an answer in the client's own words asks for something a builder
        can ignore, as a continuation or a style round does: those fail the gate instead."""
        return not job.continuation and not job.style and answers_only(seeded, export)

    def _end_no_change(
        self, job: Job, a: Attempt, fork: str, verdict: dict[str, Any], on_time: bool
    ) -> None:
        """Inside a mutation: the round ends "no change", its project (the answers recorded in it)
        handed back for the client, never charged and never sent to another miner. Nobody earns
        anything by it: no outcome of this attempt reaches the ledger."""
        a.outcome, a.kind = "the client's answers changed nothing", NO_CHANGE
        self._release(a.hotkey, job.job)
        job.state = "done"
        job.result = {
            "label": NO_CHANGE,
            "charge": False,
            "review": False,
            "hotkey": a.hotkey,
            "workspace": fork,
            "digest": verdict["digest"],
            "digest_claimed": a.digest,
            "stage": verdict["stage"],
            "on_time": on_time,
            "attempts": len(job.attempts),
        }
        if a.summary:
            job.result["summary"], job.result["summary_by"] = a.summary, "builder"
        self._outbox.append(job.job)
        self._event("ended", job.job, label=NO_CHANGE, hotkey=a.hotkey)

    def _overturns(
        self,
        job: Job,  # noqa: ARG002 -- kept for its callers
        rejecter: str,
        deliverer: str,
        cmap: Mapping[str, str] | None = None,
    ) -> bool:
        """Whether ``deliverer`` passing ``job`` overturns ``rejecter``'s rejection of it (the
        abuse policy's ``overturned`` count). Not when both hotkeys are one owner's (one
        coldkey: no independent opinion). The rejection's 0 is unchanged."""
        cmap = self._cmap() if cmap is None else cmap
        return self.coldkey(rejecter, cmap) != self.coldkey(deliverer, cmap)

    def _unscore(self, job: Job, gone: list[JobOutcome]) -> None:
        """Inside a mutation: the desk's tallies of a job whose scores were withdrawn."""
        deliverer = str(job.result.get("hotkey") or "")
        cmap = self._cmap()
        for o in gone:
            if o.kind == "pass" and self.delivered.get(o.hotkey, 0) > 0:
                self.delivered[o.hotkey] -= 1
            if (
                o.kind == "reject"
                and not o.void  # a void rejection was never (or is no longer) counted overturned
                and self.overturned.get(o.hotkey, 0) > 0
                and self._overturns(job, o.hotkey, deliverer, cmap)
            ):
                self.overturned[o.hotkey] -= 1

    @staticmethod
    def _read_export(
        verdict: dict[str, Any], check: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """A check that reads the miner's export: anything it raises (a malformed file, nesting too
        deep) fails the attempt's gate, never the validator."""
        try:
            return check()
        except Exception as e:  # noqa: BLE001 -- the miner's bytes: unreadable fails the gate
            return {
                **verdict,
                "deliverable": False,
                "stage": "answers",
                "error": f"the delivered project could not be read ({type(e).__name__})",
            }


def _vote_facts(vote: Mapping[str, Any], out: Mapping[str, Any]) -> dict[str, Any]:
    """A vote as a rejudge's record names it: its score and value (:func:`.votes.vote_out`), when
    it was made, the judge's version and its signature -- the keys that find it among a report's
    published votes."""
    return {
        "score": int(out["score"]),
        "value": float(out["value"]),
        "at_ms": int(vote.get("at_ms") or 0),
        "judge_version": str(vote.get("judge_version") or ""),
        "sig": str(vote.get("sig") or ""),
    }
