"""A shadow spot check after the gate, and a log of the readings rules' refusals (off by default:
the daemon's ``--shadow-spot``).

**What it is.** Watt from language 0.32 can look at a design's made features one by one and say how
well each must's tests hold them (``watt test --spot``), and it refuses a design on four rules about
what the tests read (W0275, W0276, W0848, W0849). This module measures both on calibration jobs,
beside the gate: nothing here is read by the gate, the score, the copy check or the router.

**When.** Only once a job's verdict is final -- delivered, or not finished -- and saved
(:meth:`.desk.Desk._judge`, after the judgement returned), and only for a job the operator tagged
as calibration whose fork the validator kept. One row per job and gate digest is queued
(:meth:`Shadow.queue`): a digest queued once is never queued again.

**The work** (:meth:`Shadow.work`, one at a time, in the desk's worker pool):

1. ``watt status`` on the fork: the project's language, its musts, and the last refused run's
   refusals of the four codes. A project below language 0.32 ends here (``skipped``).
2. Watt's trace in the fork: every refusal (and every stated exemption) of the four codes on any
   of the builder's runs, into the refusal log.
3. ``watt test`` with ``spot = 1``, ``spot_budget`` of 120 s a must within 300 s and 3,600 s (left
   out when the musts are not known: Watt then scales it itself). From language 0.32 the readings
   ledger is on by itself. A platform or Watt that does not take the arguments ends the row
   ``skipped``.

**Lowest priority.** The desk starts a row only while no job is being judged, once the platform took
the job's result and (for a delivery, where the validator votes) its vote is no longer pending; a
judgement or a grant that then finds the validator's lane or the workspace busy stops the shadow
run, which goes back to the queue (:meth:`Shadow.give_way`). A row still waiting 24 hours after
its verdict is ``dropped``.

**What is kept.** Store namespace ``shadow_spot``, one row per job and digest: the job, the gate
digest, the verdict, the project's language, the Watt release the run answer names, wall and
metered compute time, Watt's ``guard_spot``, the ledger's graded limits, the four codes' refusals
and exemptions on this run, Watt's ``narrowed`` reading, and the end state (``done``, ``budget``,
``failed``, ``dropped``, ``skipped``). ``test_edits`` is recorded as skipped: it is not a command
the platform runs. Namespace ``shadow_refusals``: one row per job and refusal (code, must, and
the feature, limit or test it names), with how many runs raised it. Names of the spec and the
design only, as Watt lists them. An ended row is also appended to the job's archive file
(``shadow-spot``). Rows are dropped after :data:`KEEP_MS`, and at once when the job's client
deleted it.

**Restart.** The rows are in the store: a queued row is taken up after a restart, and a run that
was going is waited for again by its id (or started again when the platform no longer knows it).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from typing import Any

from .platform import PlatformError

SPOT_ARG = "spot"
SPOT_BUDGET_ARG = "spot_budget"
"""the names the platform's ``test`` command takes for ``--spot`` and ``--spot-budget``"""
SPOT_POWER = 1
"""every serving feature is looked at"""
PER_MUST_S, LEAST_S, MOST_S = 120.0, 300.0, 3600.0
"""the spot check's allowance: this long a must, within these bounds"""
SPOT_FROM = (0, 32)
"""the Watt language from which a project has the spot check and the four codes"""
CODES = ("W0275", "W0276", "W0848", "W0849")
"""the readings rules' refusals that are logged"""
WAIT_MAX_MS = 24 * 3_600_000
"""a row still waiting this long after its verdict is dropped"""
RUN_EXTRA_S = 1800.0
"""what the run is waited for beyond its spot allowance (the machine's start and the plain tests
the looks follow); past it the validator stops the run (``failed``)"""
KEEP_MS = 90 * 24 * 3_600_000
"""how long an ended row and a refusal are kept in the store"""
PRUNE_EVERY_MS = 3_600_000
RETRY_FIRST_S, RETRY_MAX_S = 60.0, 900.0
"""a row put back for a failure on the validator's side is tried again after this long, doubling
up to the cap"""
GIVE_WAY_S = 120.0
"""a run stopped to give way is not started again for this long"""
NS_RUNS, NS_REFUSALS = "shadow_spot", "shadow_refusals"
NAMESPACES = (NS_RUNS, NS_REFUSALS)
"""the store namespaces of this module (pruned by :meth:`Shadow.prune`, emptied of a job by
:meth:`Shadow.forget`)"""
ENDS = ("done", "budget", "failed", "dropped", "skipped")
TRACE = ".watt/trace.jsonl"
ARGS_REFUSED = (400, 403, 422)
"""the statuses with which a platform refuses a command's arguments"""
TEST_EDITS_SKIPPED = {"skipped": "not a command the platform runs"}
ROW_MAX = 1_000_000
"""the longest row kept whole (its JSON, characters): past it the spot check's per-feature lists
are left out"""
_WHAT = ("feature", "param", "reason", "test", "decision", "features", "tests")
"""what a refusal names besides its code and its must, as Watt lists it"""
_LIMIT = (
    "requirement",
    "param",
    "path",
    "role",
    "grade",
    "why",
    "margin",
    "test",
    "source",
    "saturated",
    "set_by",
    "reason",
    "exempt",
    "decision",
    "axis",
    "tolerance",
)
"""what is kept of a graded limit: its names, its grade and its margin, never the numbers"""


def spot_budget(musts: int) -> float:
    """The spot check's allowance for a design of ``musts`` musts; 0 when they are not known (the
    argument is then left out and Watt scales it itself)."""
    if musts <= 0:
        return 0.0
    return max(LEAST_S, min(MOST_S, PER_MUST_S * musts))


def language_of(value: Any) -> tuple[int, int] | None:
    """A project's Watt language (``"0.32"``) as numbers; None when it does not read as one."""
    parts = str(value or "").strip().split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return None


def musts_of(status: Mapping[str, Any]) -> int:
    """How many musts a ``watt status`` lists (0: it lists no requirements)."""
    reqs = status.get("requirements")
    if not isinstance(reqs, list):
        return 0
    return sum(1 for r in reqs if isinstance(r, Mapping) and r.get("level") == "must")


def _short(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return value
    if isinstance(value, list | tuple):
        return [_short(v) for v in list(value)[:20] if not isinstance(v, list | tuple | dict)]
    return " ".join(str(value).split())[:200]


def refusal_of(raw: Any) -> dict[str, Any] | None:
    """One refusal of the four codes as Watt lists it (``{"code", "requirement", ...}``), cut to
    its names; None for anything else."""
    if not isinstance(raw, Mapping) or raw.get("code") not in CODES:
        return None
    out: dict[str, Any] = {
        "code": str(raw["code"]),
        "requirement": _short(raw.get("requirement") or ""),
    }
    out.update({k: _short(raw[k]) for k in _WHAT if raw.get(k) not in (None, "", [])})
    return out


def refusals_of(rows: Any) -> list[dict[str, Any]]:
    return [r for r in (refusal_of(x) for x in rows or ()) if r is not None]


def _refusal_key(row: Mapping[str, Any], exempt: bool) -> str:
    named = {k: row.get(k) for k in ("code", "requirement", *_WHAT) if k in row}
    text = json.dumps([named, exempt], sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def trace_refusals(trace: bytes) -> list[dict[str, Any]]:
    """Every refusal and stated exemption of the four codes that Watt's trace records, each once
    with how many runs raised it, the first and the last of them and the digest of the last."""
    found: dict[str, dict[str, Any]] = {}
    for raw in trace.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(line, dict) or line.get("type", "cli") != "cli":
            continue
        ts, digest = _short(line.get("ts") or ""), _short(line.get("digest_after") or "")
        for field, exempt in (("refusals", False), ("exemptions", True)):
            for row in refusals_of(line.get(field)):
                key = _refusal_key(row, exempt)
                kept = found.setdefault(key, {**row, "exempt": exempt, "runs": 0, "first_ts": ts})
                kept["runs"] += 1
                kept["last_ts"], kept["digest"] = ts, digest
    return list(found.values())


def _args_unknown(why: str) -> bool:
    """Whether a `watt test` answer says its Watt does not take the spot arguments at all: a
    release from before them refuses the argument by name."""
    text = " ".join(str(why).split())
    named = any(a in text for a in (SPOT_ARG, SPOT_BUDGET_ARG))
    return named and ("`watt test` takes" in text or "unrecognized arguments" in text)


def _host_refused(run: Mapping[str, Any]) -> bool:
    data = run.get("data")
    return bool(run.get("host_refused")) or (
        isinstance(data, Mapping) and bool(data.get("host_refused"))
    )


class _Kv:
    """The store's namespaces, or memory without a store (tests)."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.mem: dict[str, dict[str, Any]] = {}

    def put(self, ns: str, k: str, v: Any) -> None:
        if self.store is not None:
            self.store.put(ns, k, v)
        else:
            self.mem.setdefault(ns, {})[k] = json.loads(json.dumps(v))

    def get(self, ns: str, k: str) -> Any:
        if self.store is not None:
            return self.store.get(ns, k)
        return self.mem.get(ns, {}).get(k)

    def items(self, ns: str) -> dict[str, Any]:
        if self.store is not None:
            return dict(self.store.items(ns))
        return dict(self.mem.get(ns, {}))

    def delete(self, ns: str, k: str) -> None:
        if self.store is not None:
            self.store.delete(ns, k)
        else:
            self.mem.get(ns, {}).pop(k, None)


class Shadow:
    """The queue of shadow spot checks and the refusal log (module docstring)."""

    def __init__(
        self,
        platform: Any,
        store: Any,
        *,
        now_ms: Callable[[], int],
        ours: Callable[[PlatformError], bool] | None = None,
        event: Callable[..., None] | None = None,
        archive: Any = None,
    ) -> None:
        self.platform, self.kv, self.now_ms = platform, _Kv(store), now_ms
        self.ours = ours or (lambda e: e.status in (0, 408, 429) or e.status >= 500)
        self.event = event or (lambda *_a, **_k: None)
        self.archive = archive
        self._lock = threading.RLock()
        self._busy = ""
        """the key of the row being worked on ('' when none is)"""
        self._stop = threading.Event()
        self._pruned_ms = 0
        self._forgotten: set[str] = set()
        """jobs their client deleted: nothing of them is kept again"""
        self.pending: dict[str, dict[str, Any]] = {
            k: dict(row)
            for k, row in self.kv.items(NS_RUNS).items()
            if isinstance(row, dict) and row.get("state") in ("queued", "running")
        }
        """the rows not ended yet, by key (the ended ones are only in the store)"""

    # -- the queue ---------------------------------------------------------------------------------

    @staticmethod
    def key(job: str, digest: str) -> str:
        return f"{job}|{digest}"

    def queue(self, job: str, digest: str, fork: str, verdict: str) -> bool:
        """Queue the shadow check of ``job`` at ``digest`` on ``fork``, after its verdict
        (``pass`` or ``fail``). Answers whether it was queued: never twice for a job's digest."""
        if not job or not digest or not fork:
            return False
        key = self.key(job, digest)
        with self._lock:
            known = key in self.pending or self.kv.get(NS_RUNS, key) is not None
            if known or job in self._forgotten:
                return False
            row = {
                "job": job,
                "digest": digest,
                "fork": fork,
                "verdict": verdict,
                "state": "queued",
                "verdict_ms": self.now_ms(),
                "tries": 0,
                "yields": 0,
                "next_ms": 0,
            }
            self.pending[key] = row
            self.kv.put(NS_RUNS, key, row)
        self.event("shadow-queued", job, digest=digest, verdict=verdict)
        return True

    def busy(self) -> bool:
        with self._lock:
            return bool(self._busy)

    def take(self, ready: Callable[[Mapping[str, Any]], bool] | None = None) -> str:
        """The key of the next row to work on, marked as being worked on, or '': none while one
        is, the rows that waited :data:`WAIT_MAX_MS` are dropped first, then the oldest verdict
        whose time has come and that ``ready`` lets start. :meth:`work` must follow."""
        now = self.now_ms()
        with self._lock:
            if self._busy:
                return ""
            for row in list(self.pending.values()):
                if row["state"] == "queued" and now - int(row["verdict_ms"]) >= WAIT_MAX_MS:
                    self._end(row, "dropped", "waited 24 h after its verdict")
            due = sorted(
                (r for r in self.pending.values() if int(r.get("next_ms") or 0) <= now),
                key=lambda r: int(r["verdict_ms"]),
            )
            for row in due:
                if ready is None or ready(row):
                    self._busy = self.key(row["job"], row["digest"])
                    self._stop = threading.Event()
                    return self._busy
        return ""

    def give_way(self) -> None:
        """Stop the shadow run that is going, if one is: it goes back to the queue. Called when a
        judgement or a grant found the validator's lane or a workspace busy."""
        with self._lock:
            if self._busy:
                self._stop.set()

    # -- one row -----------------------------------------------------------------------------------

    def work(self, key: str) -> None:
        """Work on the row :meth:`take` answered, to its end or back to the queue. Never raises."""
        with self._lock:
            row = self.pending.get(key)
            stop = self._stop
        try:
            if row is not None:
                self._work(row, stop)
        except PlatformError as e:
            why = f"{e.status} {e.code} {e}".strip()[:300]
            if self.ours(e):
                self._later(row, why)
            else:
                self._end(row, "failed", why)
        except Exception as e:  # noqa: BLE001 -- a measurement: it never breaks the desk
            self._end(row, "failed", f"{type(e).__name__}: {e}"[:300])
        finally:
            with self._lock:
                self._busy = ""

    def _work(self, row: dict[str, Any], stop: threading.Event) -> None:
        fork = str(row["fork"])
        run: dict[str, Any] | None = None
        if row.get("run"):
            # a run a restart (or a failed poll) left going: waited for again, never started twice
            spent = (self.now_ms() - int(row.get("started_ms") or 0)) / 1000
            left = max(1.0, float(row.get("wait_s") or 0) - max(0.0, spent))
            try:
                run = self.platform.attach(str(row["run"]), budget_s=left, stop=stop)
            except PlatformError as e:
                if e.status != 404:
                    raise
                row.pop("run", None)  # the platform no longer knows it: started again
        if run is None:
            run = self._start(row, fork, stop)
        if run is not None:
            self._finish(row, run, stop)

    def _start(
        self, row: dict[str, Any], fork: str, stop: threading.Event
    ) -> dict[str, Any] | None:
        """The status, the trace and the start of the spot run; None when the row ended here."""
        asked = self.platform.run(fork, "status", {})
        data = asked.get("data") if isinstance(asked.get("data"), Mapping) else {}
        status = data.get("status") if isinstance(data.get("status"), Mapping) else {}
        language = language_of(status.get("language"))
        row["language"] = str(status.get("language") or "")
        row["musts"] = musts_of(status)
        self._release(row, asked, data, status)
        refused = status.get("refused") if isinstance(status.get("refused"), Mapping) else {}
        self.log_refusals(row["job"], refusals_of(refused.get("ledger")), "status", row["digest"])
        if not status:
            why = str(asked.get("stopped") or asked.get("error") or asked.get("state") or "")
            self._end(row, "failed", f"the fork's status was not read: {why[:200]}")
            return None
        if language is None or language < SPOT_FROM:
            self._end(row, "skipped", f"language {row['language'] or 'not named'}")
            return None
        if str(status.get("digest") or "") != row["digest"]:
            self._end(row, "failed", "the fork is no longer at the gate's digest")
            return None
        try:
            found = trace_refusals(bytes(self.platform.raw(fork, TRACE)))
        except (PlatformError, ValueError, TypeError, AttributeError):
            row["trace"] = "not read"
        else:
            self.log_refusals(row["job"], found, "trace")
        budget = spot_budget(int(row["musts"]))
        args: dict[str, Any] = {SPOT_ARG: SPOT_POWER}
        if budget:
            args[SPOT_BUDGET_ARG] = budget
        wait = (budget or MOST_S) + RUN_EXTRA_S
        with self._lock:
            row.update(
                state="running",
                started_ms=self.now_ms(),
                spot_budget_s=budget,
                wait_s=wait,
            )
            self._save(row)
        self.event("shadow-start", row["job"], fork=fork, musts=row["musts"], budget_s=budget)

        def started(run_id: str) -> None:
            with self._lock:
                row["run"] = str(run_id)
                self._save(row)

        try:
            return dict(
                self.platform.run(fork, "test", args, budget_s=wait, on_run=started, stop=stop)
            )
        except PlatformError as e:
            if e.status not in ARGS_REFUSED or self.ours(e):
                raise
            # the arguments were refused: this platform or Watt has no spot check
            why = f"the spot arguments were refused: {e.status} {e.code} {e}".strip()[:300]
            self._end(row, "skipped", why)
            return None

    @staticmethod
    def _release(row: dict[str, Any], *answers: Mapping[str, Any]) -> None:
        """The Watt release an answer names, when one does (kept from the first that does)."""
        for src in answers:
            for k in ("release", "watt_release", "watt"):
                said = src.get(k) if isinstance(src, Mapping) else None
                named = isinstance(said, str | int | float) and not isinstance(said, bool)
                if named and said and not row.get("watt_release"):
                    row["watt_release"] = str(said)[:100]
        row.setdefault("watt_release", "")

    def _finish(self, row: dict[str, Any], run: dict[str, Any], stop: threading.Event) -> None:
        state, stopped = run.get("state"), str(run.get("stopped") or "")
        run_id = str(run.get("run") or row.get("run") or "")
        if state == "running":
            # stopped here either way, so it holds neither the validator's lane nor the fork
            if run_id:
                with contextlib.suppress(PlatformError):
                    self.platform.cancel_run(run_id)
            if stop.is_set():
                with self._lock:
                    for k in ("run", "started_ms", "wait_s"):
                        row.pop(k, None)
                    row["state"], row["yields"] = "queued", int(row.get("yields") or 0) + 1
                    row["next_ms"] = self.now_ms() + int(GIVE_WAY_S * 1000)
                    self._save(row)
                self.event("shadow-gave-way", row["job"], run=run_id)
                return
            self._end(row, "failed", f"not finished within {float(row.get('wait_s') or 0):g} s")
            return
        data = run.get("data") if isinstance(run.get("data"), Mapping) else {}
        row["run"] = run_id
        row["wall_ms"] = max(0, self.now_ms() - int(row.get("started_ms") or self.now_ms()))
        row["compute_ms"] = int(run.get("compute_ms") or 0)
        self._release(row, run, data)
        tabled = data.get("dependence") if isinstance(data.get("dependence"), Mapping) else {}
        if tabled:
            row["ledger_grades"] = [
                {k: _short(g[k]) for k in _LIMIT if k in g}
                for g in tabled.get("limits") or ()
                if isinstance(g, Mapping)
            ][:2000]
            row["refusals"] = refusals_of(tabled.get("refusals"))
            row["exemptions"] = refusals_of(tabled.get("exemptions"))
            narrowed = tabled.get("narrowed")
            row["narrowed"] = list(narrowed)[:500] if isinstance(narrowed, list) else []
            for rows, exempt in ((row["refusals"], False), (row["exemptions"], True)):
                self.log_refusals(row["job"], rows, "shadow", row["digest"], exempt=exempt)
        row["test_edits"] = dict(TEST_EDITS_SKIPPED)
        spot = data.get("guard_spot")
        why = stopped or str(run.get("error") or "")
        if isinstance(spot, Mapping) and spot and state == "done":
            row["guard_spot"] = dict(spot)
            self._end(row, "budget" if spot.get("ended") == "budget" else "done", "")
        elif _args_unknown(why):
            self._end(row, "skipped", f"the spot arguments were refused: {why[:200]}")
        elif _host_refused(run):
            self._end(row, "failed", "the platform refused the run's result")
        else:
            codes = sorted(
                {
                    str(d["code"])
                    for d in data.get("diagnostics") or ()
                    if isinstance(d, Mapping) and d.get("severity") == "error" and d.get("code")
                }
            )
            said = why or (f"errors {', '.join(codes[:8])}" if codes else str(state or ""))
            self._end(row, "failed", f"no spot result: {said[:200]}")

    # -- rows --------------------------------------------------------------------------------------

    def _save(self, row: dict[str, Any]) -> None:
        if self.key(row["job"], row["digest"]) not in self.pending:
            return  # its job was forgotten meanwhile
        text = json.dumps(row, sort_keys=True, default=str)
        if len(text) > ROW_MAX and isinstance(row.get("guard_spot"), dict):
            row["guard_spot"] = {
                k: v for k, v in row["guard_spot"].items() if k not in ("graded", "printed")
            }
            row["cut"] = True
            row.pop("ledger_grades", None)
            text = json.dumps(row, sort_keys=True, default=str)
        self.kv.put(NS_RUNS, self.key(row["job"], row["digest"]), json.loads(text))

    def _later(self, row: dict[str, Any] | None, why: str) -> None:
        """A failure on the validator's side: the row stays, tried again after a back-off."""
        if row is None:
            return
        with self._lock:
            row["tries"] = int(row.get("tries") or 0) + 1
            delay = min(RETRY_MAX_S, RETRY_FIRST_S * 2 ** (row["tries"] - 1))
            row["next_ms"] = self.now_ms() + int(delay * 1000)
            row["last_retry"] = why
            if not row.get("run"):
                row["state"] = "queued"
            self._save(row)
        self.event("shadow-later", row["job"], tries=row["tries"], why=why[:200])

    def _end(self, row: dict[str, Any] | None, state: str, why: str) -> None:
        if row is None:
            return
        key = self.key(row["job"], row["digest"])
        with self._lock:
            if key not in self.pending:
                return  # ended already, or its job was forgotten meanwhile
            row["state"], row["ended_ms"] = state, self.now_ms()
            if why:
                row["why"] = why
            for k in ("next_ms", "wait_s"):
                row.pop(k, None)
            self._save(row)
            del self.pending[key]
        self.event(
            "shadow-ended",
            row["job"],
            state=state,
            wall_ms=row.get("wall_ms"),
            compute_ms=row.get("compute_ms"),
            why=why[:200],
        )
        if self.archive is not None:
            with contextlib.suppress(Exception):
                self.archive.append(row["job"], "shadow-spot", dict(row))

    # -- the refusal log ---------------------------------------------------------------------------

    def log_refusals(
        self,
        job: str,
        rows: list[dict[str, Any]],
        source: str,
        digest: str = "",
        *,
        exempt: bool = False,
    ) -> int:
        """Record ``rows`` (refusals of the four codes, as :func:`refusal_of` cuts them) for
        ``job``: one store row per refusal, the runs that raised it added up. ``source``:
        ``trace`` (the builder's runs), ``status`` (the last refused run) or ``shadow`` (the
        validator's own shadow run). Answers how many rows were new."""
        new = 0
        counts: dict[str, int] = {}
        now = self.now_ms()
        with self._lock:
            for raw in () if job in self._forgotten else rows:
                row = refusal_of(raw)
                if row is None:
                    continue
                exempted = bool(raw.get("exempt", exempt))
                key = f"{job}|{_refusal_key(row, exempted)}"
                had = self.kv.get(NS_REFUSALS, key)
                if isinstance(had, dict):
                    # the same refusal, seen again by another reading: the trace's count stands
                    sources = sorted({*had.get("sources", []), source})
                    if sources == had.get("sources") and source != "trace":
                        continue
                    kept = {**had, "sources": sources}
                    if source == "trace":
                        counted = ("runs", "first_ts", "last_ts")
                        kept.update({k: raw[k] for k in counted if k in raw})
                    self.kv.put(NS_REFUSALS, key, kept)
                    continue
                new += 1
                counts[row["code"]] = counts.get(row["code"], 0) + 1
                self.kv.put(
                    NS_REFUSALS,
                    key,
                    {
                        "job": job,
                        **row,
                        "exempt": exempted,
                        "runs": int(raw.get("runs") or 1),
                        "first_ts": str(raw.get("first_ts") or ""),
                        "last_ts": str(raw.get("last_ts") or ""),
                        "digest": str(raw.get("digest") or digest),
                        "sources": [source],
                        "at_ms": now,
                    },
                )
        if new:
            self.event("shadow-refusals", job, source=source, new=new, codes=counts)
        return new

    def refusals(self, job: str = "") -> list[dict[str, Any]]:
        """The refusal log's rows (of ``job``, or all), for tests and the operator's reads."""
        rows = self.kv.items(NS_REFUSALS)
        return [v for k, v in sorted(rows.items()) if not job or k.split("|", 1)[0] == job]

    def rows(self, job: str = "") -> list[dict[str, Any]]:
        """The shadow rows (of ``job``, or all), ended or not."""
        rows = self.kv.items(NS_RUNS)
        return [v for k, v in sorted(rows.items()) if not job or k.split("|", 1)[0] == job]

    # -- retention ---------------------------------------------------------------------------------

    def forget(self, job: str) -> int:
        """The job's client deleted it: its rows go from both namespaces. Answers how many."""
        gone = 0
        with self._lock:
            self._forgotten.add(job)
            for key in [k for k in self.pending if k.split("|", 1)[0] == job]:
                if key == self._busy:
                    self._stop.set()
                del self.pending[key]
            for ns in NAMESPACES:
                for key in [k for k in self.kv.items(ns) if k.split("|", 1)[0] == job]:
                    self.kv.delete(ns, key)
                    gone += 1
        return gone

    def prune(self, keep_ms: int = KEEP_MS) -> int:
        """Drop the ended rows and the refusals older than ``keep_ms`` (at most once an hour).
        Answers how many."""
        now = self.now_ms()
        with self._lock:
            if now - self._pruned_ms < PRUNE_EVERY_MS:
                return 0
            self._pruned_ms = now
            gone = 0
            for ns, at in ((NS_RUNS, "ended_ms"), (NS_REFUSALS, "at_ms")):
                for key, row in self.kv.items(ns).items():
                    if key in self.pending or not isinstance(row, dict):
                        continue
                    if now - int(row.get(at) or 0) > keep_ms:
                        self.kv.delete(ns, key)
                        gone += 1
        return gone
