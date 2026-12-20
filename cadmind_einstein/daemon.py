"""``cadmind-einstein``: the einstein validator (see DESIGN.md) -- job desk, router, gate, scores
from the clients' signals, hourly weights and hourly reports.

    python -m cadmind_einstein.daemon --state-dir DIR --token-file T \\
        --platform https://cadmind.ai --operator-key-file K \\
        [--keys-key-file M --queue-key-file Q] \\
        --wallet.name v --wallet.hotkey h --subtensor.network finney --netuid 42 [--dry-run-weights]
    # a local stack: a development key and a fixed metagraph (always a dry run)
    python -m cadmind_einstein.daemon --state-dir DIR --token-file T \\
        --platform http://127.0.0.1:PORT --operator-key-file K \\
        --dev-uri //Validator --metagraph-file hotkeys.json

Every hour the report is written to ``STATE/reports/hour-N.json`` (canonical JSON, its SHA-256
beside it, each naming the previous one's), the vector is set on chain within the weights rate
limit (plain or commit-reveal, whichever the subnet runs) and the report's SHA-256 is committed
with ``set_commitment``. ``--dry-run-weights`` makes no chain write at all: both are logged. The
reports are served publicly at ``GET /v1/reports`` for ``cadmind-recompute``.

State lives in ``STATE/einstein.sqlite3`` (WAL): a restart -- mid-job or mid-hour -- loses nothing
(see :mod:`.store`). The metagraph is re-read every ``--sync-s``; a hotkey that left the subnet is
deregistered on the desk (key revoked, job reassigned). Our stake dominance is computed on every
read, logged when it changes, and published in each report.

Abuse (DESIGN.md sections 9 and 11): every tick the desk's :meth:`~.desk.Desk.enforce` disables a
miner whose copies, Watt suspensions, failed entry tests or rejection pattern cross the
``--abuse-*`` thresholds (each disable logged and listed in the next report's ``watch``). The
report's ``watch`` also carries observations used to calibrate the anti-abuse thresholds: every
copy comparison's similarity and containment, declined and out-of-reach endings, rejections,
failures and admitted hotkeys per coldkey.

Copies (``--copy-*``, :class:`~.similarity.CopyPolicy`): normalised features, containment of the
smaller output in the other (``--copy-containment`` 0.7) once both have ``--copy-min-features`` (8)
distinctive features, the normalised digest below that; the features of ``--copy-corpus`` projects
(public examples) and those common to ``--copy-common-coldkeys`` (3) other coldkeys are subtracted.
Second opinions (``--second-opinion-*``, :class:`~.desk.SecondOpinion`): a rejected or failed job
goes to another coldkey (``--second-opinion-wait-s`` 1800 before any other miner may take it), and
only ``--second-opinion-coldkeys`` (2) distinct coldkeys end it declined or out of reach. Genesis
(``--genesis``, :func:`~.scoring.vector`): ``delivered`` (default), ``coldkey`` or ``hotkey``.
``--launch-equal on|off``: the launch rule, equal weight per admitted, registered, reachable hotkey
(the hourly report names the rule). Given, it sets and saves the switch; not given, the saved value
is kept (off when there is none), so a regenerated unit never changes it. The operator's route
(``cadmind-einstein-operator launch-equal on|off``) changes it at runtime, saved the same way.
``--lanes-open on|off``: the open lanes (DESIGN.md "Open lanes"), saved and kept the same way and
changed at runtime by ``cadmind-einstein-operator lanes-open on|off``. Off (the default) the
router, the entry test and the list the weights are made over are as before, and the new rating
and dated weight are only computed and published. On, client jobs go to the production lane by
rating, improvement jobs are served to the other approved miners (only while the validator has a
judge: no judge, no filter), the entry test is retired, and the launch rule is turned off with it
(the two are never on together). ``--weight-ramp-days N`` (default 14, saved and kept the same way;
``cadmind-einstein-operator weight-ramp`` at runtime): the first opening under the launch rule
starts the weight ramp, the vector moving linearly from equal weights among the launch cohort (the
hotkeys the launch rule weighted then, frozen) to the formula over N days; 0 applies the formula
at once. ``--points-size-from WHEN|off`` (saved and kept the same way; off when none): the size
rule's start (DESIGN.md section 5) -- a client delivery ending from then on earns its outcome
times its size, from Watt's counts on the validator's own gate run.

Onboarding (``--key-approval``, default ``manual``): a registered hotkey's agent key request is
recorded as pending until the operator approves it (``--pending-message-file``: what the miner reads
meanwhile) (``cadmind-einstein-operator``, over the
Bearer routes ``/v1/operator/...``); ``auto`` keeps the self-serve rule. An approved key holder
passes the entry test once (``--admission-brief-file``; the one job deadline,
``--job-deadline-min``) before any job or weight. Every job has that one deadline: there are no
effort levels. Practice jobs are retired (``/v1/practice`` answers 410): improvement jobs
(:mod:`.improvement`) replace them once the lanes are open.
Every answer on a miner's route is signed with the validator's hotkey.

The platform's operator credential is split by role (:mod:`.platform`): ``--operator-key-file``
(workspaces), ``--keys-key-file`` (which agent key a miner's hotkey has; ``--mint-key-file`` before
0.6.0) and ``--queue-key-file`` (the job queue, which charges clients); each 0600, the last two
falling back to the first. At startup the workspaces and queue keys are probed: a key that does not
hold its role stops the daemon. A role the platform froze at its ceiling is stopped (ALERT in the
log, re-checked every 5 minutes); results to return wait in the store meanwhile.

Flags follow Bittensor's names (``--wallet.name``, ``--wallet.hotkey``, ``--wallet.path``,
``--subtensor.network``, ``--subtensor.chain_endpoint``, ``--netuid``, ``--logging.debug``,
``--logging.trace``); the dashed names of earlier releases (``--wallet-name``, ``--wallet-hotkey``,
``--network``) remain aliases (:mod:`.cli`). Weights carry the package's ``__spec_version__`` as
their ``version_key``; at startup and daily the latest GitHub release is read and a newer one is
logged as a WARNING (``--no-version-check`` turns that off; :mod:`.version`).

The HTTP face listens on 127.0.0.1 by default; in production nginx stands in front (TLS, body
size, header and body timeouts, ``limit_conn``/``limit_req``) and is named with
``--trusted-proxy`` so its ``X-Real-IP`` is what the per-address limits count.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __spec_version__, __version__
from .archive import Archive
from .chain import (
    ChainCommitter,
    ChainWeights,
    DryRunCommitter,
    DryRunWeights,
    FileReader,
    LiveChain,
    SubtensorReader,
    dominance,
)
from .cli import (
    add_logging_args,
    add_subtensor_args,
    add_version_args,
    add_wallet_args,
    network_of,
    setup_logging,
    wallet_kwargs,
)
from .desk import (
    CANCEL_COOLOFF_S,
    GATE_RUN_MAX_S,
    GATE_RUN_S,
    JOB_CEILING_S,
    JOB_DEADLINE_S,
    JUDGE_GIVE_UP_S,
    JUDGE_MAX_RETRIES,
    KEY_APPROVAL,
    AbusePolicy,
    Desk,
    DeskError,
    SecondOpinion,
)
from .judge import BACKENDS as JUDGE_BACKENDS
from .judge import VALIDATOR_VERSION, ValidatorJudgeError, for_validator, validator_model
from .judge import VERSIONS as JUDGE_VERSIONS
from .models import Prices, Spend, base_url_for, cost_problem, reports_cost
from .platform import OperatorClient, PlatformError
from .scoring import GENESIS, HOUR_MS, WINDOW_H, Ledger, in_window
from .service import serve
from .similarity import CopyPolicy, load_corpus
from .stats import MinerStats
from .store import Store
from .version import check_latest
from .votes import ALIASES as VOTE_ALIASES
from .votes import Reviewer

log = logging.getLogger("cadmind_einstein.daemon")


def read_key(path: Path, *, strict: bool = True) -> str:
    """A key file's secret. It must be readable by its owner only (0600): ``strict`` refuses one
    that is not, otherwise it is logged."""
    mode = path.stat().st_mode & 0o077
    if mode:
        if strict:
            raise SystemExit(f"{path} is readable by others (mode {oct(mode)}): chmod 600 it")
        _log(f"WARNING: {path} is readable by others (mode {oct(mode)}): chmod 600 it")
    secret = path.read_text(encoding="utf-8").strip()
    if not secret:
        raise SystemExit(f"{path} is empty")
    return secret


def _log(line: str) -> None:
    log.info(line)


def parser() -> argparse.ArgumentParser:
    """The validator's flags (Bittensor's names, with the earlier dashed names as aliases)."""
    ap = argparse.ArgumentParser(prog="cadmind-einstein")
    add_version_args(ap)
    ap.add_argument("--state-dir", type=Path, required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8793)
    ap.add_argument("--token-file", type=Path, required=True, help="the platform's Bearer token")
    ap.add_argument("--platform", required=True, help="the platform's base URL")
    ap.add_argument(
        "--queue-url", default="", help="the job queue's base URL (default: --platform)"
    )
    ap.add_argument(
        "--operator-key-file",
        type=Path,
        required=True,
        help="the validator's operator (workspaces) agent key",
    )
    ap.add_argument(
        "--keys-key-file",
        "--mint-key-file",
        dest="keys_key_file",
        type=Path,
        help="the keys role's key (default: the operator key); --mint-key-file is its older name",
    )
    ap.add_argument(
        "--queue-key-file", type=Path, help="the queue role's key (default: the operator key)"
    )
    add_wallet_args(ap, help_name="the bittensor wallet holding the validator's hotkey")
    ap.add_argument("--dev-uri", help="a development key (//Validator): local runs only")
    add_subtensor_args(ap, network_default="test")
    add_logging_args(ap)
    ap.add_argument("--metagraph-file", type=Path, help="a local stack: JSON list of hotkeys")
    ap.add_argument("--owner-hotkey", default="", help="never weighted (default: the chain's)")
    ap.add_argument(
        "--dry-run-weights",
        action="store_true",
        help="no chain write: the vector and the report hash are logged, not set or committed",
    )
    ap.add_argument(
        "--max-inflight", type=int, default=8, help="jobs at once: the bench's capacity"
    )
    ap.add_argument("--workers", type=int, default=0, help="desk worker threads (default 2N+2)")
    ap.add_argument("--accept-s", type=float, default=120.0)
    ap.add_argument(
        "--job-deadline-min",
        type=float,
        default=JOB_DEADLINE_S / 60,
        help="every job's deadline from its acceptance, in minutes of the builder's own time (a"
        f" Watt run's time does not count) (default {JOB_DEADLINE_S // 60})",
    )
    ap.add_argument(
        "--job-ceiling-min",
        type=float,
        default=JOB_CEILING_S / 60,
        help="every job's wall-clock ceiling from its acceptance, Watt's time included, in minutes"
        f" (default {JOB_CEILING_S // 60})",
    )
    ap.add_argument("--hour-s", type=int, default=3600)
    ap.add_argument("--sync-s", type=float, default=300.0, help="metagraph re-read interval")
    ap.add_argument(
        "--admission-brief-file", type=Path, help="the entry test's brief (default: built in)"
    )
    ap.add_argument(
        "--admission-effort",
        default="",
        help="deprecated and ignored: there are no effort levels (the entry test has the one"
        " job deadline)",
    )
    ap.add_argument(
        "--practice-per-day",
        type=int,
        default=0,
        help="deprecated and ignored: practice jobs are retired (improvement jobs replace them)",
    )
    ap.add_argument(
        "--key-approval",
        choices=KEY_APPROVAL,
        default="manual",
        help="manual (default): a registered hotkey gets its agent key only once the operator"
        " approved it (cadmind-einstein-operator); auto: any registered hotkey (self-serve)",
    )
    ap.add_argument(
        "--burn-when-empty",
        action="store_true",
        help="an hour with no admitted miner to weight puts all weight on the subnet owner's uid "
        "(the miners' emission is burned) instead of setting none; the first admitted miner ends "
        "it on the next hour, with no manual step",
    )
    ap.add_argument(
        "--hold",
        action="store_true",
        help="the operator's hold: every hour burns (all weight on the subnet owner's uid), "
        "admitted miners or not, and no client job is claimed or handed out, and no improvement "
        "job is served; key requests, approvals and entry tests go on, and a job already "
        "handed out runs to its end. Restart without it to open the subnet",
    )
    ap.add_argument(
        "--launch-equal",
        choices=("on", "off"),
        default=None,
        help="the launch rule (equal weight per admitted, registered, reachable hotkey, whatever"
        " its history): sets and saves it; not given, the saved value is kept (off when none)",
    )
    ap.add_argument(
        "--lanes-open",
        choices=("on", "off"),
        default=None,
        help="the open lanes (client jobs to the production lane by rating, improvement jobs to"
        " the other approved miners, no entry test): sets and saves it; not given, the saved"
        " value is kept (off when none). On turns the launch rule off",
    )
    ap.add_argument(
        "--weight-ramp-days",
        type=float,
        default=None,
        help="the weight ramp's length: once the lanes open under the launch rule, the vector"
        " moves linearly from equal weights among the launch cohort to the formula over this"
        " many days (0: the formula at once). Sets and saves it; not given, the saved value is"
        " kept (14 when none)",
    )
    ap.add_argument(
        "--points-size-from",
        default=None,
        metavar="WHEN",
        help="the size rule's start (DESIGN.md section 5): a client delivery that ends at or"
        " after it earns its outcome times its size, from Watt's counts on the validator's own"
        " gate run; an earlier one, its outcome. A UTC time (2026-12-20T00:00Z), milliseconds"
        " since the epoch, or 'off'. Sets and saves it; not given, the saved value is kept (off"
        " when none). Turn it on once every Watt release the gate runs answers the size block",
    )
    ap.add_argument(
        "--pending-message-file",
        type=Path,
        help="what a miner whose key request is pending reads (default: built in)",
    )
    ap.add_argument("--abuse-copies", type=int, default=AbusePolicy.copies, help="0: off")
    ap.add_argument("--abuse-suspensions", type=int, default=AbusePolicy.suspensions, help="0: off")
    ap.add_argument(
        "--abuse-admission-failures",
        type=int,
        default=AbusePolicy.admission_failures,
        help="0: off",
    )
    ap.add_argument("--abuse-overturned", type=int, default=AbusePolicy.overturned, help="0: off")
    ap.add_argument("--abuse-rejections-min", type=int, default=AbusePolicy.rejections_min)
    ap.add_argument("--abuse-rejection-ratio", type=float, default=AbusePolicy.rejection_ratio)
    ap.add_argument(
        "--no-abuse-rejections",
        action="store_true",
        help="do not disable on the rejection telemetry's flag",
    )
    ap.add_argument("--abuse-disable-s", type=float, default=AbusePolicy.disable_s)
    ap.add_argument(
        "--trusted-proxy",
        action="append",
        default=[],
        help="a reverse proxy's address whose X-Real-IP is trusted (repeatable)",
    )
    ap.add_argument(
        "--copy-containment",
        type=float,
        default=CopyPolicy.containment,
        help="share of the smaller output's distinctive features found in the other: a copy",
    )
    ap.add_argument(
        "--copy-min-features",
        type=int,
        default=CopyPolicy.min_features,
        help="distinctive features both outputs need for containment; below, the digest decides",
    )
    ap.add_argument(
        "--copy-common-coldkeys",
        type=int,
        default=CopyPolicy.common_coldkeys,
        help="a feature in outputs of this many other coldkeys is common (0: off)",
    )
    ap.add_argument("--copy-window", type=int, default=CopyPolicy.window)
    ap.add_argument(
        "--copy-corpus",
        type=Path,
        action="append",
        default=[],
        help="public example projects (folders or export zips) whose features are subtracted",
    )
    ap.add_argument(
        "--second-opinion-coldkeys",
        type=int,
        default=SecondOpinion.coldkeys,
        help="distinct coldkeys whose rejections/failures end a job declined or out of reach",
    )
    ap.add_argument(
        "--second-opinion-wait-s",
        type=float,
        default=SecondOpinion.wait_s,
        help="how long a rejected/failed job waits for another coldkey's miner",
    )
    ap.add_argument(
        "--genesis",
        choices=GENESIS,
        default="delivered",
        help="who is weighted when no admitted miner has history",
    )
    ap.add_argument("--max-connections", type=int, default=64)
    ap.add_argument("--max-connections-per-ip", type=int, default=16)
    ap.add_argument(
        "--gate-run-s",
        type=float,
        default=GATE_RUN_S,
        help="least budget of one validator guard run; past its budget the run is stopped",
    )
    ap.add_argument(
        "--gate-run-max-s",
        type=float,
        default=GATE_RUN_MAX_S,
        help="most budget of one validator guard run: a design whose miner's own guard run took"
        " longer than --gate-run-s gets 1.5 times that, up to this; a run stopped short of it is"
        " run once more with it",
    )
    ap.add_argument(
        "--shadow-spot",
        action="store_true",
        help="after a calibration job's verdict, on projects of Watt language 0.32 or later: one"
        " `watt test` spot check on the kept fork at the lowest priority, and a log of the"
        " readings rules' refusals; measured only, never read by the gate or the score (off"
        " unless given)",
    )
    ap.add_argument(
        "--cancel-cooloff-s",
        type=float,
        default=CANCEL_COOLOFF_S,
        help="how long a miner whose job was cancelled gets no new job",
    )
    ap.add_argument(
        "--judge-max-retries",
        type=int,
        default=JUDGE_MAX_RETRIES,
        help="judgements retried on our side before the job ends didn't finish (not charged)",
    )
    ap.add_argument(
        "--judge-give-up-s",
        type=float,
        default=JUDGE_GIVE_UP_S,
        help="how long a judgement is retried on our side before the job ends didn't finish",
    )
    ap.add_argument("--mint-per-hour", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--mint-per-coldkey-hour", type=int, help=argparse.SUPPRESS)
    ap.add_argument(
        "--votes",
        choices=("off", "shadow", "counted", "live"),
        default="shadow",
        help="our validator's quality votes (DESIGN.md section 13): shadow (the default) records"
        " and publishes them; they never score (counted and live are old names of shadow)",
    )
    ap.add_argument(
        "--judge",
        default=VALIDATOR_VERSION,
        choices=sorted(JUDGE_VERSIONS),
        help="the device judge votes are made with (DESIGN.md section 13): a validator runs"
        f" {VALIDATOR_VERSION} only; 1.2b-tools is refused at start",
    )
    ap.add_argument(
        "--judge-backend",
        default="openrouter",
        choices=JUDGE_BACKENDS,
        help="where the judge's model runs: openrouter (the default: --review-model"
        " openai:<model> with --review-key-file) or claude-cli (a Claude subscription logged in"
        " for this service's user: --review-model is a Claude model name, no key file; its"
        " dollars are notional and count toward --review-daily-usd)",
    )
    ap.add_argument(
        "--review-model",
        default="",
        help="the vision model that votes: openai:<model> (on OpenRouter unless"
        " --review-base-url says otherwise, e.g. openai:anthropic/claude-opus-5.5) or"
        " anthropic:<model>; with --judge-backend claude-cli a Claude model name (none: no votes)",
    )
    ap.add_argument("--review-key-file", type=Path, help="the review model's API key (0600)")
    ap.add_argument(
        "--review-base-url",
        default="",
        help="the provider's base URL; for an openai:<model> the default is OpenRouter's"
        " (https://openrouter.ai/api/v1), never api.openai.com",
    )
    ap.add_argument(
        "--review-effort",
        default="high",
        help="the model's reasoning effort (the judge is calibrated at high)",
    )
    ap.add_argument("--review-samples", type=int, default=1, help="samples per vote")
    ap.add_argument(
        "--review-daily-usd",
        type=float,
        default=10.0,
        help="the review model's daily spend cap in US dollars (0: none); past it, an ALERT."
        " On OpenRouter it counts the cost OpenRouter reports for each request; elsewhere the"
        " tokens priced with --review-usd-per-mtok-*. A cap with neither is refused at start",
    )
    ap.add_argument(
        "--review-usd-per-mtok-in",
        type=float,
        default=0.0,
        help="the provider's input price per million tokens: used for a reply that carries no"
        " reported cost (required for a capped judge off OpenRouter)",
    )
    ap.add_argument("--review-usd-per-mtok-out", type=float, default=0.0)
    ap.add_argument("--review-usd-per-mtok-cached", type=float, default=0.0)
    return ap


def apply_launch_flag(desk: Desk, flag: str | None) -> str:
    """The launch switch at startup: ``--launch-equal on|off`` sets and saves it; without the flag
    the saved value is kept (off when none was ever saved). Answers its source: flag, saved or
    default."""
    if flag is not None:
        desk.set_launch_equal(flag == "on", by="the --launch-equal flag at startup")
        return "flag"
    return "saved" if desk.launch_saved else "default"


def apply_ramp_flag(desk: Desk, days: float | None) -> str:
    """The weight ramp's length at startup: ``--weight-ramp-days N`` sets and saves it; without
    the flag the saved value is kept (14 days when none was ever saved). Answers its source."""
    if days is not None:
        try:
            desk.set_weight_ramp(days=days, by="the --weight-ramp-days flag at startup")
        except DeskError as e:
            raise SystemExit(f"cadmind-einstein: --weight-ramp-days: {e}") from None
        return "flag"
    return "saved" if desk.ramp_saved else "default"


def size_from_ms(said: str) -> int:
    """``--points-size-from``: 'off' (0), milliseconds since the epoch, or an ISO 8601 time (UTC
    unless it names its offset). ValueError for anything else."""
    text = said.strip()
    if text.lower() == "off":
        return 0
    if text.isdigit():
        return int(text)
    when = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return int(when.timestamp() * 1000)


def apply_size_flag(ledger: Ledger, flag: str | None) -> str:
    """The size rule's start at startup: ``--points-size-from WHEN|off`` sets and saves it (every
    outcome held is sized again by it); without the flag the saved value is kept (off when none
    was ever saved). Answers its source."""
    if flag is None:
        return "saved" if ledger.size_from_ms else "default"
    try:
        start = size_from_ms(flag)
    except ValueError as e:
        raise SystemExit(f"cadmind-einstein: --points-size-from: {e}") from None
    if start != ledger.size_from_ms:
        moved = ledger.set_size_from(start)
        _log(f"points by size: start {start or 'off'} (by the flag at startup; {moved} resized)")
    return "flag"


def apply_lanes_flag(desk: Desk, flag: str | None) -> str:
    """The lanes switch at startup: ``--lanes-open on|off`` sets and saves it; without the flag
    the saved value is kept (closed when none was ever saved). Opening the lanes turns the launch
    rule off. Answers its source: flag, saved or default."""
    if flag is not None:
        desk.set_lanes_open(flag == "on", by="the --lanes-open flag at startup")
        return "flag"
    return "saved" if desk.lanes_saved else "default"


def version_watch(say: Callable[[str], None], every_s: float = 86400.0) -> None:
    """Read the latest release now and every ``every_s`` after (a daemon thread); a newer release
    is said as a WARNING. Reads a version string only -- it never downloads or runs anything."""

    def run() -> None:
        while True:
            check_latest(say=say)
            time.sleep(every_s)

    threading.Thread(target=run, name="version-check", daemon=True).start()


def check_judge(version: str) -> None:
    """A validator refuses to start with a judge it may not vote with (the tools judge)."""
    try:
        for_validator(version)
    except ValidatorJudgeError as e:
        raise SystemExit(f"cadmind-einstein: --judge {version}: {e}") from None


def check_review_cost(a: Any) -> None:
    """A validator refuses to start with a judge whose daily cap could not count real money: an
    API model, a cap, no cost reported per request (only OpenRouter reports it) and no prices."""
    if a.votes == "off" or not a.review_model or a.judge_backend == "claude-cli":
        return
    if a.review_model.startswith("claude-cli:"):
        return
    problem = cost_problem(
        a.review_daily_usd,
        Prices(a.review_usd_per_mtok_in, a.review_usd_per_mtok_out, a.review_usd_per_mtok_cached),
        reported=reports_cost(a.review_model, base_url_for(a.review_model, a.review_base_url)),
    )
    if problem:
        raise SystemExit(f"cadmind-einstein: --review-daily-usd: {problem}")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    a = parser().parse_args(args)
    if a.launch_equal == "on" and a.lanes_open == "on":
        raise SystemExit(
            "cadmind-einstein: --launch-equal on and --lanes-open on: the launch rule is off "
            "while the lanes are open"
        )
    check_judge(a.judge)
    check_review_cost(a)
    setup_logging(a, prefix="[cadmind-einstein]")
    _log(f"cadmind-einstein {__version__} (spec {__spec_version__})")
    if a.mint_per_hour is not None or a.mint_per_coldkey_hour is not None:
        _log("--mint-per-hour and --mint-per-coldkey-hour are ignored: the validator makes no key")
    if not a.no_version_check:
        version_watch(_log)

    a.state_dir.mkdir(parents=True, exist_ok=True)
    subtensor: Any = None
    if a.dev_uri:
        from bittensor.sp_core import Keypair  # noqa: PLC0415

        wallet: Any = Keypair.create_from_uri(a.dev_uri)
        me = str(wallet.ss58_address)
    else:
        import bittensor as bt  # noqa: PLC0415

        wallet = bt.Wallet(**wallet_kwargs(a))
        me = str(wallet.hotkey.ss58_address)
    if a.metagraph_file:
        chain = LiveChain(FileReader(a.metagraph_file, a.netuid))
    else:
        import bittensor as bt  # noqa: PLC0415

        subtensor = bt.Subtensor(network=network_of(a))
        chain = LiveChain(SubtensorReader(subtensor, a.netuid))
    dry = a.dry_run_weights or subtensor is None or bool(a.dev_uri)
    owner = a.owner_hotkey or chain.state.owner_hotkey
    excluded = {h for h in (owner, chain.state.owner_hotkey, me) if h}

    import bittensor.http_auth as btauth  # noqa: PLC0415

    store = Store(a.state_dir / "einstein.sqlite3")
    platform = OperatorClient(
        a.platform,
        read_key(a.operator_key_file, strict=False),
        keys_key=read_key(a.keys_key_file) if a.keys_key_file else "",
        queue_key=read_key(a.queue_key_file) if a.queue_key_file else "",
        queue_url=a.queue_url,
        log=_log,
    )
    _log(
        "operator keys: "
        + ", ".join(
            f"{role} {'own' if f else 'the operator key'}"
            for role, f in (("keys", a.keys_key_file), ("queue", a.queue_key_file))
        )
    )
    try:
        roles = platform.probe()
    except PlatformError as e:
        _log(f"ALERT: an operator key does not hold its role -- not starting: {e} ({e.code})")
        return 2
    _log(f"operator roles at startup: {roles}")
    ledger = Ledger(report_dir=a.state_dir / "reports", hour_ms=a.hour_s * 1000, store=store)
    extra: dict[str, Any] = {}
    if a.admission_brief_file:
        extra["admission_brief"] = a.admission_brief_file.read_text(encoding="utf-8")
    if a.pending_message_file:
        extra["pending_message"] = a.pending_message_file.read_text(encoding="utf-8")
    abuse = AbusePolicy(
        copies=a.abuse_copies,
        suspensions=a.abuse_suspensions,
        admission_failures=a.abuse_admission_failures,
        rejections=not a.no_abuse_rejections,
        rejections_min=a.abuse_rejections_min,
        rejection_ratio=a.abuse_rejection_ratio,
        overturned=a.abuse_overturned,
        disable_s=a.abuse_disable_s,
    )
    _log(f"abuse policy: {abuse}")
    copy_policy = CopyPolicy(
        containment=a.copy_containment,
        min_features=a.copy_min_features,
        common_coldkeys=a.copy_common_coldkeys,
        window=a.copy_window,
    )
    corpus = load_corpus(a.copy_corpus)
    second = SecondOpinion(coldkeys=a.second_opinion_coldkeys, wait_s=a.second_opinion_wait_s)
    _log(
        f"copy policy: {copy_policy}, corpus {len(corpus)} feature(s); {second}; "
        f"genesis {a.genesis}"
    )
    archive = Archive(a.state_dir / "archive", log=_log)
    _log(f"calibration archive: {archive.root} (votes with their raw replies, jobs as they end)")
    desk = Desk(
        platform,
        ledger,
        archive=archive,
        registered=lambda: chain.hotkeys,
        accept_s=a.accept_s,
        max_inflight=a.max_inflight,
        store=store,
        workers=a.workers,
        excluded=excluded,
        abuse=abuse,
        log=_log,
        coldkeys=lambda: chain.state.coldkey_by_hotkey,
        copy_policy=copy_policy,
        copy_corpus=corpus,
        second_opinion=second,
        gate_run_s=a.gate_run_s,
        gate_run_max_s=a.gate_run_max_s,
        shadow_spot=a.shadow_spot,
        cancel_cooloff_s=a.cancel_cooloff_s,
        judge_max_retries=a.judge_max_retries,
        judge_give_up_s=a.judge_give_up_s,
        deadline_s=max(60, int(a.job_deadline_min * 60)),
        ceiling_s=max(60, int(a.job_ceiling_min * 60)),
        key_approval=a.key_approval,
        sync_s=a.sync_s,
        **extra,
    )
    ramp_source = apply_ramp_flag(desk, a.weight_ramp_days)
    size_source = apply_size_flag(ledger, a.points_size_from)
    lanes_source = apply_lanes_flag(desk, a.lanes_open)
    launch_flag = a.launch_equal
    if launch_flag == "on" and desk.lanes_open:
        # a unit that still says so: the saved lanes switch wins, the two are never on together
        _log("--launch-equal on ignored: the lanes are open (close them first)")
        launch_flag = None
    source = apply_launch_flag(desk, launch_flag)
    desk.hold = bool(a.hold)
    _log(
        f"onboarding: key approval {a.key_approval}; job deadline {a.job_deadline_min:g} min"
        f" of builder time, ceiling {a.job_ceiling_min:g} min"
        + (" (brief from file)" if a.admission_brief_file else " (built-in brief)")
        + f"; launch-equal {'ON' if desk.launch_equal else 'off'} (source: {source})"
        + f"; lanes {'OPEN' if desk.lanes_open else 'closed'} (source: {lanes_source})"
        + f"; weight ramp {desk.ramp_days:g} day(s) (source: {ramp_source})"
        + (
            ""
            if desk.ramp_from_ms is None
            else f", started at {desk.ramp_from_ms} ms, p {desk.weight_ramp()['p']:.3f}"
            + (" (ended)" if desk.ramp_ended_ms is not None else "")
        )
        + (
            f"; points by size from {ledger.size_from_ms} ms"
            if ledger.size_from_ms
            else "; points by size off"
        )
        + f" (source: {size_source})"
        + f"; burn when no miner: {'ON' if a.burn_when_empty else 'off'}"
        + (
            "; HOLD: burning every hour, no client job given out (entry tests go on)"
            if a.hold
            else ""
        )
    )

    reviewer = None
    a.votes = VOTE_ALIASES.get(a.votes, a.votes)
    if a.votes != "off":
        from bittensor.signing import resolve_signer  # noqa: PLC0415

        model = None
        if a.review_model:
            subscription = a.judge_backend == "claude-cli"
            if a.review_key_file is None and not subscription:
                raise SystemExit("--review-model needs --review-key-file")
            model = validator_model(
                a.judge_backend,
                a.review_model,
                "" if subscription else read_key(a.review_key_file),
                base_url=a.review_base_url,
                effort=a.review_effort,
                work=a.state_dir / "judge-cli",
            )
        spend = Spend(
            a.review_daily_usd,
            Prices(
                a.review_usd_per_mtok_in, a.review_usd_per_mtok_out, a.review_usd_per_mtok_cached
            ),
            store=store,
            alert=_log,
        )
        reviewer = Reviewer(
            platform,
            model,
            me=me,
            signer=resolve_signer(wallet, role="hotkey"),
            mode=a.votes,
            samples=a.review_samples,
            spend=spend,
            store=store,
            log=_log,
            archive=archive,
            judge_version=a.judge,
        )
        desk.on_delivered = reviewer.enqueue
        desk.reviewer = reviewer  # an operator's gate override is judged by it
        desk.judge = reviewer.judge
        desk.improvement_book.reviewer = reviewer  # the improvement lane's filter
        _log(
            f"votes {a.votes}: "
            + (
                f"judge {reviewer.judge_cfg.version} {reviewer.digest}, "
                f"backend {a.judge_backend}, "
                f"model {a.review_model}"
                + (
                    ""
                    if a.judge_backend == "claude-cli"
                    else f" at {base_url_for(a.review_model, a.review_base_url) or 'its default'}"
                )
                + f", {a.review_samples} samples, "
                f"cap ${a.review_daily_usd:g}/day"
                if model is not None
                else "no --review-model: deliveries are queued, not reviewed"
            )
        )
    stats = MinerStats(
        desk,
        reviewer=reviewer,
        uids=lambda: chain.state.uid_by_hotkey,
        coldkeys=lambda: chain.state.coldkey_by_hotkey,
        votes_mode=a.votes,
    )

    def committed(sha: str, block: int) -> None:
        store.put("commit", sha, {"block": block, "at_ms": desk.now_ms()})

    weights: Any
    commits: Any
    if dry:
        weights, commits = DryRunWeights(), DryRunCommitter()
    else:
        weights = ChainWeights(subtensor, wallet, chain, me=me, version_key=__spec_version__)
        commits = ChainCommitter(subtensor, wallet, a.netuid, on_committed=committed)

    said = {"dominance": ""}

    def chain_info() -> dict[str, Any]:
        dom = dominance(chain.state, me)
        dom["weights_mode"] = "dry-run" if dry else dom["weights"]
        dom["metagraph_failures"] = chain.failures
        dom["frozen_roles"] = platform.frozen()
        return dom

    def say_dominance() -> None:
        dom = chain_info()
        line = (
            f"stake-dominant: {dom['why']}"
            if dom["dominant"]
            else f"NOT stake-dominant -- our weights are not the consensus: {dom['why']}"
        )
        if dom["other_active_validators"]:
            line += f"; {len(dom['other_active_validators'])} other validator(s) set weights"
        if line != said["dominance"]:
            said["dominance"] = line
            _log(line)

    def close() -> dict[str, Any]:
        watch = desk.watch(chain.state.coldkey_by_hotkey)
        # the votes of the window's jobs, as before: the ledger holds older outcomes too now
        recent = [o.job for o in ledger.outcomes if in_window(o, desk.now_ms())]
        votes = reviewer.report(recent) if reviewer is not None else {}
        rejudged = desk.rejudged_report(recent)
        if rejudged:
            # the operator's rejudges of the window's jobs: the vote each replaced, and its new one
            votes["rejudged"] = rejudged
        rep = ledger.report(
            desk.now_ms(),
            chain.state.uid_by_hotkey,
            owner_hotkey=owner,
            admitted=desk.weighted(),
            reachable=desk.reachable(),
            chain=chain_info(),
            watch=watch,
            genesis=a.genesis,
            coldkeys=chain.state.coldkey_by_hotkey,
            proven=desk.proven(),
            votes=votes,
            launch_equal=desk.launch_equal,
            hold=desk.hold,
            lanes_open=desk.lanes_open,
            eligible=desk.eligible(),
            ramp=desk.ramp_for_report(),
        )
        desk.clear_watch(len(watch["copy_pairs"]))
        try:
            stats.roll()
            if reviewer is not None:
                reviewer.forget_before(desk.now_ms() - 2 * WINDOW_H * HOUR_MS)
        except Exception as e:  # noqa: BLE001 -- stats never stop an hour's weights
            _log(f"stats rollup: {type(e).__name__}: {e}")
        pairs = watch["copy_pairs"]
        conts = [float(p.get("containment") or 0.0) for p in pairs]
        _log(
            f"hour {rep['hour']} watch: {len(pairs)} copy comparison(s)"
            + (f", max containment {max(conts):.3f}" if conts else "")
            + f", {sum(1 for p in pairs if p.get('decided_by') == 'normalised digest')} by digest"
            + f", {sum(1 for p in pairs if p.get('copy'))} copies; "
            f"admitted per coldkey {[len(v) for v in watch['admitted_by_coldkey'].values()]}; "
            f"{len(watch['same_coldkey_endings'])} declined/out-of-reach ending(s) by one coldkey; "
            f"{len(watch['disabled'])} disable(s); "
            f"{len(watch['delivery_refusals'])} delivery refusal(s)"
        )
        if rep["vector"]:
            weights.submit(rep["vector"], hour=rep["hour"])
        elif a.burn_when_empty or a.hold:
            weights.burn(hour=rep["hour"])
            _log(f"hour {rep['hour']}: {rep['rule']}; burn mode: all weight on the owner's uid")
        else:
            # never an empty vector (under Null it spreads emission over every UID): none sent
            _log(f"ALERT: hour {rep['hour']}: {rep['rule']}; no weights sent")
        commits.submit(rep["sha256"], hour=rep["hour"])
        store.put("meta", "last_hour", rep["hour"])
        _log(f"hour {rep['hour']}: {rep['rule']}; weights {rep['vector']}; sha256 {rep['sha256']}")
        return rep

    def loop() -> None:
        last_hour = int(store.get("meta", "last_hour", desk.now_ms() // ledger.hour_ms))
        store.put("meta", "last_hour", last_hour)
        last_sync = last_commit = 0.0
        while True:
            try:
                if time.monotonic() - last_sync > a.sync_s:
                    last_sync = time.monotonic()
                    if chain.sync():
                        log.debug(
                            "metagraph read: block %s, %d hotkey(s)",
                            chain.state.block,
                            len(chain.hotkeys),
                        )
                        gone = desk.sync_registered(chain.hotkeys)
                        if gone:
                            _log(f"deregistered on the subnet: {len(gone)} miner(s); keys revoked")
                    else:
                        _log(f"metagraph read failed ({chain.failures} in a row); kept the last")
                    say_dominance()
                desk.tick()
                desk.enforce()
                if desk.now_ms() // ledger.hour_ms > last_hour:  # an hour missed while down too
                    close()
                    last_hour = desk.now_ms() // ledger.hour_ms
                weights.pump()
                if time.monotonic() - last_commit > 30:
                    last_commit = time.monotonic()
                    commits.pump()
            except Exception as e:  # noqa: BLE001 -- the loop outlives a hiccup
                _log(f"loop: {type(e).__name__}: {e}")
            time.sleep(2)

    say_dominance()
    try:
        _log(f"reconciled {desk.reconcile()} claimed job(s) from the platform")
    except Exception as e:  # noqa: BLE001 -- the loop retries through the lease
        _log(f"reconcile failed: {type(e).__name__}: {e}")
    desk.start()
    threading.Thread(target=loop, daemon=True).start()
    if reviewer is not None and reviewer.active:

        def review_loop() -> None:
            while True:
                try:
                    done = reviewer.pass_once()
                except Exception as e:  # noqa: BLE001 -- the reviews outlive a hiccup
                    _log(f"review: {type(e).__name__}: {e}")
                    done = "error"
                time.sleep(2 if done == "voted" else 10)

        threading.Thread(target=review_loop, name="review", daemon=True).start()

    def improvement_loop() -> None:
        while True:
            try:
                done = desk.improvement_book.pass_once()
            except Exception as e:  # noqa: BLE001 -- the improvement lane outlives a hiccup
                _log(f"improvement: {type(e).__name__}: {e}")
                done = "error"
            time.sleep(2 if done not in ("idle", "error") else 15)

    threading.Thread(target=improvement_loop, name="improvement", daemon=True).start()
    server = serve(
        desk,
        a.host,
        a.port,
        token=a.token_file.read_text().strip(),
        validator_hotkey=me,
        verify=btauth.verify,
        close_hour=close,
        reports_dir=a.state_dir / "reports",
        chain_info=chain_info,
        trusted_proxies=a.trusted_proxy,
        signer=wallet,
        max_connections=a.max_connections,
        max_per_ip=a.max_connections_per_ip,
        stats=stats,
    )
    _log(
        f"validator {me[:10]} on {a.host}:{a.port}; "
        + ("weights DRY RUN (no chain writes)" if dry else f"weights on netuid {a.netuid}")
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
